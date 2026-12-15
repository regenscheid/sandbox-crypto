# SPDX-License-Identifier: MIT
"""The managed skill sources' fetches on a host (docs/specs/managed-connectors-and-skills.md,
MC-35, MC-36): while ``up`` runs, the launcher runs the harness's fetch owner after the
control store changes, with ``[skills] source_hosts`` and the pass's models; an idle
store starts no process."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from sandbox_science.launcher import fetches
from sandbox_science.launcher.config import load_config
from sandbox_science.launcher.state import Layout
from sandbox_science.launcher.supervise import Supervisor
from sandbox_science.testing import eventually

HARNESS = Path(sys.executable).parent / "sandbox-science-harness"
pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(not HARNESS.exists(), reason="needs the workspace's harness command"),
]


class Counting(Supervisor):
    """The supervisor, counting the commands it runs to their end."""

    ran: int = 0

    async def outcome(
        self, name: str, argv: list[str], cwd: Path, timeout: float,
        env: Mapping[str, str] | None = None,
    ) -> tuple[int, str]:  # fmt: skip
        self.ran += 1
        return await super().outcome(name, argv, cwd, timeout, env)


def _harness(*args: str) -> Any:
    done = subprocess.run([str(HARNESS), "managed", *args], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_the_owner_is_given_the_source_hosts_and_the_pass_models(make_config: Any) -> None:
    config = load_config(
        make_config(
            {
                "bin_dir": str(HARNESS.parent),
                "skills": {"source_hosts": ["github.com"], "metadata_model": "main"},
            }
        )
    )
    argv = fetches.owner_argv(config, Layout(config.state_dir))
    assert argv[1:3] == ["managed", "fetch-owner"]
    assert argv[argv.index("--source-host") + 1] == "github.com"
    assert argv[argv.index("--metadata-model") + 1] == "main"
    assert "--embedding-model" not in argv
    assert argv[argv.index("--api-key-file") + 1] == str(config.model.api_key_file)


async def test_the_owner_runs_after_the_store_changes_and_not_while_it_is_idle(
    make_config: Any, tmp_path: Path
) -> None:
    config = load_config(make_config({"bin_dir": str(HARNESS.parent)}))
    layout = Layout(config.state_dir)
    layout.make()
    state = ["--state-dir", str(layout.control)]
    _harness("source", "add", "local", "--git", str(tmp_path / "pack"), *state)
    _harness("fetch", "local", *state)
    supervisor = Counting(layout, asyncio.Event(), stop_timeout=5)
    keeping = asyncio.ensure_future(fetches.keep(config, layout, supervisor, poll=0.05))
    try:

        def waiting() -> bool:
            (fetch,) = _harness("fetches", *state)
            return fetch["state"] == "awaiting_source_host"

        await eventually(waiting, timeout=60, describe="the fetch to wait for its host")
        ran = supervisor.ran
        await asyncio.sleep(0.5)  # polls on an idle store
        assert supervisor.ran == ran
        _harness("source", "add", "other", "--git", str(tmp_path / "other"), *state)
        await eventually(lambda: supervisor.ran > ran, timeout=60, describe="another pass")
    finally:
        supervisor.stop_requested.set()
        await asyncio.wait_for(keeping, 30)
