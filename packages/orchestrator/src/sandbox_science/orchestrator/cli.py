# SPDX-License-Identifier: MIT
"""Command line: run one task through the harness against a worker, and keep projects.

```
sandbox-science-harness run --worker http://127.0.0.1:8100 --token-file worker.token \\
    --project p1 --session s1 (--environment env-1 | --state-dir state [--dedicated]) \\
    (--script turns.json | --model-url http://127.0.0.1:4000 --model main --api-key-file key) \\
    [--min-isolation-tier 3 | --allow-unisolated] [--transcript out.json] "the task"
sandbox-science-harness project create --state-dir state --project p1 --profile minimal \\
    --policy sha256:...
sandbox-science-harness project show --state-dir state --project p1
sandbox-science-harness project revise --state-dir state --project p1 --policy sha256:... \\
    [--worker URL --token-file worker.token]
sandbox-science-harness session open --state-dir state --project p1 --session s1 [--dedicated]
sandbox-science-harness session close --state-dir state --project p1 --session s1 \\
    --worker URL --token-file worker.token
sandbox-science-harness document import --state-dir state --project p1 [--session s1] \\
    --name ff [--title "…"] [--reason "…"] [--base N] ff.md
sandbox-science-harness document export DOC [--revision N] [--output ff.md] \\
    --state-dir state --project p1
sandbox-science-harness document (list | show DOC [--revision N] | history DOC) \\
    --state-dir state --project p1
sandbox-science-harness document suggestions DOC (on | off) --state-dir state --project p1
sandbox-science-harness document decide DOC PATCH (accept [--base N] | reject) \\
    --state-dir state --project p1
sandbox-science-harness document delete DOC --reason "…" --state-dir state --project p1
sandbox-science-harness tool-mix --state-dir state [--project p1] [--session s1] [--json]
```

``run`` builds a ``Harness`` (harness.py) from its arguments: the worker client, the
models and the stores. The harness runs the task; the CLI prints its progress and answer.
With ``--state-dir``, the session runs in its project's default environment, or in
an environment of its own with ``--dedicated`` (W3, projects.py). The harness has
the worker create or revise it first, and keeps the run's record, the same that
``--transcript`` writes, with the project's in the control store (W4). The run ID names that
record, so it must be an identifier. The agent also gets the document tools, over the
living documents in the state directory's control store (documents/store.py). The
harness refuses a worker whose isolation tier in effect is below the minimum, so a
misconfigured deployment cannot quietly run research code without a sandbox.

The ``project``, ``session`` and ``document`` commands are in cli_documents.py.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import signal
import sys
from collections.abc import Callable
from contextlib import AsyncExitStack
from pathlib import Path
from typing import cast, get_args

from pydantic import TypeAdapter, ValidationError

from sandbox_science.contracts import Identifier
from sandbox_science.contracts.logs import configure_logging

from .chat import session_lease
from .cli_classify import add_parser as add_classify_parser
from .cli_classify import classify_draft
from .cli_documents import add_parsers, document, ledger, project, read_secret, session
from .cli_managed import add_parser as add_managed_parser
from .cli_managed import managed
from .cli_skills import add_parser as add_skills_parser
from .cli_skills import embedding_alias, skills
from .cli_tool_mix import add_parser as add_tool_mix_parser
from .cli_tool_mix import tool_mix
from .consistency.models import (
    FINAL_HOLD_SECONDS,
    REVIEWER_MAX_RESPONSE_BYTES,
    FinalReview,
    ReviewConfig,
)
from .context.history import CEILING
from .context.history.geometry import Shares
from .control import ControlError
from .documents import DocumentError, DocumentStore, store_path
from .figurecheck import FigureChecker
from .harness import (
    CONTEXT_MODES,
    ContextMode,
    Finished,
    Harness,
    IsolationRefusedError,
    Role,
    RunRequest,
    Settings,
    Stores,
    admit,
    closing,
    save,
)
from .jobstate import JobState
from .loop import MAX_INPUT_CHARS, MAX_TURNS, TURNS_CEILING, Interruption
from .mathcheck import MathChecker
from .messages import ThinkingReplay
from .model import (
    API_KINDS,
    DEFAULT_API,
    MAX_RESPONSE_BYTES,
    MIN_COMPACTION,
    ChatModel,
    GatewayModel,
    ModelError,
    ModelGateway,
    ScriptedModel,
    gateway_model,
)
from .model_profiles import Effort, ModelRole, default_effort, requested
from .projects import ProjectError, ProjectStore, run_name
from .runstate import RunState
from .service import POLL_SECONDS, RunService
from .skills.embeddings import Embedder, SkillVectors
from .stock_prompts import TEMPLATE_IDS
from .tools import ToolOutcome
from .worker_client import WorkerAPIError, WorkerClient


class _Printer:
    """A run's progress on standard output, and its errors on standard error."""

    def note(self, text: str) -> None:
        print(text)

    def error(self, text: str) -> None:
        print(f"error: {text}", file=sys.stderr)

    async def tool(self, name: str, arguments: str, outcome: ToolOutcome) -> None:
        print(f"\n→ {name} {arguments}\n← {outcome.text}")


def _gateway(
    args: argparse.Namespace,
    alias: str,
    max_tokens: int | None = None,
    max_response_bytes: int = MAX_RESPONSE_BYTES,
    *,
    role: ModelRole = "main",
) -> ChatModel:
    """The client for ``alias``, through the adapter ``--api`` names for it (CM-41)."""
    key = read_secret(args.api_key_file)
    api = _apis(args).get(alias, _default_api(args))
    return gateway_model(
        args.model_url,
        alias,
        key,
        api=api,
        options=_options(args).get(api),
        max_tokens=max_tokens,
        max_response_bytes=max_response_bytes,
    ).for_role(
        role,
        requested(
            alias=alias,
            api=api,
            reasoning_effort=default_effort(role, api, _efforts(args), _messages_efforts(args)),
        ),
    )


def _efforts(args: argparse.Namespace) -> dict[ModelRole, str]:
    """The requested effort of each role; a reviewer's is ``medium`` unless set, whatever
    its adapter, since every adapter takes one."""
    result = dict(getattr(args, "reasoning_effort", None) or [])
    if getattr(args, "reviewer_model", None) is not None:
        result.setdefault("reviewer", "medium")
    return result


def _messages_efforts(args: argparse.Namespace) -> dict[ModelRole, str]:
    """A role's default effort for an alias called through Messages, where it differs."""
    return dict(getattr(args, "messages_reasoning_effort", None) or [])


def effort_setting(value: str) -> tuple[ModelRole, str]:
    try:
        role, effort = value.split("=", 1)
        return TypeAdapter(ModelRole).validate_python(role), TypeAdapter(Effort).validate_python(
            effort
        )
    except (ValueError, ValidationError) as exc:
        raise argparse.ArgumentTypeError("reasoning effort requires ROLE=EFFORT") from exc


def _options(args: argparse.Namespace) -> dict[str, dict[str, object]]:
    """Each adapter's own options, by its kind: Claude's thinking replay (CM-39) and the
    fallback aliases of declined calls (CM-42a)."""
    replay = getattr(args, "thinking_replay", None)
    fallbacks = dict(getattr(args, "refusal_fallback", None) or [])
    messages: dict[str, object] = {}
    if replay is not None:
        messages["replay"] = replay
    if fallbacks:
        messages["fallbacks"] = fallbacks
    return {"messages": messages} if messages else {}


def _thinking_replay(value: str) -> ThinkingReplay:
    try:
        return ThinkingReplay.parse(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def _apis(args: argparse.Namespace) -> dict[str, str]:
    """Each alias's adapter: as ``_choose_apis`` chose them when the service started, or
    before that, as ``--api`` names them; any other alias's is ``--default-api``'s."""
    chosen = cast(dict[str, str] | None, getattr(args, "chosen_api", None))
    if chosen is not None:
        return dict(chosen)
    return dict(cast(list[tuple[str, str]], getattr(args, "api", None) or []))


def _context_mode(args: argparse.Namespace) -> ContextMode:
    """``--context-mode``, or ``skeleton`` for ``--skeleton-only-folds``."""
    if getattr(args, "skeleton_only_folds", False):
        return "skeleton"
    return cast(ContextMode | None, getattr(args, "context_mode", None)) or "folds"


def _default_api(args: argparse.Namespace) -> str:
    return cast(str, getattr(args, "default_api", None) or DEFAULT_API)


async def _choose_apis(args: argparse.Namespace) -> None:
    """Choose each alias's adapter once, as the service starts, from ``--api`` and the
    gateway's model information (CM-41), before any model is made."""
    if getattr(args, "model_url", None) is None or getattr(args, "chosen_api", None):
        return
    gateway = ModelGateway(
        args.model_url,
        read_secret(args.api_key_file),
        apis=_apis(args),
        default_api=_default_api(args),
    )
    try:
        args.chosen_api = await gateway.choose_apis()
    finally:
        await gateway.close()


def fallback_setting(value: str) -> tuple[str, str]:
    """A ``--refusal-fallback`` setting, ``ALIAS=FALLBACK``: two different aliases."""
    alias, equals, fallback = value.partition("=")
    if not equals or not alias.strip() or not fallback.strip() or alias == fallback:
        raise argparse.ArgumentTypeError(f"{value!r} is not ALIAS=FALLBACK, two different aliases")
    if max(len(alias.encode()), len(fallback.encode())) > 200:
        raise argparse.ArgumentTypeError("an alias is at most 200 bytes")
    return alias, fallback


def api_setting(value: str) -> tuple[str, str]:
    """An ``--api`` setting, ``ALIAS=KIND``."""
    alias, equals, kind = value.partition("=")
    if not equals or not alias.strip() or kind not in API_KINDS:
        raise argparse.ArgumentTypeError(
            f"{value!r} is not ALIAS=KIND, with KIND one of {', '.join(API_KINDS)}"
        )
    return alias, kind


def _role(script: Path | None, flag: str, alias: str, gateway: Callable[[], ChatModel]) -> Role:
    if script is None:
        return Role(gateway(), alias)
    try:
        return Role(ScriptedModel.from_json(json.loads(script.read_text())), alias)
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        raise ModelError(f"the {flag} file cannot be read: {exc}") from None


async def _close(model: ChatModel) -> None:
    if isinstance(model, GatewayModel):
        await model.close()


async def _run(args: argparse.Namespace) -> int:
    """``_run_with`` the state directory's project store, closed when the run is kept."""
    projects = ProjectStore(args.state_dir) if args.state_dir is not None else None
    try:
        return await _run_with(args, projects)
    finally:
        if projects is not None:
            projects.close()


async def _run_with(args: argparse.Namespace, projects: ProjectStore | None) -> int:
    """Run one task against the worker, then save its record and acknowledge its notices.

    The session is resolved and the worker's isolation checked before the stores open
    and the watcher's and reviewer's scripts are read; with stores, the session's run
    lease is taken then, and held until the record is saved (RS-5). The worker client,
    the models and the stores close after the run and before its record is saved, in
    reverse order; a failure there is recorded as the run's.
    """
    async with AsyncExitStack() as held:
        return await _held_run(args, projects, held)


async def _held_run(
    args: argparse.Namespace, projects: ProjectStore | None, held: AsyncExitStack
) -> int:
    sink = _Printer()
    await _choose_apis(args)
    alias = "scripted" if args.script is not None else args.model
    main = _role(args.script, "--script", alias, lambda: _gateway(args, args.model))
    request = RunRequest(
        project=args.project,
        session=args.session,
        task=args.task,
        operator=True,
        environment=args.environment,
        dedicated=args.dedicated,
        run_id=args.run_id,
        research_template=args.research_template,
    )
    minimum: int | None = None if args.allow_unisolated else args.min_isolation_tier
    finished: Finished | None = None
    state_dir: Path | None = args.state_dir
    interruption = Interruption()
    try:
        async with AsyncExitStack() as stack:
            with interruption.protect():
                client = await stack.enter_async_context(
                    interruption.context(WorkerClient(args.worker, read_secret(args.token_file)))
                )
                closing(stack, interruption, lambda: _close(main.model))
                try:
                    admitted = await admit(
                        client, projects, request, sink, min_isolation_tier=minimum
                    )
                except IsolationRefusedError as refused:
                    sink.error(f"{refused} (--allow-unisolated for development)")
                    return 2
                stores = None
                if projects is not None and state_dir is not None:
                    documents = DocumentStore(store_path(state_dir), producer="harness")
                    closing(stack, interruption, lambda: _closed(documents))
                    runs = RunState(projects.control)
                    await held.enter_async_context(
                        session_lease(
                            runs,
                            admitted.context,
                            run_name(admitted.started_at, admitted.run_id),
                        )
                    )
                    stores = Stores(
                        projects, documents, JobState(state_dir, control=documents.control), runs
                    )
                harness = _harness(args, client, main, stores, stack, interruption)
                finished = await harness.start(admitted, sink)
    except BaseException as error:
        if interruption.error is not None:
            raise interruption.error from None
        if not isinstance(error, Exception) or finished is None:
            raise
        finished.transcript.fail("cleanup")
    transcript = finished.transcript
    if transcript.failure is not None:
        sink.error(f"run failed during {transcript.failure}")
    print(f"\n{transcript.final_text or '(no answer)'}")
    return await save(
        finished.fields(),
        finished.status,
        finished.hooks,
        projects=projects,
        error=sink.error,
        transcript=args.transcript,
    )


async def _closed(documents: DocumentStore) -> None:
    documents.close()


def _harness(
    args: argparse.Namespace,
    client: WorkerClient,
    main: Role,
    stores: Stores | None,
    stack: AsyncExitStack,
    interruption: Interruption,
) -> Harness:
    """The harness the arguments describe; ``stack`` closes the models it opens."""
    watcher = reviewer = None
    if args.watcher_model is not None:
        watcher = _role(
            args.watcher_script,
            "--watcher-script",
            args.watcher_model,
            lambda: _gateway(
                args, args.watcher_model, role="watcher", max_tokens=300, max_response_bytes=16384
            ),
        )
        closing(stack, interruption, lambda: _close(watcher.model))
    if args.reviewer_model is not None:
        reviewer = _role(
            args.reviewer_script,
            "--reviewer-script",
            args.reviewer_model,
            lambda: _gateway(
                args,
                args.reviewer_model,
                role="reviewer",
                max_tokens=4096,
                max_response_bytes=REVIEWER_MAX_RESPONSE_BYTES,
            ),
        )
        closing(stack, interruption, lambda: _close(reviewer.model))
    delegated = None
    if (alias := getattr(args, "delegated_model", None)) is not None:
        delegated = _role(
            getattr(args, "delegated_script", None),
            "--delegated-script",
            alias,
            lambda: _gateway(args, alias, role="delegated"),
        )
        closing(stack, interruption, lambda: _close(delegated.model))
    gateway = None
    if getattr(args, "model_url", None) is not None:
        # The aliases a delegation chooses, and the list it checks them in (PD-28, PD-30).
        gateway = ModelGateway(
            args.model_url,
            read_secret(args.api_key_file),
            apis=_apis(args),
            default_api=_default_api(args),
            options=_options(args),
            reasoning_effort=_efforts(args),
            messages_effort=_messages_efforts(args),
        )
        closing(stack, interruption, gateway.close)
    vectors = None
    if (embedding := getattr(args, "skills_embedding_model", None)) is not None:
        embedder = Embedder(args.model_url, embedding, read_secret(args.api_key_file))
        vectors = SkillVectors(embedder)
        closing(stack, interruption, vectors.close)
    return Harness(
        client,
        main,
        stores=stores,
        watcher=watcher,
        reviewer=reviewer,
        delegated=delegated,
        gateway=gateway,
        checker=(
            MathChecker(args.math_node, args.math_launcher, args.math_bundle)
            if args.math_node is not None
            else None
        ),
        figures=(
            FigureChecker(args.math_node, args.figure_launcher, args.figure_bundle)
            if getattr(args, "figure_launcher", None) is not None and args.math_node is not None
            else None
        ),
        settings=Settings(
            min_isolation_tier=None if args.allow_unisolated else args.min_isolation_tier,
            max_turns=args.max_turns or MAX_TURNS,
            max_input_chars=args.max_input_chars,
            ceiling=getattr(args, "context_ceiling", CEILING),
            chunk=getattr(args, "fold_chunk", None),
            input_limit=getattr(args, "input_limit", None),
            shares=Shares(
                getattr(args, "words_share", 0.10),
                getattr(args, "digest_share", 0.05),
                getattr(args, "region_share", 0.15),
                getattr(args, "region_cap_share", None),
            ),
            context_mode=_context_mode(args),
            compaction_trigger=getattr(args, "compaction_trigger", None),
            fold_alias=getattr(args, "fold_alias", None),
            image_aliases=frozenset(getattr(args, "images", None) or ()),
            watcher_calls_per_hour=args.watcher_calls_per_hour,
            watcher_first_check=args.watcher_first_check,
            watcher_interval=args.watcher_interval,
            review_token_budget=args.review_token_budget,
            review_calls_per_hour=args.review_calls_per_hour,
            final_review=getattr(args, "final_review", ReviewConfig().final_review),
            # serve keeps the budget during its runs; run on the command line does not.
            # serve keeps the projects' cost limits during its runs; run does not.
            cost_limits=getattr(args, "command", None) == "serve",
            run_share=None if (share := getattr(args, "run_share", None)) is None else share / 100,
        ),
        vectors=vectors,
        skills_metadata=getattr(args, "skills_metadata_model", None),
    )


async def _serve(args: argparse.Namespace) -> int:
    """Run the sessions' main agent for the GUI until stopped (RS-1)."""
    await _choose_apis(args)
    alias = "scripted" if args.script is not None else args.model
    main = _role(args.script, "--script", alias, lambda: _gateway(args, args.model))
    interruption = Interruption()
    async with AsyncExitStack() as stack:
        projects = ProjectStore(args.state_dir)
        stack.callback(projects.close)
        documents = DocumentStore(store_path(args.state_dir), producer="harness")
        stack.callback(documents.close)
        client = await stack.enter_async_context(
            WorkerClient(args.worker, read_secret(args.token_file))
        )
        closing(stack, interruption, lambda: _close(main.model))
        stores = Stores(
            projects,
            documents,
            JobState(args.state_dir, control=documents.control),
            RunState(projects.control),
        )
        harness = _harness(args, client, main, stores, stack, interruption)
        print(f"serving the sessions of {args.state_dir}", file=sys.stderr)
        serving = asyncio.ensure_future(RunService(harness, poll=args.poll).serve())
        # SIGTERM stops it as Ctrl-C does: runs in progress end interrupted.
        loop = asyncio.get_running_loop()
        loop.add_signal_handler(signal.SIGTERM, serving.cancel)
        try:
            await serving
        except asyncio.CancelledError:
            if (current := asyncio.current_task()) is not None and current.cancelling():
                raise  # Ctrl-C
            print("stopped: runs in progress end interrupted", file=sys.stderr)
        finally:
            loop.remove_signal_handler(signal.SIGTERM)
    return 0


def _agent_arguments(command: argparse.ArgumentParser) -> None:
    """What ``run`` and ``serve`` both take: the worker, the models and the limits."""
    command.add_argument("--worker", required=True, help="worker API base URL")
    command.add_argument("--token-file", type=Path, required=True)
    source = command.add_mutually_exclusive_group(required=True)
    source.add_argument("--script", type=Path, help="replay model turns from a JSON file")
    source.add_argument(
        "--model-url",
        help="OpenAI-compatible base URL (the LiteLLM proxy), as the gateway answers it: "
        "redirects are not followed",
    )
    command.add_argument("--model", default="main", help="model alias")
    command.add_argument(
        "--api",
        action="append",
        type=api_setting,
        default=[],
        metavar="ALIAS=KIND",
        help="the gateway API a model alias is called through, in any role: chat "
        "(/chat/completions), responses (/v1/responses, GPT's Responses API, its "
        "reasoning sent back) or messages (/v1/messages, Claude's Messages API, with its "
        "progress notes); repeat for more aliases. An alias left out takes messages when "
        "the gateway lists its provider as anthropic, else --default-api",
    )
    command.add_argument(
        "--default-api",
        choices=API_KINDS,
        default=DEFAULT_API,
        help="the gateway API of an alias --api leaves out that the gateway does not list "
        "as Anthropic's (default: %(default)s)",
    )
    command.add_argument(
        "--thinking-replay",
        type=_thinking_replay,
        metavar="JSON",
        help="send Claude's thinking back, on the gateway image a CM-F30 run verified: "
        '{"image": its digest, "version": its x-litellm-version, "verified": the date, '
        '"run": the run\'s ID}; off without it',
    )
    command.add_argument(
        "--refusal-fallback",
        action="append",
        type=fallback_setting,
        default=[],
        metavar="ALIAS=FALLBACK",
        help="the alias a Claude alias's call goes to, once, when its model declines it "
        "(stop_reason refusal), for the rest of the run; repeat for more aliases. "
        "Without it a declined call ends the run as model_refused",
    )
    command.add_argument(
        "--skills-embedding-model",
        type=embedding_alias,
        help="the gateway's embedding model alias: skills are compared by meaning too",
    )
    command.add_argument(
        "--skills-metadata-model",
        type=embedding_alias,
        help="the alias of the imports' model pass whose topics, entry skills and short "
        "descriptions runs are given; none without it",
    )
    command.add_argument("--reasoning-effort", type=effort_setting, action="append", default=[])
    command.add_argument(
        "--messages-reasoning-effort",
        type=effort_setting,
        action="append",
        default=[],
        metavar="ROLE=EFFORT",
        help="a role's effort for an alias called through Messages, in place of "
        "--reasoning-effort's, as a default that differs there",
    )
    command.add_argument("--api-key-file", type=Path)
    command.add_argument("--min-isolation-tier", type=int, default=3)
    command.add_argument("--allow-unisolated", action="store_true")
    command.add_argument(
        "--max-turns",
        type=int,
        help=f"the model calls a main run makes before it pauses and asks the user to "
        f"continue for another block of as many or to stop (default {MAX_TURNS:,}; 0 for "
        f"the default; at most {TURNS_CEILING:,}). A run without a state directory has no "
        f"durable records to pause on and stops there with a report round",
    )
    command.add_argument(
        "--max-input-chars",
        type=int,
        help="stop the run cleanly (context_limit) before it is sent a longer conversation "
        f"(default {MAX_INPUT_CHARS:,} for a run that does not fold; none for a main run "
        "with a state directory, which folds within its ceiling)",
    )
    command.add_argument(
        "--context-ceiling",
        type=int,
        default=CEILING,
        help="MAIN's ceiling in tokens, capped by the model's input limit: its view folds "
        f"at three quarters of it (default {CEILING:,})",
    )
    command.add_argument(
        "--fold-chunk", type=int, help="the tokens a fold takes (default max(50,000, 0.2 C))"
    )
    for share, default, what in (
        ("words", 0.10, "the user's own words in the state block"),
        ("digest", 0.05, "the research-state digest in the state block"),
        ("region", 0.15, "the fold region"),
    ):
        command.add_argument(
            f"--{share}-share",
            type=float,
            default=default,
            help=f"the share of C for {what}, before λ scales it (default {default}); the "
            "labs set small shares to force overviews, pointers and spills",
        )
    command.add_argument(
        "--region-cap-share",
        type=float,
        help="the share of C, before λ, that current decisions may grow the fold region to "
        "(default: as far as the steady state allows); the labs set a small one to reach "
        "the shortening of decisions and the research_state stop",
    )
    command.add_argument(
        "--context-mode",
        choices=CONTEXT_MODES,
        help="how every run's older work is condensed, a delegated run's as its root's: "
        "folds (the default); skeleton, folds without the enrichment call; or "
        "provider_compaction, Anthropic's server-side compaction in place of folds, for "
        "Claude aliases called through the Messages API only",
    )
    command.add_argument(
        "--skeleton-only-folds",
        action="store_true",
        help="fold MAIN's view without the enrichment call: outlines built by code alone "
        "(--context-mode skeleton)",
    )
    command.add_argument(
        "--compaction-trigger",
        type=int,
        help="the provider_compaction mode's trigger in input tokens, at least 50,000 "
        "(default: 0.75 of the run's ceiling, where folds would start)",
    )
    command.add_argument(
        "--images",
        action="append",
        metavar="ALIAS",
        help="a model alias that accepts images, whatever the gateway's model information "
        "says: its runs are offered view_image; repeat for more aliases",
    )
    command.add_argument(
        "--fold-alias",
        help="the alias whose model writes the folds' narratives (default: MAIN's own)",
    )
    command.add_argument(
        "--input-limit",
        type=int,
        help="MAIN's model's input limit in tokens, without its output, where the gateway's "
        "model information gives none",
    )
    command.add_argument(
        "--watcher-model",
        help="the job watcher's model alias, which may be MAIN's; omitted: no check-ins",
    )
    command.add_argument(
        "--watcher-script", type=Path, help="scripted watcher replies for validation"
    )
    command.add_argument(
        "--watcher-calls-per-hour",
        type=int,
        default=60,
        help="durable per-project watcher call budget (default 60)",
    )
    command.add_argument("--watcher-first-check", type=float, default=300)
    command.add_argument("--watcher-interval", type=float, default=1800)
    command.add_argument(
        "--math-node",
        type=Path,
        help="operator-configured absolute Node path for document math checks",
    )
    command.add_argument(
        "--math-launcher", type=Path, help="operator-configured bounded math launcher"
    )
    command.add_argument(
        "--math-bundle", type=Path, help="operator-configured built math checker bundle"
    )
    command.add_argument(
        "--figure-launcher",
        type=Path,
        help="operator-configured bounded figure check launcher, run on --math-node by serve "
        "and at each run's closing (FG-20, FG-22)",
    )
    command.add_argument(
        "--figure-bundle", type=Path, help="operator-configured built figure checker bundle"
    )
    command.add_argument(
        "--reviewer-model", help="the consistency reviewer's model alias, which may be MAIN's"
    )
    command.add_argument(
        "--delegated-model", help="the model alias delegated runs call (default: MAIN's)"
    )
    command.add_argument(
        "--delegated-script", type=Path, help="scripted delegated replies for validation"
    )
    command.add_argument(
        "--reviewer-script", type=Path, help="scripted reviewer replies for validation"
    )
    review = ReviewConfig()
    command.add_argument(
        "--review-token-budget",
        type=int,
        default=review.token_budget,
        help="an optional cap on the tokens one consistency review may use over all its "
        "calls (default none: the gateway's budget alone stops spending)",
    )
    command.add_argument(
        "--review-calls-per-hour",
        type=int,
        default=review.calls_per_hour,
        help=f"the reviewer calls a project may make in an hour (default {review.calls_per_hour})",
    )
    command.add_argument(
        "--final-review",
        choices=get_args(FinalReview),
        default=review.final_review,
        help="when a run's final answer reaches the user: after, when the agent gives it, "
        "the final review running after it; or hold, after the final review and the turn "
        f"that answers its findings, or {FINAL_HOLD_SECONDS // 60} minutes "
        f"(default {review.final_review})",
    )


def _check_agent(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Refuse arguments of ``run`` or ``serve`` that do not go together."""
    if args.skeleton_only_folds and args.context_mode not in (None, "skeleton"):
        parser.error(f"--skeleton-only-folds is --context-mode skeleton, not {args.context_mode}")
    if args.compaction_trigger is not None:
        if _context_mode(args) != "provider_compaction":
            parser.error("--compaction-trigger needs --context-mode provider_compaction")
        if args.compaction_trigger < MIN_COMPACTION:
            parser.error(f"--compaction-trigger is at least {MIN_COMPACTION:,} tokens")
    if args.watcher_calls_per_hour < 1:
        parser.error("--watcher-calls-per-hour must be positive")
    try:
        ReviewConfig(
            token_budget=args.review_token_budget, calls_per_hour=args.review_calls_per_hour
        )
    except ValueError:
        parser.error(
            "--review-token-budget is 1,024 to 4,000,000, and --review-calls-per-hour 1 to 10,000"
        )
    if any(
        not math.isfinite(value) or value <= 0
        for value in (args.watcher_first_check, args.watcher_interval)
    ):
        parser.error("watcher intervals must be positive and finite")
    if args.watcher_model is not None:
        if args.state_dir is None:
            parser.error("--watcher-model needs --state-dir for durable accounting")
        if args.watcher_script is None and args.model_url is None:
            parser.error("--watcher-model needs --model-url or --watcher-script")
    elif args.watcher_script is not None:
        parser.error("--watcher-script needs --watcher-model")
    configured_math = (args.math_node, args.math_launcher, args.math_bundle)
    if any(v is not None for v in configured_math) and (
        any(v is None or not v.is_absolute() for v in configured_math) or args.state_dir is None
    ):
        parser.error("math checks need --state-dir and all three absolute --math-* paths")
    configured_figures = (args.figure_launcher, args.figure_bundle)
    if any(v is not None for v in configured_figures) and (
        any(v is None or not v.is_absolute() for v in configured_figures) or args.math_node is None
    ):
        parser.error("figure checks need --math-node and both absolute --figure-* paths")
    if args.reviewer_model is not None:
        if args.state_dir is None:
            parser.error("--reviewer-model needs --state-dir for durable snapshots")
        if args.reviewer_script is None and args.model_url is None:
            parser.error("--reviewer-model needs --model-url or --reviewer-script")
    elif args.reviewer_script is not None:
        parser.error("--reviewer-script needs --reviewer-model")
    if args.delegated_model is not None:
        if args.delegated_script is None and args.model_url is None:
            parser.error("--delegated-model needs --model-url or --delegated-script")
    elif args.delegated_script is not None:
        parser.error("--delegated-script needs --delegated-model")
    if args.model_url is not None and args.api_key_file is None:
        parser.error("--model-url needs --api-key-file")
    efforts = getattr(args, "reasoning_effort", [])
    if efforts and args.model_url is None:
        parser.error("--reasoning-effort needs --model-url")
    if len({role for role, _ in efforts}) != len(efforts):
        parser.error("--reasoning-effort repeats a role")
    on_messages = getattr(args, "messages_reasoning_effort", [])
    if on_messages and args.model_url is None:
        parser.error("--messages-reasoning-effort needs --model-url")
    if len({role for role, _ in on_messages}) != len(on_messages):
        parser.error("--messages-reasoning-effort repeats a role")
    if args.api and args.model_url is None:
        parser.error("--api needs --model-url")
    if len({alias for alias, _ in args.api}) < len(set(args.api)):
        parser.error("--api names two adapters for one alias")
    fallbacks = getattr(args, "refusal_fallback", [])
    if fallbacks and args.model_url is None:
        parser.error("--refusal-fallback needs --model-url")
    if len({alias for alias, _ in fallbacks}) < len(set(fallbacks)):
        parser.error("--refusal-fallback names two fallbacks for one alias")
    if getattr(args, "skills_embedding_model", None) is not None and args.model_url is None:
        parser.error("--skills-embedding-model needs --model-url")
    if args.max_input_chars is not None and args.max_input_chars < 1:
        parser.error("--max-input-chars must be at least 1")
    if args.max_turns is not None and not 0 <= args.max_turns <= TURNS_CEILING:
        parser.error(f"--max-turns is 0 (the default, {MAX_TURNS:,}) to {TURNS_CEILING:,}")
    for flag in ("context_ceiling", "fold_chunk", "input_limit"):
        if (value := getattr(args, flag, None)) is not None and value < 1:
            parser.error(f"--{flag.replace('_', '-')} must be at least 1")
    for flag in ("words_share", "digest_share", "region_share", "region_cap_share"):
        if (value := getattr(args, flag, None)) is not None and not 0 < value <= 0.5:
            parser.error(f"--{flag.replace('_', '-')} must be above 0 and at most 0.5")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sandbox-science-harness")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run one task to an answer")
    _agent_arguments(run)
    run.add_argument("--project", required=True)
    run.add_argument("--session", required=True)
    where = run.add_mutually_exclusive_group(required=True)
    where.add_argument("--environment", help="run in this environment as it is")
    where.add_argument("--state-dir", type=Path, help="the projects' records (W3)")
    run.add_argument(
        "--dedicated",
        action="store_true",
        help="with --state-dir: a new session gets an environment of its own",
    )
    run.add_argument(
        "--research-template",
        choices=TEMPLATE_IDS,
        help="optional original research framing; preserves offered tools and permissions",
    )
    run.add_argument(
        "--run-id",
        help="name the run (default: a new random ID). Under a reused ID, a call identical "
        "to one already made in the same place returns its earlier result, marked replayed",
    )
    run.add_argument("--transcript", type=Path)
    run.add_argument("task")
    serve = commands.add_parser(
        "serve", help="run the sessions' main agent for the GUI's messages, until stopped"
    )
    _agent_arguments(serve)
    serve.add_argument("--state-dir", type=Path, required=True, help="the projects' records")
    serve.add_argument(
        "--log-level",
        type=str.upper,
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        default="INFO",
        help="logging level; SS_LOG_FORMAT=json makes the log JSON lines",
    )
    serve.add_argument(
        "--poll", type=float, default=POLL_SECONDS, help="seconds between looks at the store"
    )
    serve.add_argument(
        "--run-share",
        type=int,
        help="the percent of a project's daily cost limit one run may use, when the project "
        "has a limit (none by default); each run stops once the project reaches its limit",
    )
    add_parsers(commands)
    add_skills_parser(commands)
    add_classify_parser(commands)
    add_tool_mix_parser(commands)
    add_managed_parser(commands)
    args = parser.parse_args(argv)
    if args.command == "managed":
        return managed(args)
    if args.command == "classify-draft":
        return classify_draft(args)
    if args.command == "tool-mix":
        return tool_mix(args)
    if args.command == "skills":
        if args.action == "import" and args.archive is not None and args.ref is not None:
            parser.error("--ref goes with --git")
        if (
            args.action == "import"
            and (args.embedding_model is not None or args.metadata_model is not None)
            and (args.model_url is None or args.api_key_file is None)
        ):
            parser.error(
                "--embedding-model and --metadata-model need --model-url and --api-key-file"
            )
        try:
            return skills(args)
        except (ProjectError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    if args.command == "ledger":
        try:
            return ledger(args)
        except (ProjectError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    if args.command == "document":
        try:
            return document(args)
        except (ProjectError, OSError, UnicodeDecodeError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    match args.command:
        case "run":
            _check_agent(parser, args)
            if args.dedicated and args.state_dir is None:
                parser.error("--dedicated needs --state-dir")
            if args.state_dir is not None and args.run_id is not None:
                try:
                    TypeAdapter(Identifier).validate_python(args.run_id)
                except ValidationError:
                    parser.error(
                        "with --state-dir, --run-id names the run's record: use letters, "
                        "digits, '.', '_' and '-', starting with a letter or digit"
                    )
            action = _run(args)
        case "serve":
            _check_agent(parser, args)
            if not math.isfinite(args.poll) or args.poll <= 0:
                parser.error("--poll must be positive and finite")
            if args.run_share is not None and not 1 <= args.run_share <= 100:
                parser.error("--run-share is a percent, 1 to 100")
            configure_logging("harness", level=args.log_level)
            action = _serve(args)
        case "project":
            if args.action == "create" and (args.profile is None or args.policy is None):
                parser.error("project create needs --profile and --policy")
            if args.action == "revise" and args.policy is None:
                parser.error("project revise needs --policy")
            if args.worker is not None and args.token_file is None:
                parser.error("--worker needs --token-file")
            action = project(args)
        case _:
            if args.action == "close" and (args.worker is None or args.token_file is None):
                parser.error("session close needs --worker and --token-file")
            if args.worker_ca_file is not None and not str(args.worker).startswith("https://"):
                parser.error("--worker-ca-file needs an https:// --worker")
            if args.action == "open" and args.worker is not None:
                parser.error("session open needs no worker: the first run creates its environment")
            action = session(args)
    try:
        return asyncio.run(action)
    except (WorkerAPIError, ModelError, ProjectError, DocumentError, ControlError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        if args.command != "serve":
            raise
        print("stopped: runs in progress end interrupted", file=sys.stderr)
        return 0
