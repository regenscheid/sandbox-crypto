# SPDX-License-Identifier: MIT
"""The platform's own text, walked to what a run's model reads with a large pack pinned.

Each row of ``CASES`` is a run of one role whose model reads the platform's essential
text: the main run, a delegated task and a delegated check. The project pins the
repository's built-in skills beside a synthetic pack of 170 skills sized like the owner's
crypto pack (names of about 37 characters, descriptions of about 225, four entry skills,
fifteen topics), which the third test run pinned for the first time; the pack is written
here, under the MIT License. A row asserts what the run's first model call is given: its
prompt's standing research rules whole, naming the platform; the skills index shortened
by topic, with each built-in skill's description, the pack's entry skills with theirs and
every other skill by name.

The rows after the table walk the other places a large pack could crowd the built-in
skills out (a discovery notice, a skills search) and the reply to a cell whose kernel was
stopped when it ran past its time. The model is scripted; runs go through the CLI and
the real stores (``loop_harness``), and the cell's reply through a toolbox whose worker
answers as the real one did in the run.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, cast

import pytest

from sandbox_science.contracts import (
    CellRequest,
    ErrorInfo,
    ErrorKind,
    Execution,
    ExecutionState,
    KernelInfo,
    Result,
)
from sandbox_science.orchestrator import capabilities as caps
from sandbox_science.orchestrator import standing
from sandbox_science.orchestrator.context.history import body
from sandbox_science.orchestrator.documents import USER
from sandbox_science.orchestrator.jobs import JOB_SPECS
from sandbox_science.orchestrator.notices import SKILLS, SKILLS_WORDS
from sandbox_science.orchestrator.projects import ProjectStore, RunRecord
from sandbox_science.orchestrator.prompts import PromptPins
from sandbox_science.orchestrator.skills import SkillStore, builtin, snapshot
from sandbox_science.orchestrator.skills.builtin import DELEGATING, ROLES
from sandbox_science.orchestrator.skills.derive import VERSION as PASS_VERSION
from sandbox_science.orchestrator.skills.index import ENTRY_CUT, cut
from sandbox_science.orchestrator.skills.sources import Fetched, PackFile
from sandbox_science.orchestrator.tools import Toolbox
from sandbox_science.orchestrator.worker_client import WorkerClient

from .loop_harness import DELEGATED, PROJECT, Harness, Reply, call, own
from .loop_harness import gateway as gateway
from .loop_harness import harness as harness
from .loop_harness import worker as worker
from .scripted import PURPOSE, ToolCall
from .test_delegation import CHECK, submitted, wait
from .test_delegation import delegating as delegating
from .test_tool_groups import domain
from .test_tool_journal import CONTEXT

SHIPPED: Final = Path(__file__).resolve().parents[3] / "skills" / "builtin"
"""The repository's built-in skills, which these runs ship as an installed harness does."""
PASS: Final = "pass"
"""The alias of the import pass whose topics and entry skills the runs are given."""
SOURCE: Final = "crypto"
TOPICS: Final = (
    "Symmetric",
    "Public key",
    "Lattices",
    "Multivariate",
    "Hashes",
    "Protocols",
    "Codes",
    "Isogenies",
    "Proofs",
    "Statistics",
    "Implementations",
    "Parameters",
    "Literature",
    "Formal methods",
    "Side channels",
)
TECHNIQUES: Final = (
    "differential-trail",
    "linear-hull",
    "algebraic-degree",
    "rank-reproduction",
    "key-recovery",
    "cost-estimator",
    "attack-transfer",
    "claim-auditor",
    "literature-extractor",
    "falsification-planner",
    "structure-mapper",
)
ENTRY_SKILLS: Final = (
    "route-cryptanalysis",
    "route-proofs-and-models",
    "route-computation",
    "route-literature-review",
)
RANK: Final = "rank-reproduction"
"""The technique whose skills, one per topic, say the words of the run's task: fifteen
skills of the pack that outscore any built-in skill on it."""
TASK: Final = (
    "Reproduce the Macaulay matrix rank table of the SNOVA paper, ePrint 2024/096: read "
    "the paper and measure each cell."
)
QUERY: Final = "read the paper's rank table from its eprint report"


def _slug(topic: str) -> str:
    return topic.lower().replace(" ", "-")


def _description(topic: str, technique: str) -> str:
    """A skill's description, a plain front-matter scalar (no colon and space in it)."""
    if technique == RANK:
        return (
            f"Reproduces a paper's Macaulay matrix rank table from its ePrint report for "
            f"{topic.lower()} schemes. It reads the paper, rebuilds each matrix, measures its "
            "rank and compares it with the table cell by cell. Use it to reproduce a "
            "published rank table."
        )
    method = technique.replace("-", " ")
    return (
        f"Works through {topic.lower()} questions with the {method} method. It states the "
        "model and parameters, checks each step against a small known case, separates "
        "what was measured from what was assumed, and records what holds and what stays "
        f"open. Use it for {topic.lower()} {method} work."
    )


def _pack() -> dict[str, tuple[str, str | None]]:
    """The pack's skills, by name: each one's description and topic (none for an entry
    skill)."""
    skills: dict[str, tuple[str, str | None]] = {}
    for name in ENTRY_SKILLS:
        area = name.removeprefix("route-").replace("-", " ")
        skills[name] = (
            f"Routes {area} work to the pack's specialist skills. It reads the request, picks "
            "the methods that apply, runs them in order and keeps a record of which "
            "specialist instructions contributed to the result.",
            None,
        )
    for topic in TOPICS:
        for technique in TECHNIQUES:
            skills[f"{_slug(topic)}-{technique}-analysis"] = (
                _description(topic, technique),
                topic,
            )
    # One more, so that the pack has 170 skills.
    skills["parameters-security-level-calculator"] = (
        _description("Parameters", "cost-estimator"),
        "Parameters",
    )
    assert len(skills) == 170
    return skills


PACK: Final = _pack()


def pin_pack(state: Path) -> None:
    """Import the pack as an archive, with what its import pass derived (topics and entry
    skills, for the alias ``PASS``), and pin it in the project."""
    files = {
        f"{name}/SKILL.md": f"---\nname: {name}\ndescription: {text}\n---\nThe body of {name}.\n"
        for name, (text, _) in PACK.items()
    }
    packed = tuple(PackFile(path, text.encode()) for path, text in files.items())
    digest = hashlib.sha256(repr(sorted(files.items())).encode()).hexdigest()
    found = snapshot(Fetched("archive", "crypto.tar", "", packed, (), archive_sha256=digest))
    assert sorted(skill.name for skill in found.skills) == sorted(PACK)
    topics: dict[str, list[str]] = {}
    for name, (_, topic) in PACK.items():
        if topic is not None:
            topics.setdefault(topic, []).append(name)
    derived = {"topics": topics, "entry": list(ENTRY_SKILLS), "descriptions": {}, "bindings": {}}
    projects = ProjectStore(state)
    try:
        store = SkillStore(projects.control)
        store.add(SOURCE, found, USER)
        store.add_metadata(found.sha256, PASS, PASS_VERSION, "scripted", derived, [])
        store.pin(PROJECT, SOURCE, USER)
    finally:
        projects.close()


def shipped_descriptions() -> dict[str, str]:
    """Each built-in skill's description, from its front matter."""
    found: dict[str, str] = {}
    for path in sorted(SHIPPED.glob("*/SKILL.md")):
        front = path.read_text(encoding="utf-8").split("\n---\n", 1)[0]
        (line,) = [line for line in front.splitlines() if line.startswith("description: ")]
        found[path.parent.name] = line.removeprefix("description: ")
    return found


@pytest.fixture
def large_pack(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> Harness:
    """The project pins the built-in skills, as an installed harness ships them, and the
    170-skill pack."""
    monkeypatch.setattr(builtin, "ROOT", SHIPPED)
    pin_pack(harness.state)
    return harness


# --- What each role's first model call is given -----------------------------------------


STANDING: Final[dict[str, tuple[str, ...]]] = {
    "main": (
        "## Standing research rules",
        "This is the Cryptography Atlas research platform.",
        "These rules win over any loaded skill that says otherwise",
        "Find and read papers in the paper library first when it is offered, even one "
        "the request names by its archive number",
        "A limit stops a method, not the question.",
        "measure your method's time and memory on a smaller case",
        "not from a worst-case bound",
        "a different algorithm or representation, a smaller instance that settles the same "
        "question, reusing work already done, out-of-core storage",
        "When you finish short of what was asked, account for each item left undone: what "
        "you tried",
        "the limit that stopped each attempt and who set it",
        "a cap you chose stops that attempt, not the method",
        "and another method and why not, or say plainly that you did not attempt it",
        "when a limit you could ask the user to lift stops an item and nothing they said "
        "settles it, ask before you give it up.",
        "A cross-check rebuilds every number it reports from the raw outputs",
        "it never asserts the value the source predicts",
        "When you exclude a kind of case from a sample, also measure the quantity on a "
        "sample that keeps it, and report both.",
    ),
}
"""The standing rules' words each role's prompt holds: the platform's name, the rules
that win over a loaded skill, and each rule."""
STANDING["task"] = (
    *(
        said.replace("the request", "the brief")
        for said in STANDING["main"]
        if "ask the user" not in said and not said.startswith("When you finish short")
    ),
    "When you give work up, finishing short of your brief or recording a track step blocked "
    "or skipped, account for each item left undone: what you tried",
    "nothing in your brief settles it, report it to your parent with message_parent before "
    "you give it up, and say so in your result",
    "names that message's message_id as its attempt's reported, or gives settled_by: brief "
    "where your brief settles the limit.",
)
STANDING["check"] = STANDING["task"]


@dataclass(frozen=True)
class Case:
    """One role's first model call: how the root run gets there, and what that role's
    run is given of the built-in skills."""

    role: str
    root: tuple[Reply, ...]
    """The root run's script."""
    child: tuple[Reply, ...]
    """The delegated run's script, for a delegated role."""
    builtin: tuple[str, ...]
    """The built-in skills the role's run gets."""


def _shipped(role: str) -> tuple[str, ...]:
    """The built-in skills a run of ``role`` gets here: a delegated run's, but those that
    teach delegating, as its project allows one level (``delegating``)."""
    if role == "main":
        return tuple(sorted(name for name, roles in ROLES.items() if "main" in roles))
    return tuple(
        sorted(
            name for name, roles in ROLES.items() if "delegated" in roles and name not in DELEGATING
        )
    )


TASK_RESULT: Final = {"status": "complete", "summary": "Read the rank table (table.txt)."}
CASES: Final = (
    Case("main", (Reply("Done."),), (), _shipped("main")),
    Case(
        "task",
        (
            Reply(calls=[call("delegate", task="Read the SNOVA paper's rank table.")]),
            wait(),
            Reply("The task read the table."),
        ),
        tuple(submitted(TASK_RESULT, "Submitted.")),
        _shipped("task"),
    ),
    Case(
        "check",
        (Reply(calls=[CHECK]), wait(), Reply("C-1 holds.")),
        tuple(submitted()),
        _shipped("check"),
    ),
)


def _system(case: Case, harness: Harness, record: RunRecord) -> str:
    if case.role == "main":
        return cast(str, record.messages[0]["content"])
    first = harness.gateway.children[0]
    system = str(first[0]["content"])
    assert system.startswith(DELEGATED)
    return system


@pytest.mark.parametrize("case", CASES, ids=[case.role for case in CASES])
async def test_each_role_is_given_the_standing_rules_and_the_built_in_skills(
    delegating: Harness, monkeypatch: pytest.MonkeyPatch, case: Case
) -> None:
    monkeypatch.setattr(builtin, "ROOT", SHIPPED)
    pin_pack(delegating.state)
    record = await delegating.run(
        "root",
        list(case.root),
        delegated=list(case.child),
        task=TASK,
        options=["--skills-metadata-model", PASS],
    )
    system = _system(case, delegating, record)
    flat = " ".join(system.split())
    missing = [said for said in STANDING[case.role] if said not in flat]
    assert missing == [], f"the {case.role} prompt lacks its standing rules: {missing}"
    whole = standing.MAIN if case.role == "main" else standing.DELEGATED
    assert system.count(whole) == 1  # the section whole, once, before any skill's text
    assert system.index(whole) < system.index("Skills: procedures from the skill packs")
    described = shipped_descriptions()
    for name in case.builtin:
        line = f"- builtin/{name}: {cut(described[name], ENTRY_CUT)}"
        assert line in system, f"the index lacks {name}'s description"
    for name in ENTRY_SKILLS:
        line = f"- {SOURCE}/{name} [entry]: {cut(PACK[name][0], ENTRY_CUT)}"
        assert line in system, f"the index lacks the entry skill {name}"
    named = re.findall(rf"^- {SOURCE} · [^:]+: (.+)$", system, re.MULTILINE)
    listed = {name for line in named for name in line.split(", ")}
    assert listed == set(PACK) - set(ENTRY_SKILLS)
    if case.role == "main":
        pins = record.prompt_provenance
        assert isinstance(pins, PromptPins)
        assert pins.skills is not None
        assert (pins.skills.skills, pins.skills.shortening) == (170 + len(case.builtin), "topics")


# --- Discovery and search -----------------------------------------------------------------


def _notices(messages: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The payloads of the discovery notices among ``messages``."""
    found: list[dict[str, Any]] = []
    for message in messages:
        text = body(str(message.get("content"))) if message.get("role") == "user" else ""
        for framing in (SKILLS, SKILLS_WORDS):
            if text.startswith(framing.text):
                found.append(cast(dict[str, Any], json.loads(text[len(framing.text) :])))
    return found


async def test_a_large_packs_matches_leave_the_built_in_skills_that_match_in_the_notice(
    large_pack: Harness,
) -> None:
    """Fifteen of the pack's skills match the task better than the built-in skill for
    papers; the notice still shows the built-in skill, as it shows the pack's best."""
    record = await large_pack.run(
        "run-1", [Reply("Done.")], task=TASK, options=["--skills-metadata-model", PASS]
    )
    (notice,) = _notices(record.messages)
    shown = [item["id"] for item in notice["skills"]]
    assert "builtin/literature-search" in shown, shown
    assert sum(skill.startswith(f"{SOURCE}/") for skill in shown) == 5, shown


async def test_a_search_a_large_pack_answers_still_returns_the_built_in_skill_it_matches(
    large_pack: Harness,
) -> None:
    record = await large_pack.run(
        "run-1",
        [Reply(calls=[call("skills", action="search", query=QUERY)]), Reply("Done.")],
        options=["--skills-metadata-model", PASS],
    )
    (result,) = [
        json.loads(body(str(m["content"]))) for m in own(record) if m.get("role") == "tool"
    ]
    found = [item["id"] for item in result["found"]]
    assert "builtin/literature-search" in found, found
    assert sum(skill.startswith(f"{SOURCE}/") for skill in found) == 8, found


# --- A cell that ran past its time ----------------------------------------------------------


class StoppedKernel:
    """A worker whose first cell runs past its time and whose kernel, ignoring the
    interrupt, is stopped, as the run's dense pilot was; the next cell starts the kernel
    afresh. Each result is as the real worker gave it in the run."""

    def __init__(self) -> None:
        self.kernel = KernelInfo(kernel_id="krn-s-sage", language="sage", generation=1)
        self.cells = 0

    async def run(self, request: Any, on_submitted: Any = None, **_: Any) -> Execution:
        assert isinstance(request, CellRequest)
        self.cells += 1
        now = datetime.now(UTC)
        if self.cells == 1:
            state = ExecutionState.TIMED_OUT
            result = Result(
                status="aborted",
                error=ErrorInfo(
                    kind=ErrorKind.TIMED_OUT,
                    message="the kernel ignored interruption and was stopped; the next "
                    "admitted cell starts fresh",
                ),
                kernel=self.kernel,
                running_kernels=(),
                state_lost=True,
            )
        else:
            self.kernel = self.kernel.model_copy(update={"generation": 2})
            state = ExecutionState.SUCCEEDED
            result = Result(
                status="ok",
                execution_count=1,
                kernel=self.kernel,
                running_kernels=(self.kernel,),
                state_lost=True,
            )
        execution = Execution(
            execution_id=f"exe-{self.cells}",
            attempt_id=f"att-{self.cells}",
            operation_id=request.operation_id,
            kind="cell",
            context=request.context,
            state=state,
            submitted_at=now,
            kernel=self.kernel,
            result=result,
        )
        if on_submitted is not None:
            on_submitted(execution, True)
        return execution


async def test_a_cell_whose_kernel_was_stopped_past_its_time_is_told_what_happened() -> None:
    """The run's pilot cell ran past its 300 s, and its reply said the kernel restarted
    before it. It is told instead that it ran past its time and its kernel was stopped,
    with its state; a long computation's place, a background job, is offered with it;
    the next cell is told its kernel restarted before it, which is so."""
    box = Toolbox(
        cast(WorkerClient, StoppedKernel()),
        CONTEXT,
        languages=("sage",),
        features=("jobs",),
        capabilities=caps.main([caps.jobs(domain(JOB_SPECS))]),
    )
    assert "start_job" not in {spec.name for spec in box.specs}
    first = await box.call(_cell(1, "M = matrix(GF(16), 36480, 26334); M.rank()"), "op-1")
    told = json.loads(first.text)
    assert "restarted before this cell" not in told["state_lost"], told
    assert "ran past its time limit" in told["state_lost"], told
    assert "start_job" in told["note"], told
    assert "start_job" in {spec.name for spec in box.specs}
    second = await box.call(_cell(2, "1 + 1"), "op-2")
    assert json.loads(second.text)["state_lost"].startswith("the kernel restarted before")


def _cell(number: int, code: str) -> ToolCall:
    return ToolCall(f"call-{number}", "sage", json.dumps({"code": code, "purpose_note": PURPOSE}))
