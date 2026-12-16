# SPDX-License-Identifier: MIT
"""Normal-launcher confined agent runtime; lifecycle authority stays on the host.

The runtime's sandbox reaches the worker, the model gateway's routes and control's runtime
listener, and nothing else: it has no MCP endpoint, middleware, provider, project label or
binding (docs/specs/connector-sandboxes.md, CS-8). With ``[mcp_direct]`` each project's
connector sandbox makes that project's MCP requests (connectors.py), and ``control.json``
names them in ``connectors``.
"""

from __future__ import annotations

import json
import secrets
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit, urlunsplit

from sandbox_science.policy.openshell import (
    OrchestratorTarget,
    SandboxFilesystem,
    ServiceEndpoint,
    compile_orchestrator,
)

from . import mcp, parts, registrar, runtime_owner, sandboxes
from .config import (
    LauncherConfig,
    LauncherError,
    ModelConfig,
    OrchestratorConfig,
    RunServiceConfig,
    SkillsConfig,
)
from .runtime_binding import WorkerBinding
from .state import Layout, ensure_token, private_dir, write_private
from .supervise import Part, Supervisor, passed


def configured(config: LauncherConfig) -> OrchestratorConfig:
    if config.orchestrator is None:
        raise LauncherError(
            "normal startup requires [orchestrator] image and revision; "
            "no host agent fallback is available"
        )
    return config.orchestrator


def _directory(layout: Layout) -> Path:
    return private_dir(layout.root / "orchestrator")


def _ownership(layout: Layout) -> runtime_owner.FileOwnership:
    return runtime_owner.FileOwnership(layout.root / "orchestrator" / "sandbox.json")


def recorded(layout: Layout) -> runtime_owner.Owned | None:
    return _ownership(layout).read()


def _binding(config: LauncherConfig, layout: Layout) -> runtime_owner.Binding:
    """The runtime sandbox's binding, through the worker: one made before connector
    sandboxes, which bound it to its one MCP project's revision, is removed as it goes."""
    api = sandboxes.WorkerApi(parts.worker_url(config), layout.token("launcher-worker"))
    return WorkerBinding(api, config.mcp_project())


async def delete_recorded(config: LauncherConfig, layout: Layout) -> bool:
    """Retain uncertain ownership; only confirmed original-identity deletion permits
    replacement. The deleted sandbox's binding goes with it. A record that never got an
    ID (a create the gateway refused) is cleared once the gateway answers that no
    sandbox has its name."""
    return await runtime_owner.delete_recorded(
        _ownership(layout),
        mcp.OpenShell(config),
        timeout=config.stop_timeout,
        binding=_binding(config, layout),
        reconcile_absent=True,
    )


def reachable(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.hostname in ("127.0.0.1", "localhost", "::1"):
        port = f":{parsed.port}" if parsed.port is not None else ""
        return urlunsplit(parsed._replace(netloc="host.openshell.internal" + port))
    return url


def endpoint(url: str) -> ServiceEndpoint:
    """A service URL as an OpenShell policy endpoint, as the sandbox reaches it."""
    parsed = urlsplit(reachable(url))
    if parsed.hostname is None or parsed.scheme not in ("http", "https"):
        raise LauncherError("runtime service needs an explicit HTTP(S) endpoint")
    return ServiceEndpoint(
        host=parsed.hostname, port=parsed.port or (443 if parsed.scheme == "https" else 80)
    )


def runtime_target(
    *,
    worker: str,
    model: str,
    control: str,
    python: str,
    relay_tls: bool = False,
) -> OrchestratorTarget:
    """The services the agent runtime's sandbox may reach, and nothing else: of the model
    gateway, only the routes the runtime calls under the URL's path. With ``relay_tls``,
    OpenShell relays the runtime's own TLS to control and the worker, whose certificates
    come from a private CA the runtime pins (Kubernetes)."""
    private = {"relay_tls": relay_tls}
    return OrchestratorTarget(
        worker_api=endpoint(worker).model_copy(update=private),
        model_gateway=endpoint(model),
        model_gateway_path=urlsplit(model).path.rstrip("/"),
        state_service=endpoint(control).model_copy(update=private),
        binaries=(python + "*",),
        filesystem=SandboxFilesystem(
            read_only=("/opt/sandbox-science", "/usr/share/sandbox-science")
        ),
    )


def control_models(model: ModelConfig, skills: SkillsConfig, revision: str) -> dict[str, Any]:
    """The model part of ``control.json``, which the Kubernetes runtime manager reads back
    (``ControlModels``) to derive the runtime's settings from what control runs with."""
    return {
        "main": model.name,
        "apis": model.api,
        "default_api": model.default_api,
        "reasoning_effort": model.effective_efforts(),
        "messages_reasoning_effort": model.messages_reasoning_effort,
        "reviewer": model.reviewer,
        "watcher": model.watcher,
        "delegated": model.delegated,
        "agent_models": list(
            dict.fromkeys(alias for alias in (model.name, model.delegated, model.reviewer) if alias)
        ),
        "embedding": skills.embedding_model,
        "metadata": skills.metadata_model,
        "image_revision": revision,
    }


def run_settings(model: ModelConfig, service: RunServiceConfig, recover: bool) -> dict[str, Any]:
    """The run service's settings in ``control.json``."""
    settings: dict[str, Any] = {
        "cost_limits": True,
        "image_aliases": list(model.images),
        "recover_interrupted": recover,
    }
    if service.context_ceiling is not None:
        settings["ceiling"] = service.context_ceiling
    if service.max_turns:
        settings["max_turns"] = service.max_turns
    if service.run_share is not None:
        settings["run_share"] = service.run_share / 100
    if service.context_mode != "folds":  # the configuration refuses provider_compaction here
        settings["context_mode"] = service.context_mode
    for name in (
        "watcher_calls_per_hour",
        "watcher_first_check",
        "watcher_interval",
        "review_token_budget",
        "review_calls_per_hour",
        "final_review",
    ):
        if (value := getattr(model, name)) is not None:
            settings[name] = value
    return settings


def checks(node: str, build: Path) -> dict[str, str]:
    """The math and figure checkers' files in ``control.json``, from their build."""
    return {
        "node": node,
        "math_launcher": str(build / parts.MATH_FILES[0]),
        "math_bundle": str(build / parts.MATH_FILES[1]),
        "figure_launcher": str(build / parts.FIGURE_FILES[0]),
        "figure_bundle": str(build / parts.FIGURE_FILES[1]),
    }


def connector_access(config: LauncherConfig, layout: Layout) -> dict[str, Any] | None:
    """``control.json``'s ``connectors`` (CS-23): control's connector listener, the directory
    of each project's registration, which the connector owner writes, the operator's bound
    on connector projects and the canaries' interval. The servers, what the index says of
    them and the connector projects are the managed records' (MC-26), which ``up`` writes
    from ``[mcp_direct]`` as the file ``launcher``."""
    spec = config.mcp_direct
    if spec is None:
        return None
    access: dict[str, Any] = {
        "listen": configured(config).connector_listen,
        "directory": str(layout.root / "connectors"),
        "max": spec.max_connectors,
    }
    if config.canaries.enabled:
        # Each project's canaries, through its own connector (CS-19).
        access["canaries"] = {"interval": config.canaries.interval}
    return access


def sealing_key_file(layout: Layout) -> Path:
    """The registrar's private key on a host (MC-19): the launcher's alone, mode 600 in a
    directory of mode 700 under its state directory."""
    return private_dir(layout.root / "sealing") / "registrar.json"


def approval_commands(config: LauncherConfig, layout: Layout) -> dict[str, str]:
    """``control.json``'s ``approval_commands`` (MC-16): how the operator approves a policy
    entry on this host, and where the pool ceiling and the bound on connector projects are."""
    worker = parts.commands(config) / parts.WORKER
    environments = config.openshell.environments
    return {
        "policy": f"{worker} policy add --settings {layout.worker_settings} --project "
        "{project} {project}.yaml",
        "ceiling": f"the pool ceiling, {environments.ceiling}, then sandbox-science up",
        "max": "[mcp_direct] max_connectors in the launcher's config, then sandbox-science up",
        "provider": "[mcp_direct] providers in the launcher's config, the providers the "
        "connectors may attach, then sandbox-science up",
    }


def prepare(config: LauncherConfig, layout: Layout) -> tuple[Path, Path]:
    """Write scoped configuration and generated capability tokens, never read model keys."""
    runtime, directory = configured(config), _directory(layout)
    upload = private_dir(directory / "upload")
    generation = "runtime-" + secrets.token_hex(12)
    token = layout.token("runtime-control")
    write_private(token, secrets.token_urlsafe(32) + "\n")
    control_url = f"http://{runtime.control_listen}"
    target = runtime_target(
        worker=parts.worker_url(config),
        model=config.model.url,
        control=control_url,
        python=runtime.python,
    )
    # The platform services alone: each project's MCP requests leave from its connector
    # sandbox (CS-8).
    policy = compile_orchestrator(target)
    write_private(directory / "policy.yaml", policy.to_yaml())
    write_private(directory / "generation", generation + "\n")
    model, service = config.model, config.run_service
    host: dict[str, Any] = {
        "state_dir": str(layout.control),
        "listen": runtime.control_listen,
        "worker": parts.worker_url(config),
        "worker_token_file": str(layout.token("harness-worker")),
        "runtime_token_file": str(token),
        "generation": generation,
        "generation_file": str(directory / "generation"),
        "projects": [project.id for project in config.projects],
        **control_models(model, config.skills, runtime.revision),
        "settings": run_settings(model, service, runtime.recover_infrastructure),
    }
    if service.math_checks is not None:
        host["checks"] = checks(parts.node(config) or service.node, service.math_checks)
    access = connector_access(config, layout)
    if access is not None:
        # The run service's connector calls go to each project's connector sandbox.
        host["connectors"] = access
        # The workspace's "Check availability" (POST /mcp-check) and the connectors' status
        # (GET /mcp-status), with a token of its own.
        check = directory / "workspace-check.sha256"
        write_private(check, ensure_token(layout.token(parts.CHECK_CALLER)) + "\n")
        host["check_token_sha256_file"] = str(check)
        # The launcher's fence of a project reaches control at once (POST /connectors/fence),
        # with a token of its own (CS-10, CS-29).
        fence = directory / "launcher-fence.sha256"
        write_private(fence, ensure_token(layout.token(parts.FENCE_CALLER)) + "\n")
        host["fence_token_sha256_file"] = str(fence)
        host["approval_commands"] = approval_commands(config, layout)
        # The registrar's key pair, made once (MC-19): control gets its public half, the
        # only half this process reads.
        made = registrar.make_key(sealing_key_file(layout), f"host-{secrets.token_hex(8)}")
        host["sealing"] = made.model_dump(mode="json")
    aliases = tuple(
        dict.fromkeys(
            alias
            for alias in (
                model.name,
                model.reviewer,
                model.watcher,
                model.delegated,
                config.skills.metadata_model,
                config.skills.embedding_model,
            )
            if alias
        )
    )
    agent = runtime_owner.agent_settings(
        control_url=reachable(control_url),
        model_url=reachable(model.url),
        models=aliases,
        apis=model.api,
        default_api=model.default_api,
        reasoning_effort=model.effective_efforts(),
        embedding=config.skills.embedding_model,
        thinking_replay=model.thinking_replay.model_dump(mode="json")
        if model.thinking_replay
        else None,
        refusal_fallback=model.refusal_fallback,
        generation=generation,
    )
    write_private(directory / "control.json", json.dumps(host) + "\n")
    write_private(upload / "runtime.json", json.dumps(agent) + "\n")
    return directory, upload


class Connectors(Protocol):
    """The connector sandboxes' owner, which starts them once control runs
    (``connectors.ConnectorOwner``)."""

    async def start(self) -> None: ...


async def start(
    config: LauncherConfig,
    layout: Layout,
    supervisor: Supervisor,
    connectors: Connectors | None = None,
) -> None:
    """Start the trusted capabilities, then each project's connector sandbox, then the VM
    agent service; never execute a host loop."""
    configured(config)
    await delete_recorded(config, layout)
    directory, upload = prepare(config, layout)
    await supervisor.start(
        Part(
            "control-service",
            [
                str(parts.commands(config) / "sandbox-science-control"),
                "--settings",
                str(directory / "control.json"),
            ],
            directory,
            ready_line="control capability service ready",
            restart=configured(config).recover_infrastructure,
            required=not configured(config).recover_infrastructure,
            env=passed(config.run_service.pass_env),
        ),
        config.start_timeout,
    )
    if connectors is not None:
        # Before the runtime, so that a run's first call finds its project's connector.
        await connectors.start()
    supervisor.on_stop("delete the orchestrator sandbox", lambda: delete_recorded(config, layout))
    await _agent(config, layout, supervisor, directory, upload)


async def replace(config: LauncherConfig, layout: Layout, supervisor: Supervisor) -> None:
    """Explicit runtime replacement preserves control/UI and never creates Resume intent;
    the connector sandboxes are left alone (CS-31)."""
    await supervisor.stop_part("agent-runtime")
    await delete_recorded(config, layout)
    await runtime_owner.wait_unoccupied(
        f"http://{configured(config).control_listen}/health", timeout=config.stop_timeout
    )
    directory, upload = prepare(config, layout)
    await _agent(config, layout, supervisor, directory, upload)


async def _agent(
    config: LauncherConfig, layout: Layout, supervisor: Supervisor, directory: Path, upload: Path
) -> None:
    runtime = configured(config)
    cli = mcp.OpenShell(config)
    # No provider, project label or binding (CS-8): the runtime makes no MCP request.
    owned = await runtime_owner.create_owned(
        _ownership(layout),
        cli,
        image=runtime.image,
        policy=directory / "policy.yaml",
        timeout=config.start_timeout,
    )
    await runtime_owner.install(
        cli,
        owned.name,
        (
            (layout.token("runtime-control"), "runtime.token"),
            (config.model.api_key_file, "model.key"),
            (upload / "runtime.json", "runtime.json"),
        ),
        private=("runtime.token", "model.key"),
    )
    await supervisor.start(
        Part(
            "agent-runtime",
            runtime_owner.exec_argv(cli.cli, owned.name, runtime.python),
            directory,
            ready_line="confined agent runtime ready",
            required=False,
            env=mcp.tooling(config),
        ),
        config.start_timeout,
    )
