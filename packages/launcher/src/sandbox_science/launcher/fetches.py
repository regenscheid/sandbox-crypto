# SPDX-License-Identifier: MIT
"""The managed skill sources' fetches on a host (docs/specs/managed-connectors-and-skills.md,
MC-35, MC-36): while ``up`` runs, at each poll after the control store changed, the
launcher runs ``sandbox-science-harness managed fetch-owner``, which makes the open fetches
of sources on the hosts ``[skills] source_hosts`` lists with the user's git, as ``up``
imports a pack (SK-28), and has those on other hosts wait (``awaiting_source_host``). With
``[skills] metadata_model`` or ``embedding_model``, it runs the import's pass of a source
that asks for it, through the gateway, given the key file's path. A store that has not
changed since the owner last ran has nothing new for it, so an idle deployment starts no
process.
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

from sandbox_science.contracts.clock import wait_or_sleep

from . import parts
from .config import LauncherConfig, LauncherError
from .state import Layout
from .supervise import StopRequested, Supervisor, passed

POLL: Final = 30.0
TIMEOUT: Final = 900.0
"""How long one pass of the fetch owner may take: a fetch's git, import and pass."""


def owner_argv(config: LauncherConfig, layout: Layout) -> list[str]:
    """``managed fetch-owner`` with the config's source hosts and the pass's models."""
    argv = [
        str(parts.commands(config) / parts.HARNESS), "managed", "fetch-owner",
        "--state-dir", str(layout.control),
    ]  # fmt: skip
    for host in config.skills.source_hosts:
        argv += ["--source-host", host]
    argv += ["--pass-budget", str(config.skills.pass_budget)]
    models = {
        "--metadata-model": config.skills.metadata_model,
        "--embedding-model": config.skills.embedding_model,
    }
    if any(model is not None for model in models.values()):
        argv += ["--model-url", config.model.url, "--api-key-file", str(config.model.api_key_file)]
        argv += [item for flag, model in models.items() if model for item in (flag, model)]
    return argv


async def keep(
    config: LauncherConfig, layout: Layout, supervisor: Supervisor, *, poll: float = POLL
) -> None:
    """Run the fetch owner at each poll after the control store changed, until ``up``
    stops; a pass that fails is said, and run again at the next poll."""
    seen: tuple[int, ...] | None = None
    env = {**passed(config.run_service.pass_env), **passed(config.skills.pass_env)}
    while not await wait_or_sleep(supervisor.clock, supervisor.stop_requested, poll):
        if (before := _stamp(layout.control)) == seen:
            continue
        try:
            status, text = await supervisor.outcome(
                "managed fetch-owner", owner_argv(config, layout), layout.control, TIMEOUT, env
            )
        except StopRequested:
            return
        except (OSError, LauncherError) as exc:
            status, text = 1, str(exc)
        # As the store was before the pass: a fetch asked during it is a change still to see.
        seen = before if status == 0 else None
        if status != 0:
            said = text.strip().splitlines()[-1:] or ["no output"]
            print(f"managed fetches: the fetch owner failed: {said[0]}", flush=True)


def _stamp(control: Path) -> tuple[int, ...]:
    """When the control store and its log last changed, as far as the files tell."""
    return tuple(
        path.stat().st_mtime_ns if path.exists() else 0
        for path in (control / "control.sqlite3", control / "control.sqlite3-wal")
    )
