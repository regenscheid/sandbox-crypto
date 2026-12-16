# SPDX-License-Identifier: MIT
"""The connector owner in this process (docs/specs/connector-sandboxes.md, CS-6, CS-10,
CS-28 to CS-31; fixtures F9 and F10), with the OpenShell CLI's stand-in
(fake_openshell.py), a worker that answers each project's fence inputs as the test says,
and the launcher's supervisor:

- any change of what a connector is made from, a policy or a classification revision or
  the pool ceiling, fences it first, its registration gone before anything that can fail;
  a revision that does not compile then gives its project no connector, its runs waiting
  as for one that is down, and one that leaves every server out has them told so; the old
  one goes after its drain, and the other project's is untouched;
- a fence read that fails changes nothing, a connector whose sandbox keeps failing is
  tried ten times at most, a new revision begins that bound anew, and the worker away
  spends none of it; a connector is attached again only while it is current;
- with the real connector process, run from the settings the owner installed, behind a
  fake proxy for each sandbox in front of the real policy middleware, over control's real
  hub: a run's call leaves its own project's connector sandbox and is decided and recorded
  as that project's, under its revision, with its own sandbox's placeholders alone; and a
  call made once the connector is fenced waits for its successor and goes out under the
  new revision.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import http.client
import itertools
import json
import subprocess
import sys
import time
import tomllib
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import pytest
import pytest_asyncio
import yaml
from aiohttp import web
from aiohttp.test_utils import TestServer
from pydantic import ValidationError

from sandbox_science.contracts.classifications import RuntimeClassifications
from sandbox_science.contracts.managed_connectors import ManagedConnectors
from sandbox_science.event_store import EventStore, StoreReader
from sandbox_science.launcher import connectors, managed_file, orchestrator, parts
from sandbox_science.launcher.config import LauncherConfig, LauncherError, load_config
from sandbox_science.launcher.infrastructure import RecoveryState
from sandbox_science.launcher.sandboxes import WorkerUnreachableError
from sandbox_science.launcher.state import Layout, ensure_token
from sandbox_science.launcher.supervise import Supervisor
from sandbox_science.orchestrator.confinement.connector_access import ConnectorAccess
from sandbox_science.orchestrator.confinement.connector_hub import ConnectorHub
from sandbox_science.orchestrator.confinement.listings import WorkerListings
from sandbox_science.orchestrator.confinement.wire import (
    ListingReportReply,
    ListingReportRequest,
    McpAnswer,
)
from sandbox_science.orchestrator.continuity.records import Ownership
from sandbox_science.orchestrator.managed import Server
from sandbox_science.orchestrator.managed.connectors import View
from sandbox_science.orchestrator.mcp_direct import HeldCall
from sandbox_science.policy import HardFloor, PoolCeiling
from sandbox_science.policy_middleware.cli import _read_records
from sandbox_science.policy_middleware.evaluator import HttpRequestFacts, PolicyMiddleware
from sandbox_science.policy_middleware.events import StoreSink
from sandbox_science.policy_middleware.mcp import ToolListings
from sandbox_science.policy_middleware.store import PolicyStore
from sandbox_science.testing import FakeClock, eventually

from .conftest import free_port
from .test_direct_mcp import DIRECT, LATTICE, READ_TOOL, SERVER, URL, direct_files

pytestmark = pytest.mark.slow

PROJECTS = ("crypto", "lattice")
REVISION = "a" * 40
"""The orchestrator image's revision, as the configuration names it."""
RUN = "20261128T120000000000Z-main"
OWN = "lattice-access"
"""A provider of the second project's own, which its policy binds for the server."""
CREDENTIAL = "CF-Access-Client-Id"
PLACEHOLDERS = {
    SERVER: {"CF_ACCESS_CLIENT_ID": "openshell:resolve:env:v1:CF_ACCESS_CLIENT_ID"},
    OWN: {"CF_ACCESS_CLIENT_ID": "openshell:resolve:env:v1:lattice-access:CF_ACCESS_CLIENT_ID"},
}
"""Each provider's placeholder: one string of its own, the same in every sandbox it is
attached to (CS-6). OpenShell's own format is not modelled."""
SECRETS = {SERVER: "test-secret-shared-client-id", OWN: "test-secret-lattice-client-id"}
"""What each provider's placeholder resolves to toward the endpoint bound to it."""
WITHHELD = frozenset({"authorization", "host", "content-length", "transfer-encoding", "connection"})
TOOLS = (READ_TOOL, "firecrawl-mcp_firecrawl_monitor_create", "portal_toggle_servers")


def digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def classification(tools: dict[str, str]) -> str:
    entries = "".join(
        f'  {name}:\n    class: {effect}\n    reason: "Reviewed."\n'
        for name, effect in tools.items()
    )
    return (
        "apiVersion: sandbox-science/v0alpha1\nkind: ToolClassification\n"
        f"server: {SERVER}\ntools:\n{entries}"
    )


def bound_to(provider: str) -> str:
    """The second project's policy: the first's server, its credential bound to
    ``provider``."""
    return f"""apiVersion: sandbox-science/v0alpha1
kind: ProjectPolicy
metadata: {{name: lattice}}
mcp:
  servers:
    {SERVER}:
      url: {URL}
      revision: "2025-11-25"
      auth:
        mode: headers
        headers:
          {CREDENTIAL}: "${{provider:{provider}.CF_ACCESS_CLIENT_ID}}"
      classification: {SERVER}
      tools:
        allow: [portal_list_servers]
        deny: ["portal_*"]
"""


@dataclass
class Worker:
    """The worker as the owner reads and binds through it: each project's policy revision
    and its servers' classification revisions in force, the owner's registrations and
    binds in order, and, with ``store``, each binding in the store the middleware reads."""

    policies: dict[str, bytes]
    store: PolicyStore | None = None
    classifications: dict[str, dict[str, str]] = field(default_factory=dict[str, dict[str, str]])
    events: list[tuple[str, str, str]] = field(default_factory=list[tuple[str, str, str]])
    unbound: list[str] = field(default_factory=list[str])

    async def read(self, project: str, servers: Sequence[str]) -> RuntimeClassifications:
        found = self.classifications.get(project, {})
        return RuntimeClassifications.model_validate(
            {
                "project_id": project,
                "servers": [
                    {"server": server}
                    | (
                        {
                            "revision": hashlib.sha256(found[server].encode()).hexdigest(),
                            "classification": found[server],
                        }
                        if server in found
                        else {}
                    )
                    for server in servers
                ],
                "policy": {
                    "revision": digest(self.policies[project]),
                    "policy": self.policies[project].decode(),
                },
            }
        )

    async def bind_runtime(self, project: str, sandbox_id: str) -> str:
        raise AssertionError("the owner binds connectors only")

    async def bind_connector(self, project: str, sandbox_id: str, policy: str) -> str:
        if policy != digest(self.policies[project]):
            raise LauncherError("the worker refused POST /v1/runtime-sandboxes: conflict")
        if self.store is not None:
            self.store.bind(sandbox_id, policy, project=project)
        self.events.append(("bind", project, policy))
        return policy

    async def unbind_runtime(self, sandbox_id: str) -> bool:
        self.unbound.append(sandbox_id)
        if self.store is not None:
            self.store.unbind(sandbox_id)
        return True


def managed_of(config: LauncherConfig) -> ManagedConnectors:
    """The managed connectors the file ``launcher`` makes of ``config``'s ``[mcp_direct]``
    (MC-50), as control answers them (MC-25)."""
    found = tomllib.loads(managed_file.host_document(config))
    return ManagedConnectors.model_validate(
        {
            "revision": 1,
            "servers": {
                name: {
                    "url": server.get("url"),
                    "headers": server.get("headers") or {},
                    "provider": server.get("provider"),
                }
                for name, server in found["servers"].items()
            },
            "projects": {project: entry["servers"] for project, entry in found["projects"].items()},
        }
    )


def view_of(managed: ManagedConnectors) -> View:
    """Control's view of records that give the owners ``managed``."""
    servers = {name: Server(url=found.url) for name, found in managed.servers.items()}
    return View(managed, assigned=dict(managed.projects), servers=servers)


@dataclass
class Site:
    config: LauncherConfig
    layout: Layout
    worker: Worker
    supervisor: Supervisor
    stop: asyncio.Event
    state: Path
    journal: Path
    cli: Path
    managed: ManagedConnectors
    """The managed connectors control answers (``GET /managed/connectors``), which a test
    changes as an admin's change of the records."""
    said: list[str] = field(default_factory=list[str])
    fenced: list[tuple[str, dict[str, Any]]] = field(
        default_factory=list[tuple[str, dict[str, Any]]]
    )
    """Each fence the owner told control of, with the project's registration as control
    then read it."""

    def sandboxes(self) -> dict[str, dict[str, Any]]:
        return json.loads(self.state.read_text())["sandboxes"]

    async def fence(self, project: str) -> None:
        """Control's fence route, as the owner tells it (``fence_control``)."""
        self.fenced.append((project, self.registered(project)))

    def change(self, **values: Any) -> None:
        """Change the OpenShell stand-in's state (its ``behaviour``, its ``connector``)."""
        found = json.loads(self.state.read_text())
        temporary = self.state.with_name(".openshell.json.test")
        temporary.write_text(json.dumps(found | values))
        temporary.replace(self.state)

    async def records(self) -> ManagedConnectors:
        """Control's managed connectors, as the owner reads them (``read_managed``)."""
        return self.managed

    def owner(self, **options: Any) -> connectors.ConnectorOwner:
        return connectors.ConnectorOwner(
            self.config,
            self.layout,
            self.supervisor,
            read=self.worker.read,
            api=self.worker,
            say=self.said.append,
            **{"fence": self.fence, "records": self.records, **options},
        )

    def registered(self, project: str) -> dict[str, Any]:
        """The project's registration, as control reads it; empty while it has none."""
        path = self.layout.root / "connectors" / project / "registration.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def told(self, project: str) -> dict[str, object] | None:
        """What control's connector access tells a run of ``project`` that starts now, from
        its registration: None for one offered its servers, which waits for its connector
        while it is down (CS-34); ``{"offered": False, "reason": "policy"}`` for one its
        policy leaves every server out."""
        path = self.layout.root / "connectors" / project / "registration.json"
        hub = ConnectorHub({project: path}, image_revision=REVISION)
        found = view_of(self.managed)
        access = ConnectorAccess(cast(Any, None), hub, lambda: found)
        return access.withheld(project)


Sites = Callable[..., Site]


@pytest_asyncio.fixture
async def sites(
    make_config: Any, fake_openshell: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Sites]:
    """A deployment of two projects, each with a connector, as the options say: the second
    project's policy, the providers, the servers and control's connector listener."""
    made: list[Site] = []

    def build(
        *,
        lattice: str = LATTICE,
        providers: Sequence[str] = (SERVER,),
        servers: dict[str, Any] | None = None,
        listen: int | None = None,
        store: PolicyStore | None = None,
        control: int | None = None,
    ) -> Site:
        files = direct_files(tmp_path)
        state = tmp_path / "openshell.json"
        state.write_text(json.dumps({"providers": list(providers), "sandboxes": {}}))
        (tmp_path / "journal").touch()
        listener = {"connector_listen": f"127.0.0.1:{listen}"} if listen is not None else {}
        if control is not None:
            listener["control_listen"] = f"127.0.0.1:{control}"
        config = load_config(
            make_config(
                {
                    "openshell": {"cli": str(fake_openshell)},
                    "start_timeout": 60,
                    "stop_timeout": 5,
                    "orchestrator": listener,
                    "projects": [
                        {"id": project, "profile": "minimal", "sessions": ["main"]}
                        for project in PROJECTS
                    ],
                    "mcp_direct": {
                        **DIRECT,
                        "projects": list(PROJECTS),
                        "servers": servers or {**DIRECT["servers"], "papers": {}},
                        "providers": list(providers),
                    },
                }
            )
        )
        layout = parts.prepare(config)
        policies = {"crypto": (files / "policy.yaml").read_bytes(), "lattice": lattice.encode()}
        worker = Worker(policies, store)
        real = connectors.register
        real_unregister = connectors.unregister

        def register(
            path: Path,
            token: str | None,
            servers: Sequence[str] = (),
            left_out: Any = None,
            policy: str | None = None,
        ) -> None:
            worker.events.append(("register", path.parent.name, token or ""))
            real(path, token, servers, left_out, policy)

        def unregister(path: Path) -> None:
            worker.events.append(("unregister", path.parent.name, ""))
            real_unregister(path)

        monkeypatch.setattr(connectors, "register", register)
        monkeypatch.setattr(connectors, "unregister", unregister)
        stop = asyncio.Event()
        supervisor = Supervisor(layout, stop, stop_timeout=5)
        site = Site(config, layout, worker, supervisor, stop, state, tmp_path / "journal",
                    fake_openshell, managed_of(config))  # fmt: skip
        made.append(site)
        return site

    try:
        yield build
    finally:
        for site in made:
            site.stop.set()
            await site.supervisor.stop()


@asynccontextmanager
async def keeping(site: Site, owner: connectors.ConnectorOwner) -> AsyncIterator[None]:
    """The owner's poll and recovery while the block runs."""
    task = asyncio.ensure_future(owner.keep(site.stop))
    try:
        yield
    finally:
        site.stop.set()
        await asyncio.wait_for(task, 30)


async def test_every_change_of_a_connectors_fence_inputs_fences_first(
    sites: Sites,
) -> None:
    """F10, and the re-check of C4's general rule: within the poll of a new policy
    revision of crypto, and of a new classification revision, crypto's next token is
    registered before its successor is bound, since either may narrow what the connector
    may do. Each old one goes after its drain; lattice's connector is untouched."""
    site = sites()
    owner = site.owner(poll=0.05, drain=0.3)
    await owner.start()
    first = owner.held["crypto"].owned.name
    lattice = owner.held["lattice"].owned
    token = site.registered("lattice").get("token_sha256")
    site.worker.events.clear()
    async with keeping(site, owner):

        def replaced(name: str) -> bool:
            held = owner.held.get("crypto")
            return held is not None and held.owned.name != name and name not in site.sandboxes()

        site.worker.policies["crypto"] += b"# a revision granted later\n"
        await eventually(lambda: replaced(first), timeout=60)
        crypto = [kind for kind, project, _ in site.worker.events if project == "crypto"]
        assert crypto == ["unregister", "register", "bind"]  # fenced first
        assert site.worker.events[-1][2] == digest(site.worker.policies["crypto"])
        second = owner.held["crypto"].owned.name
        site.worker.events.clear()
        site.worker.classifications["crypto"] = {SERVER: classification({READ_TOOL: "read"})}
        await eventually(lambda: replaced(second), timeout=60)
        crypto = [kind for kind, project, _ in site.worker.events if project == "crypto"]
        assert crypto == ["unregister", "register", "bind"]  # fenced first too
        assert any("classification revision" in line for line in site.said)
        # The other project's connector: the same sandbox and token, never bound again.
        assert owner.held["lattice"].owned == lattice
        assert not any(project == "lattice" for _, project, _ in site.worker.events)
        assert lattice.name in site.sandboxes()
        assert site.registered("lattice").get("token_sha256") == token


@pytest.mark.parametrize(
    "error",
    [
        LauncherError("the worker did not answer GET /v1/runtime-classifications"),
        OSError("connection reset by peer"),
    ],
    ids=["refused", "os-error"],
)
async def test_a_read_that_fails_changes_nothing(sites: Sites, error: Exception) -> None:
    """CS-28: a fence read the worker does not answer leaves each connector as it is, and
    each project's poll goes on."""
    site = sites()
    owner = site.owner(poll=0.05)
    await owner.start()
    held = {project: owner.held[project].owned for project in PROJECTS}
    calls: dict[str, int] = dict.fromkeys(PROJECTS, 0)

    async def failing(project: str, servers: Sequence[str]) -> RuntimeClassifications:
        calls[project] += 1
        raise error

    owner.read = failing
    async with keeping(site, owner):
        await eventually(lambda: min(calls.values()) >= 3, timeout=30)
        assert {project: owner.held[project].owned for project in PROJECTS} == held
    assert any("fence inputs were not read" in line for line in site.said)


async def test_a_connector_being_replaced_or_given_none_is_not_the_recoverys(
    sites: Sites,
) -> None:
    """Its recovery acts on a connector that should run and does not, and on nothing else:
    one the owner is replacing, or a project whose policy gives it none, counts as running,
    so that no attempt of the bound is spent on it."""
    owner = sites().owner()
    owner.wanted.update(PROJECTS)  # the records' connector projects, as its start reads them
    assert owner._alive("crypto") is False  # wanted, and never started
    owner.busy.add("crypto")
    assert owner._alive("crypto") is True
    owner.wanted.discard("lattice")
    assert owner._alive("lattice") is True


async def test_a_connector_that_never_started_is_made_again_within_the_bound(
    sites: Sites,
) -> None:
    """CS-31 and CS-28: each connector's process fails at its start. Its recovery makes it
    again ten times at most; the poll, which reads the same inputs, adds no attempt, and
    tries a new revision once, which may mend it, and which begins the recovery's bound
    anew, as new inputs do."""
    site = sites()
    site.change(behaviour="exec-fails")
    clock = FakeClock()
    owner = site.owner(clock=clock)
    await owner.start()
    assert owner.held == {}

    def made() -> int:
        return site.journal.read_text().count("openshell sandbox create ss-conn-")

    def blocked(project: str) -> bool:
        journal = site.layout.root / "connectors" / project / "infrastructure-recovery.json"
        try:
            found = RecoveryState.model_validate_json(journal.read_bytes())
        except (OSError, ValidationError):
            return False
        return found.blocked and not found.pending

    async def advance(until: Callable[[], bool]) -> None:
        deadline = time.monotonic() + 120
        while not until():
            assert time.monotonic() < deadline, f"{made()} made; {site.said[-3:]}"
            clock.advance(61)
            await asyncio.sleep(0.1)

    async with keeping(site, owner):
        await advance(lambda: all(blocked(project) for project in PROJECTS))
        assert made() == 2 + 2 * 10  # each project's start, then ten attempts each
        for _ in range(5):  # polls of the same inputs
            clock.advance(61)
            await asyncio.sleep(0.1)
        assert made() == 22
        site.worker.policies["crypto"] += b"# a revision granted later\n"
        await advance(lambda: made() == 23)
        await advance(lambda: blocked("crypto") and made() == 23 + 10)
        for _ in range(5):
            clock.advance(61)
            await asyncio.sleep(0.1)
        assert made() == 33
        assert blocked("lattice")  # lattice's bound is its own
    made_again = [line for line in site.said if "made from its new inputs" in line]
    assert made_again == ["project crypto's connector is made from its new inputs"]


async def test_a_connector_attached_again_is_said_to_run_at_once(sites: Sites) -> None:
    """Re-check of C4, item 4: crypto's connector process ends, and its recovery attaches it
    again to its sandbox; status says it runs from then on, not "recovering" for the minute
    the recovery's bound keeps the attempt, while that bound still counts it."""
    site = sites()
    clock = FakeClock()
    owner = site.owner(clock=clock)
    await owner.start()
    held = owner.held["crypto"]
    first = held.running
    assert first is not None
    journal = site.layout.root / "connectors" / "crypto" / "infrastructure-recovery.json"

    def attached() -> RecoveryState | None:
        running = owner.held["crypto"].running
        if running is None or running is first or running.process.returncode is not None:
            return None
        try:
            found = RecoveryState.model_validate_json(journal.read_bytes())
        except (OSError, ValidationError):
            return None
        return None if found.pending else found

    async with keeping(site, owner):
        first.process.terminate()
        deadline = time.monotonic() + 60
        while (found := attached()) is None:
            assert time.monotonic() < deadline, site.said[-3:]
            clock.advance(31)
            await asyncio.sleep(0.1)
        assert (found.attempts, found.error) == (1, None)  # the bound still counts it
        shown = connectors.states(site.config, site.layout)
        assert shown["crypto"] == f"running in {held.owned.name}"


async def test_a_connector_whose_sandbox_keeps_failing_is_tried_ten_times_at_most(
    sites: Sites,
) -> None:
    """CS-31: crypto's sandbox goes, and each new one's process fails: ten attempts,
    whatever ``recover_infrastructure`` says, each one's sandbox deleted as it fails, and
    then none; lattice's connector runs throughout."""
    site = sites()
    clock = FakeClock()
    owner = site.owner(clock=clock)
    await owner.start()
    lattice = owner.held["lattice"]
    gone = owner.held["crypto"].owned.name
    site.change(behaviour="exec-fails")
    await asyncio.to_thread(subprocess.run, [str(site.cli), "sandbox", "delete", gone], check=True)
    journal = site.layout.root / "connectors" / "crypto" / "infrastructure-recovery.json"

    def state() -> RecoveryState | None:
        try:
            found = RecoveryState.model_validate_json(journal.read_bytes())
        except (OSError, ValidationError):
            return None
        return None if found.pending else found

    meanwhile: set[str] = set()
    async with keeping(site, owner):
        deadline = time.monotonic() + 120
        while (found := state()) is None or not found.blocked:
            assert time.monotonic() < deadline, f"recovery did not stop: {found}"
            if found is not None and found.attempts:
                said = connectors.states(site.config, site.layout)["crypto"]
                meanwhile.add(said.split(",")[0])
            clock.advance(61)
            await asyncio.sleep(0.1)
        assert (found.attempts, found.blocked) == (10, True)
        assert meanwhile, "status was never read during the recovery"
        assert all(said.startswith("recovering") for said in meanwhile), meanwhile
        made = site.journal.read_text().count("openshell sandbox create ss-conn-")
        assert made == 2 + 10  # each project's first, then crypto's ten attempts
        alive = [name for name in site.sandboxes() if name.startswith("ss-conn-")]
        assert alive == [lattice.owned.name]
        assert lattice.running is not None
        assert lattice.running.process.returncode is None
        attempts = [line for line in site.said if "connector replacement attempt" in line]
        assert len(attempts) == 10
        # Its recovery says it stopped, and why, and status shows it (review of C4, 6).
        (closing,) = [line for line in site.said if "replacement stopped" in line]
        assert "project crypto's connector" in closing
        assert "after 10 attempts" in closing
        shown = connectors.states(site.config, site.layout)
        assert shown["crypto"].startswith("blocked after 10 attempts")
        assert shown["lattice"] == f"running in {lattice.owned.name}"


async def test_one_projects_unexpected_error_leaves_every_project_watched(sites: Sites) -> None:
    """Review of C4, must-fix 1: crypto's fence read fails with what no handler names (an
    HTTP body cut short). It is said, and both projects' polls go on."""
    site = sites()
    owner = site.owner(poll=0.05)
    await owner.start()
    calls: dict[str, int] = dict.fromkeys(PROJECTS, 0)
    read = owner.read

    async def cut_short(project: str, servers: Sequence[str]) -> RuntimeClassifications:
        calls[project] += 1
        if project == "crypto":
            raise http.client.IncompleteRead(b"")
        return await read(project, servers)

    owner.read = cut_short
    async with keeping(site, owner):
        await eventually(lambda: calls["lattice"] >= 5, timeout=30)
        await eventually(lambda: calls["crypto"] >= 3, timeout=30)
    assert any("crypto" in line and "IncompleteRead" in line for line in site.said)


async def test_one_projects_unexpected_recovery_error_leaves_every_project_watched(
    sites: Sites,
) -> None:
    """Review of C4, must-fix 1, for the recovery: crypto's read before its replacement
    fails with what no handler names; it is said, it spends no attempt, and lattice's poll
    goes on."""
    site = sites()
    clock = FakeClock()
    owner = site.owner(clock=clock, poll=1)
    await owner.start()
    calls: dict[str, int] = dict.fromkeys(PROJECTS, 0)
    read = owner.read

    async def cut_short(project: str, servers: Sequence[str]) -> RuntimeClassifications:
        calls[project] += 1
        if project == "crypto":
            raise http.client.IncompleteRead(b"")
        return await read(project, servers)

    owner.read = cut_short
    del owner.held["crypto"]  # as if its sandbox were gone: its recovery replaces it
    async with keeping(site, owner):
        deadline = time.monotonic() + 60
        while calls["lattice"] < 5 or calls["crypto"] < 3:
            assert time.monotonic() < deadline, f"lattice's poll stopped at {calls}"
            clock.advance(61)
            await asyncio.sleep(0.05)
    # A read that does not answer is no attempt of crypto's: said, and looked at again.
    assert any("recovered once" in line and "IncompleteRead" in line for line in site.said)


def test_a_worker_answer_cut_short_is_a_launcher_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review of C4, must-fix 1: an HTTP body cut short (``http.client.HTTPException``) is
    the worker not answering, as a refused connection is."""
    from sandbox_science.launcher.sandboxes import WorkerApi

    token = tmp_path / "launcher-worker.token"
    token.write_text("test-secret-launcher-worker-" + "0" * 16)
    api = WorkerApi("http://127.0.0.1:1", token)

    def cut_short(request: object, timeout: float) -> object:
        raise http.client.IncompleteRead(b"")

    monkeypatch.setattr(api._opener, "open", cut_short)
    with pytest.raises(LauncherError, match="did not answer"):
        api._call("GET", "/v1/runtime-classifications", 1)


async def test_an_early_end_of_the_connectors_watch_is_said_at_once() -> None:
    """Review of C4, must-fix 1: should the connectors' watch end while ``up`` runs, ``up``
    says so at once, not only at its stop."""
    from sandbox_science.launcher.cli import _kept

    said: list[str] = []

    class Failing:
        async def keep(self, stopping: asyncio.Event) -> None:
            raise RuntimeError("synthetic")

    stopping = asyncio.Event()
    with pytest.raises(RuntimeError):
        await _kept(cast(connectors.ConnectorOwner, Failing()), stopping, said.append)
    assert said == ["error: the connector sandboxes are watched no more: RuntimeError: synthetic"]


async def test_a_policy_revision_fences_its_connector_even_when_no_successor_can_be_made(
    sites: Sites,
) -> None:
    """Review of C4, must-fix 2 (CS-29): while the gateway refuses creates, a new policy
    revision still fences crypto's connector, so nothing goes out under the superseded
    revision, and the old one goes."""
    site = sites()
    owner = site.owner(poll=0.05, drain=0.3)
    await owner.start()
    first = owner.held["crypto"].owned
    token = site.registered("crypto").get("token_sha256")
    site.change(behaviour="create-fails")
    async with keeping(site, owner):
        site.worker.policies["crypto"] += b"# a revision granted later\n"
        await eventually(
            lambda: any("crypto's connector was not replaced" in line for line in site.said),
            timeout=30,
        )
        assert site.registered("crypto").get("token_sha256") != token
        await eventually(lambda: first.name not in site.sandboxes(), timeout=30)


async def test_a_replacement_that_keeps_failing_is_the_polls_once_then_the_recoverys(
    sites: Sites,
) -> None:
    """Re-check of C4, item 2: crypto's connector runs, a new policy revision is granted,
    and no successor can be made. The poll tries once for that set of revisions, the old
    connector stays fenced and goes, and every further try is the recovery's, within its
    bound: not one every poll for ever, each leaving an ownership record (and each, by
    keeping the project busy, starting the recovery's bound anew)."""
    site = sites()
    clock = FakeClock()
    owner = site.owner(clock=clock)
    await owner.start()
    first = owner.held["crypto"].owned
    token = site.registered("crypto").get("token_sha256")
    records = site.layout.root / "connectors" / "crypto" / "records"
    journal = site.layout.root / "connectors" / "crypto" / "infrastructure-recovery.json"
    site.change(behaviour="create-fails")

    def blocked() -> bool:
        try:
            found = RecoveryState.model_validate_json(journal.read_bytes())
        except (OSError, ValidationError):
            return False
        return found.blocked and not found.pending

    def said(text: str) -> list[str]:
        return [line for line in site.said if "crypto" in line and text in line]

    async with keeping(site, owner):
        site.worker.policies["crypto"] += b"# a revision granted later\n"
        deadline = time.monotonic() + 120
        while not blocked():
            assert time.monotonic() < deadline, "\n".join(site.said[-12:])
            clock.advance(61)
            await asyncio.sleep(0.1)
        for _ in range(5):  # polls of the same revisions
            clock.advance(61)
            await asyncio.sleep(0.1)
        assert len(said("its connector is replaced")) == 1  # the poll's one try
        assert len(said("connector replacement attempt")) == 10  # then the recovery's
        assert len(said("replacement stopped after 10 attempts")) == 1
        assert len(list(records.glob("*.json"))) <= 1 + 10
        assert site.registered("crypto").get("token_sha256") != token  # fenced all along
        assert first.name not in site.sandboxes()
        lattice = owner.held["lattice"].running
        assert lattice is not None
        assert lattice.process.returncode is None
    (tried,) = said("connector was not replaced")
    assert "its recovery makes it again" in tried


async def test_an_uncertain_record_blocks_its_own_project_alone(sites: Sites) -> None:
    """Review of C4, should-fix 5 (CS-25): a record of crypto's whose sandbox cannot be
    confirmed gone blocks crypto's connector, which ``up`` reports, and lattice's starts."""
    site = sites()
    records = site.layout.root / "connectors" / "crypto" / "records"
    for directory in (records.parent.parent, records.parent, records):
        directory.mkdir(mode=0o700, exist_ok=True)
        directory.chmod(0o700)
    record = records / "earlier.json"
    record.write_text(json.dumps({"name": "ss-conn-0000000000", "id": "a" * 32}) + "\n")
    record.chmod(0o600)
    # The gateway shows a sandbox of that name with another identity.
    site.change(sandboxes={"ss-conn-0000000000": {"id": "b" * 32, "phase": "Ready"}})
    owner = site.owner()
    await owner.start()
    assert set(owner.held) == {"lattice"}
    assert any("project crypto's connector is blocked" in line for line in site.said)
    assert record.exists()  # the uncertain record is kept
    shown = connectors.states(site.config, site.layout)
    assert shown["crypto"].startswith("blocked")
    assert "identity changed" in shown["crypto"]
    await owner.stop()  # the stop reports it again, and stops lattice's
    assert set(site.sandboxes()) == {"ss-conn-0000000000"}


async def test_the_stop_leaves_no_connector_token(sites: Sites) -> None:
    """Review of C4, a nit: the raw token goes with the connector."""
    site = sites()
    owner = site.owner()
    await owner.start()
    tokens = [site.layout.root / "connectors" / project / "connector.token" for project in PROJECTS]
    assert all(path.exists() for path in tokens)
    await owner.stop()
    assert not any(path.exists() for path in tokens)


NO_COMPILE = b"not: [a policy"
"""A revision of crypto's policy that does not compile into a fence."""
NO_SERVERS = (
    b"apiVersion: sandbox-science/v0alpha1\nkind: ProjectPolicy\nmetadata: {name: crypto}\n"
)
"""A revision of crypto's policy that declares no MCP server."""


async def test_a_revision_that_does_not_compile_fences_and_retires_its_connector(
    sites: Sites,
) -> None:
    """CS-29: crypto's new revision does not compile into a fence. Its connector is fenced
    first, its registration gone, so that nothing goes out under the superseded revision
    and its runs wait for a connector, ``connector_unavailable`` meanwhile, never told its
    policy leaves every server out; the old one is retired, status says why, and the next
    revision that compiles has it made again. Lattice's runs throughout."""
    site = sites()
    owner = site.owner(poll=0.05, drain=0.3)
    await owner.start()
    first = owner.held["crypto"].owned
    lattice = owner.held["lattice"].owned
    policy = site.worker.policies["crypto"]
    async with keeping(site, owner):
        site.worker.policies["crypto"] = NO_COMPILE
        refused = "project crypto gets no connector: its policy revision does not compile"
        await eventually(lambda: any(line.startswith(refused) for line in site.said), timeout=30)
        assert site.registered("crypto") == {}  # fenced: control has no registration of it
        assert site.told("crypto") is None  # offered its servers, which wait: down
        await eventually(lambda: first.name not in site.sandboxes(), timeout=30)
        assert "crypto" not in owner.held
        shown = connectors.states(site.config, site.layout)
        assert shown["crypto"].startswith("no connector: its policy revision does not compile")
        site.worker.policies["crypto"] = policy + b"# a revision that compiles\n"
        await eventually(lambda: "crypto" in owner.held, timeout=30)
        made = owner.held["crypto"].owned
        assert made.name != first.name
        assert site.registered("crypto").get("servers") == [SERVER]
        assert connectors.states(site.config, site.layout)["crypto"] == f"running in {made.name}"
        assert owner.held["lattice"].owned == lattice
        assert site.told("lattice") is None


async def test_a_revision_that_leaves_every_server_out_retires_its_connector_saying_so(
    sites: Sites,
) -> None:
    """CS-22 and CS-29: fenced first, then registered with no server, so that crypto's
    runs are told its policy leaves every server out; the old connector is retired."""
    site = sites()
    owner = site.owner(poll=0.05, drain=0.3)
    await owner.start()
    first = owner.held["crypto"].owned
    site.worker.events.clear()
    async with keeping(site, owner):
        site.worker.policies["crypto"] = NO_SERVERS
        await eventually(
            lambda: site.told("crypto") == {"offered": False, "reason": "policy"}, timeout=30
        )
        await eventually(lambda: first.name not in site.sandboxes(), timeout=30)
    crypto = [kind for kind, project, _ in site.worker.events if project == "crypto"]
    assert crypto[:2] == ["unregister", "register"]  # fenced first
    shown = connectors.states(site.config, site.layout)
    assert shown["crypto"] == "no connector: its policy leaves every server out"


async def test_a_pool_ceiling_change_reaches_the_connectors(sites: Sites) -> None:
    """What a connector's fence applies is part of what it is made from: a pool ceiling that
    now rules crypto's server out fences crypto's connector, and the new compile gives it
    none, its runs told so; lattice's, whose server the ceiling keeps, is made anew under
    it."""
    site = sites()
    owner = site.owner(poll=0.05, drain=0.3)
    await owner.start()
    first = owner.held["crypto"].owned
    lattice = owner.held["lattice"].owned
    ceiling = Path(site.config.openshell.environments.ceiling)
    async with keeping(site, owner):
        ceiling.write_text(
            "apiVersion: sandbox-science/v0alpha1\nkind: PoolCeiling\nmcp_servers: [papers]\n"
        )
        await eventually(
            lambda: site.told("crypto") == {"offered": False, "reason": "policy"}, timeout=30
        )
        await eventually(lambda: first.name not in site.sandboxes(), timeout=30)
        await eventually(
            lambda: (
                (held := owner.held.get("lattice")) is not None and held.owned.name != lattice.name
            ),
            timeout=30,
        )
    assert any("project crypto's pool ceiling changed" in line for line in site.said)


def unanswered(owner: connectors.ConnectorOwner, project: str, away: list[bool]) -> None:
    """The worker does not answer ``project``'s reads while ``away`` holds True."""
    read = owner.read

    async def reading(asked: str, servers: Sequence[str]) -> RuntimeClassifications:
        if away[0] and asked == project:
            raise WorkerUnreachableError(
                "the worker did not answer GET /v1/runtime-classifications: refused"
            )
        return await read(asked, servers)

    owner.read = reading


async def test_the_worker_away_uses_no_attempt_of_a_connectors_recovery(sites: Sites) -> None:
    """CS-31: crypto's connector process ends while the worker does not answer. Nothing
    confirms what it should be made from, so it is not attached again, and its recovery
    waits, saying so, and spends none of its ten attempts; once the worker answers it is
    attached again in its sandbox."""
    site = sites()
    clock = FakeClock()
    owner = site.owner(clock=clock, poll=10**6)
    await owner.start()
    held = owner.held["crypto"]
    first = held.running
    assert first is not None
    journal = site.layout.root / "connectors" / "crypto" / "infrastructure-recovery.json"
    away = [True]
    unanswered(owner, "crypto", away)

    def attempts() -> int:
        try:
            return RecoveryState.model_validate_json(journal.read_bytes()).attempts
        except (OSError, ValidationError):
            return 0

    async def advance(until: Callable[[], bool]) -> None:
        deadline = time.monotonic() + 60
        while not until():
            assert time.monotonic() < deadline, site.said[-3:]
            clock.advance(31)
            await asyncio.sleep(0.05)

    async with keeping(site, owner):
        first.process.terminate()
        await advance(lambda: any("recovered once the worker" in line for line in site.said))
        for _ in range(10):
            clock.advance(61)
            await asyncio.sleep(0.05)
        assert attempts() == 0
        assert owner.held["crypto"].running is first  # not attached under unconfirmed inputs
        away[0] = False

        def attached() -> bool:
            running = owner.held["crypto"].running
            return (
                running is not first and running is not None and running.process.returncode is None
            )

        await advance(attached)
        assert owner.held["crypto"].owned == held.owned  # its sandbox, attached again
        assert attempts() == 1


async def test_status_says_a_connector_waiting_for_the_worker_waits_and_never_that_it_runs(
    sites: Sites,
) -> None:
    """CS-31: crypto's connector process ends while the worker does not answer, and its
    recovery waits, spending no attempt. ``status``, which reads the state directory from
    another process, says what it waits for, as the Kubernetes manager's status does, not
    that it runs; once the worker answers and it is attached again, it runs."""
    site = sites()
    clock = FakeClock()
    owner = site.owner(clock=clock, poll=10**6)
    await owner.start()
    first = owner.held["crypto"].running
    assert first is not None
    away = [True]
    unanswered(owner, "crypto", away)

    async def advance(until: Callable[[], bool]) -> None:
        deadline = time.monotonic() + 60
        while not until():
            assert time.monotonic() < deadline, site.said[-3:]
            clock.advance(31)
            await asyncio.sleep(0.05)

    async with keeping(site, owner):
        first.process.terminate()
        await advance(lambda: any("recovered once the worker" in line for line in site.said))
        shown = connectors.states(site.config, site.layout)["crypto"]
        assert shown.startswith("waiting: the worker or the gateway does not answer"), shown
        assert "GET /v1/runtime-classifications" in shown
        away[0] = False
        name = owner.held["crypto"].owned.name
        await advance(
            lambda: connectors.states(site.config, site.layout)["crypto"] == f"running in {name}"
        )


async def test_a_project_with_no_revision_yet_waits_and_never_reads_as_not_compiling(
    sites: Sites,
) -> None:
    """CS-27: lattice is named before its policy has a revision in force. At ``up`` it
    gets no connector yet, and ``status`` says it waits for a revision, never that its
    revision does not compile; once the worker names one, the poll makes it."""
    site = sites()
    owner = site.owner(poll=0.05)
    read = owner.read
    granted = [False]

    async def reading(project: str, servers: Sequence[str]) -> RuntimeClassifications:
        if project == "lattice" and not granted[0]:
            return RuntimeClassifications.model_validate(
                {
                    "project_id": project,
                    "servers": [{"server": server} for server in servers],
                    "policy": {},
                }
            )
        return await read(project, servers)

    owner.read = reading
    await owner.start()
    assert "lattice" not in owner.held
    shown = connectors.states(site.config, site.layout)["lattice"]
    assert shown == f"waiting: {connectors.NO_REVISION}", shown
    waits = [line for line in site.said if line.startswith("project lattice's connector waits")]
    assert len(waits) == 1, site.said
    assert not any("does not compile" in line for line in site.said)
    async with keeping(site, owner):
        granted[0] = True
        await eventually(lambda: "lattice" in owner.held, timeout=30)
        name = owner.held["lattice"].owned.name
        await eventually(
            lambda: connectors.states(site.config, site.layout)["lattice"] == f"running in {name}",
            timeout=10,
        )


@pytest.mark.parametrize("error", [WorkerUnreachableError("refused"), LauncherError("refused")])
async def test_the_poll_says_once_that_it_cannot_read_a_projects_fence_inputs(
    sites: Sites, error: Exception
) -> None:
    """A read that fails changes nothing (CS-28), and is said once while it lasts, not at
    every poll, and once more when the inputs are read again."""
    site = sites()
    owner = site.owner(poll=0.05)
    await owner.start()
    read = owner.read
    failing = [True]

    async def reading(project: str, servers: Sequence[str]) -> RuntimeClassifications:
        if project == "crypto" and failing[0]:
            raise error
        return await read(project, servers)

    owner.read = reading
    async with keeping(site, owner):
        polls = len([line for line in site.said if "fence inputs" in line])
        await asyncio.sleep(1.0)  # some twenty polls
        failing[0] = False
        await eventually(
            lambda: any("crypto's fence inputs are read again" in line for line in site.said),
            timeout=10,
        )
    said = [line for line in site.said if "crypto's fence inputs" in line]
    assert polls == 0
    assert len(said) == 2, said  # not read, once; then read again
    assert said[0].startswith("project crypto's fence inputs were not read: ")


async def test_a_fence_reaches_control_at_once_once_the_registration_is_gone(
    sites: Sites,
) -> None:
    """CS-10, CS-29: a fence of crypto's connector tells control at once, so that control
    closes the old connection as soon as its relays end rather than when something next
    asks for crypto's connection; control is told once the registration is gone, before
    the next is written, and only of a project that had a connector. A fence control does
    not take is said, and the replacement goes on."""
    site = sites()
    owner = site.owner(poll=0.05, drain=0.3)
    await owner.start()
    assert site.fenced == []  # nothing to fence at the start
    first = owner.held["crypto"].owned
    refused: list[str] = []

    async def not_taken(project: str) -> None:
        refused.append(project)
        raise LauncherError("control did not take the fence: refused")

    async with keeping(site, owner):
        site.worker.policies["crypto"] += b"# a revision granted later\n"
        await eventually(
            lambda: (held := owner.held.get("crypto")) is not None and held.owned != first,
            timeout=30,
        )
        assert site.fenced == [("crypto", {})]  # told with the registration gone
        assert site.registered("crypto").get("servers") == [SERVER]  # the next, after
        second = owner.held["crypto"].owned
        owner.fence = not_taken
        site.worker.policies["crypto"] += b"# and another\n"
        await eventually(
            lambda: (held := owner.held.get("crypto")) is not None and held.owned != second,
            timeout=30,
        )
    assert refused == ["crypto"]
    assert any(
        line.startswith("control was not told of project crypto's fence at once")
        for line in site.said
    )
    assert not any(project == "lattice" for project, _ in site.fenced)


async def test_a_connector_is_never_attached_again_under_inputs_it_was_not_made_from(
    sites: Sites,
) -> None:
    """Crypto's connector process ends, and a new revision is granted before any poll reads
    it: its recovery reads the inputs first, and fences and replaces it rather than attach
    it again under the superseded revision."""
    site = sites()
    clock = FakeClock()
    owner = site.owner(clock=clock, poll=10**6)
    await owner.start()
    held = owner.held["crypto"]
    first = held.running
    assert first is not None
    site.worker.policies["crypto"] += b"# a revision granted later\n"
    async with keeping(site, owner):
        first.process.terminate()
        deadline = time.monotonic() + 60
        while (now := owner.held.get("crypto")) is None or now.owned == held.owned:
            assert time.monotonic() < deadline, site.said[-3:]
            clock.advance(31)
            await asyncio.sleep(0.05)
    assert ("bind", "crypto", digest(site.worker.policies["crypto"])) in site.worker.events
    attached = [
        line
        for line in site.journal.read_text().splitlines()
        if line.startswith(f"openshell connector {held.owned.name} token ")
    ]
    assert len(attached) == 1  # its first exec alone: never attached again
    assert any("crypto's policy revision in force changed" in line for line in site.said)


async def test_up_deletes_the_connectors_of_projects_no_longer_named(sites: Sites) -> None:
    """A connector sandbox an earlier launcher made for a project the configuration no
    longer names is deleted at the start, by its identity, and its registration goes."""
    site = sites()
    directory = site.layout.root / "connectors" / "retired"
    records = directory / "records"
    for path in (directory.parent, directory, records):
        path.mkdir(mode=0o700, exist_ok=True)
        path.chmod(0o700)
    record = records / "earlier.json"
    record.write_text(json.dumps({"name": "ss-conn-0000000000", "id": "a" * 32}) + "\n")
    record.chmod(0o600)
    connectors.register(directory / "registration.json", "test-secret-retired-token", [SERVER])
    site.change(sandboxes={"ss-conn-0000000000": {"id": "a" * 32, "phase": "Ready"}})
    owner = site.owner()
    await owner.start()
    assert "ss-conn-0000000000" not in site.sandboxes()
    assert not record.exists()
    assert not (directory / "registration.json").exists()
    assert "a" * 32 in site.worker.unbound
    assert set(owner.held) == set(PROJECTS)


def test_a_classification_that_becomes_readable_changes_the_fence() -> None:
    """Review of C4, a nit: a server whose classification revision could not be read at the
    last compile, readable now, is a classification change; one still unreadable is none."""
    old = connectors.Fence("sha256:" + "1" * 64, {"papers": None})
    assert old.change(connectors.Fence(old.policy, {"papers": None, SERVER: "a" * 64})) == (
        "classification"
    )
    assert old.change(connectors.Fence(old.policy, {"papers": None, SERVER: None})) is None
    assert old.change(connectors.Fence(old.policy, {})) is None


@dataclass(frozen=True)
class Seen:
    """One request a connector sandbox's proxy took: the sandbox, the method and tool, the
    credential header as the connector sent it, and what the server received for it."""

    sandbox: str
    method: str
    tool: str | None
    placeholder: str | None
    sent: str | None
    """The secret the placeholder resolved to, or none when the proxy refused it."""


@dataclass
class Checks:
    """The worker's word as control's hub asks it: no call here is held, and each
    listing report is taken."""

    reports: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])

    async def __call__(self, request: int, reason: str, call: HeldCall) -> bool:
        return False

    async def report(
        self,
        value: ListingReportRequest,
        project: str,
        session: str | None,
        run: str | None,
        *,
        reporter: str,
        policy: str | None = None,
    ) -> ListingReportReply:
        self.reports.append((value.server, project))
        return ListingReportReply(drifted=False)


@dataclass
class Connectors:
    """Control's hub, each connector sandbox's proxy, and the records of the middleware."""

    hub: ConnectorHub
    events: EventStore
    seen: list[Seen]

    def records(self, kind: str) -> list[dict[str, Any]]:
        with StoreReader(self.events.path) as reader:
            return [record.data() for record in reader.records() if record.kind == kind]

    async def run(self, project: str, attempt: str) -> McpAnswer:
        """A scripted run of ``project``: it lists the server's tools and calls one."""
        owner = Ownership(project=project, session="main", work=RUN, run=RUN, epoch=1)
        asked = partial(
            self.hub.request, project, attempt, owner, lambda: None, server=SERVER,
            session="main", run=RUN,
        )  # fmt: skip
        listed = await asked(method="tools/list", params={}, call=None)
        assert listed.failure is None, listed.failure
        params = {"name": READ_TOOL, "arguments": {"query": "lattice reduction"}}
        return await asked(method="tools/call", params=params, call="call-1")


async def test_a_classification_that_takes_tools_away_fences_its_connector_first(
    sites: Sites, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-check of C4: a change of fence inputs that could narrow what a connector may do
    registers the next token before its successor is made. Here crypto's accepted
    classification takes every tool but one away, and the gateway refuses creates: the
    registered token changes at once, a call made then finds no connection of crypto's to
    take it, and the old connector goes, never serving under the looser classification."""
    store = PolicyStore(tmp_path / "middleware" / "state")
    lattice = bound_to(SERVER)
    site = sites(
        lattice=lattice,
        servers=dict(DIRECT["servers"]),
        listen=free_port({18100, 18200, 18201}),
        store=store,
    )
    store.add_policy((tmp_path / "site" / "policy.yaml").read_bytes())
    store.add_policy(lattice.encode())
    owner = site.owner(poll=0.05, drain=30)
    async with real_connectors(site, store, tmp_path) as connected:
        await owner.start()
        assert all(connected.hub.available(project) for project in PROJECTS), site.said
        first = owner.held["crypto"]
        before = set(first.compiled.egress.servers[SERVER]["tools"]["allow"])
        token = site.registered("crypto").get("token_sha256")
        narrower = {SERVER: classification({READ_TOOL: "read"})}
        site.worker.classifications["crypto"] = narrower
        answer = await site.worker.read("crypto", [SERVER])
        after = connectors.compile_fence(site.config, "crypto", answer, site.managed)
        assert set(after.egress.servers[SERVER]["tools"]["allow"]) < before  # it narrows
        del site.worker.classifications["crypto"]
        site.change(behaviour="create-fails")
        async with keeping(site, owner):
            site.worker.classifications["crypto"] = narrower
            await eventually(
                lambda: site.registered("crypto").get("token_sha256") != token, timeout=30
            )
            link = connected.hub._link
            asked = asyncio.Event()

            async def asking(project: str, deadline: float | None = None) -> Any:
                if project == "crypto":
                    asked.set()
                return await link(project, deadline)

            monkeypatch.setattr(connected.hub, "_link", asking)
            waiting = asyncio.ensure_future(connected.run("crypto", "cap-" + "3" * 48))
            await asyncio.wait_for(asked.wait(), 60)
            assert connected.hub.current("crypto") is None  # nothing goes to the old one
            assert not waiting.done()
            assert connected.seen == []
            waiting.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await waiting
            await eventually(
                lambda: any("crypto's connector was not replaced" in line for line in site.said),
                timeout=30,
            )
            await eventually(lambda: first.owned.name not in site.sandboxes(), timeout=60)
            assert connected.hub.available("lattice")


def upstream(message: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
    """The MCP server behind every proxy: JSON for the handshake, event streams for the
    rest."""
    if "id" not in message:
        return 202, {}, b""
    if message.get("method") == "initialize":
        result = {"protocolVersion": "2025-11-25", "capabilities": {}, "serverInfo": {"name": "f"}}
        answer = {"jsonrpc": "2.0", "id": message["id"], "result": result}
        headers = {"Content-Type": "application/json", "Mcp-Session-Id": "upstream-1"}
        return 200, headers, json.dumps(answer).encode()
    if message.get("method") == "tools/list":
        tools = [{"name": name, "inputSchema": {"type": "object"}} for name in TOOLS]
        result: dict[str, Any] = {"tools": tools}
    else:
        result = {"content": [{"type": "text", "text": f"{message['params']['name']} ran"}]}
    final = {"jsonrpc": "2.0", "id": message["id"], "result": result}
    stream = b"event: message\ndata: " + json.dumps(final).encode() + b"\n\n"
    return 200, {"Content-Type": "text/event-stream"}, stream


def proxies(site: Site, middleware: PolicyMiddleware, seen: list[Seen]) -> web.Application:
    """Each connector sandbox's OpenShell proxy, at ``/<sandbox>/<server>``: the native
    rules its recorded policy compiled, the placeholders of the providers attached to it
    resolved toward the endpoint bound to them alone, then the middleware with the
    sandbox's compiled config and the binding the owner made."""
    numbers = itertools.count(1)

    async def handle(request: web.Request) -> web.StreamResponse:
        name, server = request.match_info["sandbox"], request.match_info["server"]
        sandbox = site.sandboxes().get(name)
        if sandbox is None:
            return web.json_response({"error": "sandbox_not_found"}, status=404)
        compiled = yaml.safe_load(sandbox["policy"])
        entry = compiled["network_policies"].get(f"mcp-{server}")
        if entry is None:
            return web.json_response({"error": "policy_denied", "layer": "l4"}, status=403)
        (endpoint,) = entry["endpoints"]
        body = await request.read()
        message = json.loads(body)
        method = str(message.get("method"))
        tool = (message.get("params") or {}).get("name") if method == "tools/call" else None
        admitted = {
            name
            for rule in endpoint["rules"]
            if rule["allow"]["method"] == "tools/call"
            for name in rule["allow"]["tool"]["any"]
        }
        if tool is not None and tool not in admitted:
            return web.json_response({"error": "policy_denied", "layer": "l7"}, status=403)
        placeholder = request.headers.get(CREDENTIAL)
        sent = None
        if placeholder is not None:
            provider = str((endpoint.get("credential_binding") or {}).get("provider"))
            attached = provider in sandbox.get("providers", [])
            if not attached or placeholder not in PLACEHOLDERS[provider].values():
                seen.append(Seen(name, method, tool, placeholder, None))
                denial = {"error": "credential_endpoint_mismatch"}
                return web.json_response(denial, status=403)
            sent = SECRETS[provider]
        settings = json.loads((site.state.parent / "uploads" / name / "connector.json").read_text())
        address = urlsplit(settings["servers"][server]["url"])
        (middleware_entry,) = compiled["network_middlewares"].values()
        facts = HttpRequestFacts(
            sandbox_id=sandbox["id"],
            request_id=f"req-{next(numbers)}",
            scheme="https",
            host=address.hostname or "",
            port=443,
            method=request.method,
            path=address.path,
            query=request.query_string,
            headers=tuple(
                (key.lower(), value)
                for key, value in request.headers.items()
                if key.lower() not in WITHHELD
            ),
            body=body,
            config=middleware_entry["config"],
        )
        verdict = middleware.evaluate_http(facts)
        if not verdict.allowed:
            denial = {"error": "middleware_denied", "reason_code": verdict.reason_code}
            return web.json_response(denial, status=403)
        seen.append(Seen(name, method, tool, placeholder, sent))
        status, headers, answer = upstream(message)
        check = middleware.check_listing(
            facts.request_id,
            facts.sandbox_id,
            stream=headers.get("Content-Type") == "text/event-stream",
        )
        if check is not None and status == 200:
            check.feed(answer)
            outcome = check.finish()
            assert outcome.body is not None
            answer = outcome.body
        return web.Response(status=status, body=answer, headers=headers)

    app = web.Application()
    app.router.add_post("/{sandbox}/{server}", handle)
    return app


@asynccontextmanager
async def real_connectors(
    site: Site, store: PolicyStore, tmp_path: Path
) -> AsyncIterator[Connectors]:
    """Control's connector listener with the real hub, reading the registrations the owner
    writes, and the proxies; the OpenShell stand-in runs the real connector."""
    with EventStore(tmp_path / "middleware" / "events.db", timeout=0.5) as events:
        middleware = PolicyMiddleware(
            store,
            ceiling=PoolCeiling.unrestricted(),
            floor=HardFloor(),
            events=StoreSink(events),
            requests=partial(_read_records, events.path),
            listings=ToolListings(),
        )
        seen: list[Seen] = []
        checks = Checks()
        hub = ConnectorHub(
            {project: site.layout.root / "connectors" / project / "registration.json"
             for project in PROJECTS},
            image_revision=REVISION,
            requests=checks,
            listings=cast(WorkerListings, checks),
        )  # fmt: skip
        listener = web.Application()
        listener.router.add_get("/connector", hub.accept)
        listen = int(orchestrator.configured(site.config).connector_listen.rpartition(":")[2])
        (tmp_path / "image.json").write_text(
            json.dumps({"profile": "orchestrator", "revision": REVISION})
        )
        async with (
            TestServer(listener, host="127.0.0.1", port=listen),
            TestServer(proxies(site, middleware, seen), host="127.0.0.1") as proxy,
        ):
            site.change(
                connector={
                    "python": sys.executable,
                    "proxy": f"http://127.0.0.1:{proxy.port}",
                    "placeholders": PLACEHOLDERS,
                }
            )
            try:
                yield Connectors(hub, events, seen)
            finally:
                site.stop.set()
                await hub.close()
                await site.supervisor.stop()


def placeholders(site: Site, name: str) -> dict[str, str]:
    """The placeholders sandbox ``name``'s connector last ran with, as the stand-in noted."""
    prefix = f"openshell connector {name} placeholders "
    lines = [line for line in site.journal.read_text().splitlines() if line.startswith(prefix)]
    return json.loads(lines[-1].removeprefix(prefix))


@pytest.mark.parametrize("provider", [SERVER, OWN], ids=["shared-provider", "own-provider"])
async def test_a_runs_call_leaves_its_own_projects_connector_sandbox(
    sites: Sites, tmp_path: Path, provider: str
) -> None:
    """F9: a scripted run of crypto lists and calls a tool. Each request leaves crypto's
    connector sandbox, and the middleware decides and records it as crypto's, from
    crypto's sandbox, under crypto's revision; lattice's proxy and the middleware's records
    see nothing of it. Each sandbox attaches only the providers its endpoints bind: with
    one shared provider both connectors hold one placeholder, so no string tells them
    apart; with a provider of lattice's own, its placeholder is in no request of crypto's
    and its secret never reaches the server for crypto."""
    store = PolicyStore(tmp_path / "middleware" / "state")
    lattice = bound_to(provider)
    site = sites(
        lattice=lattice,
        providers=sorted({SERVER, provider}),
        servers=dict(DIRECT["servers"]),
        listen=free_port({18100, 18200, 18201}),
        store=store,
    )
    crypto_policy = store.add_policy((tmp_path / "site" / "policy.yaml").read_bytes())
    store.add_policy(lattice.encode())
    owner = site.owner()
    async with real_connectors(site, store, tmp_path) as connected:
        await owner.start()
        assert all(connected.hub.available(project) for project in PROJECTS), site.said
        crypto, lattice_name = owner.held["crypto"].owned, owner.held["lattice"].owned.name
        made = site.sandboxes()
        assert made[crypto.name]["providers"] == [SERVER]
        assert made[lattice_name]["providers"] == [provider]
        answer = await asyncio.wait_for(connected.run("crypto", "cap-" + "1" * 48), 60)
        assert answer.failure is None, answer.failure
        assert answer.result is not None
        records = connected.records("mcp-call")
        assert {record.get("method") for record in records} >= {"tools/list", "tools/call"}
        assert {
            (record["project"], record["sandbox_id"], record["policy"]["digest"])
            for record in records
        } == {("crypto", crypto.id, crypto_policy.digest)}
        (call,) = [record for record in records if record.get("method") == "tools/call"]
        assert (call["outcome"], call["run"]) == ("admitted", RUN)
        assert {seen.sandbox for seen in connected.seen} == {crypto.name}
        shared = PLACEHOLDERS[SERVER]["CF_ACCESS_CLIENT_ID"]
        assert {seen.placeholder for seen in connected.seen} == {shared}
        assert {seen.sent for seen in connected.seen} == {SECRETS[SERVER]}
        if provider == SERVER:
            # One placeholder in both: what keeps them apart is the binding (CS-6).
            assert placeholders(site, crypto.name) == placeholders(site, lattice_name)
        else:
            own = PLACEHOLDERS[OWN]["CF_ACCESS_CLIENT_ID"]
            assert placeholders(site, lattice_name) == {"CF_ACCESS_CLIENT_ID": own}
            assert own not in {seen.placeholder for seen in connected.seen}
            assert SECRETS[OWN] not in {seen.sent for seen in connected.seen}


async def test_a_call_made_once_its_connector_is_fenced_goes_out_under_the_new_revision(
    sites: Sites, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F10 with the real connector: crypto's connector is bound to R1, and R2 is granted.
    Within the poll crypto's next token is registered, so control sends the connector of R1
    nothing more; a call made then waits for the connector of R2, and goes out from its
    sandbox, decided under R2. The connector of R1 then ends and its sandbox goes;
    lattice's connector is untouched."""
    store = PolicyStore(tmp_path / "middleware" / "state")
    lattice = bound_to(SERVER)
    site = sites(
        lattice=lattice,
        servers=dict(DIRECT["servers"]),
        listen=free_port({18100, 18200, 18201}),
        store=store,
    )
    store.add_policy((tmp_path / "site" / "policy.yaml").read_bytes())
    store.add_policy(lattice.encode())
    owner = site.owner(poll=0.05, drain=30)
    async with real_connectors(site, store, tmp_path) as connected:
        await owner.start()
        assert all(connected.hub.available(project) for project in PROJECTS), site.said
        first = owner.held["crypto"].owned
        other = owner.held["lattice"].owned
        token = site.registered("crypto").get("token_sha256")
        other_token = site.registered("lattice").get("token_sha256")
        go = asyncio.Event()
        run = owner._run  # held back until the test has made its call

        async def held_back(project: str, held: connectors.Held) -> None:
            if project == "crypto" and held.owned.name != first.name:
                await go.wait()
            await run(project, held)

        monkeypatch.setattr(owner, "_run", held_back)
        granted = (tmp_path / "site" / "policy.yaml").read_bytes() + b"# granted later\n"
        second = store.add_policy(granted)
        async with keeping(site, owner):
            site.worker.policies["crypto"] = granted
            await eventually(
                lambda: site.registered("crypto").get("token_sha256") != token, timeout=60
            )
            link = connected.hub._link
            asked = asyncio.Event()

            async def asking(project: str, deadline: float | None = None) -> Any:
                if project == "crypto":
                    asked.set()
                return await link(project, deadline)

            monkeypatch.setattr(connected.hub, "_link", asking)
            waiting = asyncio.ensure_future(connected.run("crypto", "cap-" + "2" * 48))
            await asyncio.wait_for(asked.wait(), 60)
            # The call asked for crypto's connection, and there is none to take it: nothing
            # goes to the fenced connector, and the call waits for the next.
            assert connected.hub.current("crypto") is None
            assert not waiting.done()
            assert connected.seen == []
            go.set()
            answer = await asyncio.wait_for(waiting, 60)
            assert answer.failure is None, answer.failure
            now = owner.held["crypto"].owned
            assert now.name != first.name
            assert {
                (record["project"], record["sandbox_id"], record["policy"]["digest"])
                for record in connected.records("mcp-call")
            } == {("crypto", now.id, second.digest)}
            # Deleted, then unbound.
            await eventually(lambda: first.id in site.worker.unbound, timeout=60)
            assert first.name not in site.sandboxes()
            assert owner.held["lattice"].owned == other
            assert site.registered("lattice").get("token_sha256") == other_token
            assert connected.hub.available("lattice")


async def test_a_torn_down_projects_quiet_connector_ends_at_once_with_nothing_asking(
    sites: Sites, tmp_path: Path
) -> None:
    """CS-10, CS-29, CS-30 with the real connector over control's real hub: crypto's new
    revision leaves every server out, so that its runs ask nothing, its check is refused
    and its canaries are skipped, and no Connectors page need be open. The owner's fence
    reaches control's fence route at once (``fence_control``, with the launcher's token),
    and the old connector's quiet connection closes then, so that its process ends and its
    sandbox goes within seconds, not at its drain; lattice's is untouched."""
    store = PolicyStore(tmp_path / "middleware" / "state")
    lattice = bound_to(SERVER)
    listen = free_port({18100, 18200, 18201})
    control = free_port({18100, 18200, 18201, listen})
    site = sites(
        lattice=lattice,
        servers=dict(DIRECT["servers"]),
        listen=listen,
        store=store,
        control=control,
    )
    store.add_policy((tmp_path / "site" / "policy.yaml").read_bytes())
    store.add_policy(lattice.encode())
    token = site.layout.token(parts.FENCE_CALLER)
    ensure_token(token)
    told: list[str] = []
    async with real_connectors(site, store, tmp_path) as connected:

        async def fence_route(request: web.Request) -> web.Response:
            """Control's fence route in front of its real hub (``POST /connectors/fence``)."""
            if request.headers.get("Authorization") != "Bearer " + token.read_text().strip():
                raise web.HTTPNotFound()
            project = (await request.json())["project"]
            told.append(project)
            connected.hub.fence(project)
            return web.json_response({"project": project})

        route = web.Application()
        route.router.add_post("/connectors/fence", fence_route)
        async with TestServer(route, host="127.0.0.1", port=control):
            owner = site.owner(poll=0.05, drain=600, fence=None)  # the launcher's own call
            await owner.start()
            assert all(connected.hub.available(project) for project in PROJECTS), site.said
            first = owner.held["crypto"].owned
            other = owner.held["lattice"].owned
            async with keeping(site, owner):
                site.worker.policies["crypto"] = NO_SERVERS
                await eventually(
                    lambda: site.told("crypto") == {"offered": False, "reason": "policy"},
                    timeout=30,
                )
                await eventually(lambda: first.name not in site.sandboxes(), timeout=15)
                assert told == ["crypto"]
                assert owner.held["lattice"].owned == other
                assert connected.hub.available("lattice")


# The managed records (docs/specs/managed-connectors-and-skills.md, MC-25, MC-27, MC-28).


async def test_an_assigned_server_gives_its_project_a_connector_within_a_poll(
    sites: Sites,
) -> None:
    """F8 on a host: crypto alone is a connector project at ``up``; once the records assign
    lattice papers, which its policy declares, the poll gives lattice a connector, crypto's
    untouched, with nothing restarted; once they no longer make lattice a connector
    project, it is fenced, control told at once, and its connector retired."""
    site = sites()
    site.managed = site.managed.model_copy(update={"projects": {"crypto": (SERVER,)}})
    owner = site.owner(poll=0.05, drain=0.3)
    await owner.start()
    crypto = owner.held["crypto"].owned
    assert "lattice" not in owner.held
    assert not (site.layout.root / "connectors" / "lattice").exists()
    async with keeping(site, owner):
        site.managed = site.managed.model_copy(
            update={"projects": {"crypto": (SERVER,), "lattice": ("papers",)}, "revision": 2}
        )
        await eventually(lambda: "lattice" in owner.held, timeout=60, describe="lattice's")
        assert site.registered("lattice")["servers"] == ["papers"]
        assert site.registered("lattice")["left_out"] == {}
        assert owner.held["crypto"].owned == crypto
        lattice = owner.held["lattice"].owned.name
        site.managed = site.managed.model_copy(
            update={"projects": {"crypto": (SERVER,)}, "revision": 3}
        )
        await eventually(lambda: lattice not in site.sandboxes(), timeout=60)
        assert "lattice" not in owner.held
        assert site.registered("lattice") == {}
        assert ("lattice", {}) in site.fenced
        assert connectors.states(site.config, site.layout)["lattice"] == (
            f"no connector: {connectors.NO_PROJECT}"
        )
        assert owner.held["crypto"].owned == crypto


async def test_a_server_its_policy_does_not_declare_waits_for_the_operators_revision(
    sites: Sites,
) -> None:
    """F6 on a host, the owner's side: the records assign lattice the server, which its
    policy does not declare, and papers, which it does; its registration serves papers and
    names the server left out, ``awaiting_policy``, with the revision compared; once the
    operator's revision declares it, the next poll serves both."""
    site = sites()
    owner = site.owner(poll=0.05, drain=0.3)
    await owner.start()
    found = site.registered("lattice")
    assert (found["servers"], found["left_out"]) == (["papers"], {SERVER: "awaiting_policy"})
    assert found["policy"] == digest(site.worker.policies["lattice"])
    async with keeping(site, owner):
        site.worker.policies["lattice"] = (
            bound_to(SERVER)
            .replace(
                "mcp:\n  servers:\n",
                "mcp:\n  servers:\n    papers:\n      url: https://papers.example.invalid/mcp\n"
                '      revision: "2025-11-25"\n      auth: {mode: none}\n'
                '      tools: {allow: ["papers_*"]}\n',
            )
            .encode()
        )
        await eventually(
            lambda: site.registered("lattice").get("servers") == [SERVER, "papers"], timeout=60
        )
        assert site.registered("lattice")["left_out"] == {}


async def test_past_its_bound_a_connector_project_waits_for_a_place(sites: Sites) -> None:
    """MC-28 on a host, ``[mcp_direct] max_connectors``: with one place, one project holds
    a connector and the other registers its servers ``awaiting_slot``, its runs told so;
    once the first is no connector project, the other's is made."""
    site = sites()
    owner = site.owner(poll=0.05, drain=0.3)
    owner.max = 1
    site.worker.policies["lattice"] = bound_to(SERVER).encode()
    await owner.start()
    (first,) = owner.held
    (other,) = [project for project in PROJECTS if project != first]
    found = site.registered(other)
    assert found["servers"] == []
    assert set(found["left_out"].values()) == {"awaiting_slot"}
    assert site.told(other) == {"offered": False, "reason": "awaiting_slot"}
    async with keeping(site, owner):
        site.managed = site.managed.model_copy(
            update={"projects": {other: site.managed.projects[other]}, "revision": 2}
        )
        await eventually(lambda: other in owner.held, timeout=60, describe="the other's")
        assert site.registered(other)["servers"]
        assert first not in owner.held


async def test_an_older_answer_or_a_failed_read_of_the_records_changes_nothing(
    sites: Sites,
) -> None:
    """Review of M2, finding 2: control's answer at an earlier revision than the owner
    follows, such as an empty one before control's first read of the records, and a read
    that fails, change nothing; a newer answer that names no connector project retires
    them all."""
    site = sites()
    owner = site.owner(poll=0.05, drain=0.3)
    await owner.start()
    held = {project: owner.held[project].owned.name for project in owner.held}
    assert set(held) == set(PROJECTS)
    async with keeping(site, owner):
        site.managed = ManagedConnectors(revision=0, servers={}, projects={})
        await eventually(lambda: any("before 1, which the owner follows" in line
                                     for line in site.said), timeout=30)  # fmt: skip
        failing = site.records

        async def unread() -> ManagedConnectors:
            raise LauncherError("control did not answer the managed connectors: refused")

        owner.read_records = unread
        await eventually(lambda: any("refused; the last read stands" in line
                                     for line in site.said), timeout=30)  # fmt: skip
        await asyncio.sleep(0.5)  # ten more polls
        assert {project: owner.held[project].owned.name for project in owner.held} == held
        assert all(name in site.sandboxes() for name in held.values())
        owner.read_records = failing
        site.managed = ManagedConnectors(revision=2, servers={}, projects={})
        await eventually(lambda: not owner.held, timeout=60)
        await eventually(lambda: all(n not in site.sandboxes() for n in held.values()), timeout=60)


async def test_a_connector_project_left_with_no_server_loses_its_connector(
    sites: Sites,
) -> None:
    """Review of M2, finding 3: once the records give crypto no server (its last assignment
    removed, or its server held back), the worker is not asked for fence inputs naming
    none, which it refuses; crypto's connector is fenced and retired, so that nothing calls
    the server through it, and its runs are told no server is named. Given one again, it is
    made again."""
    site = sites()
    asked: list[tuple[str, tuple[str, ...]]] = []
    real = site.worker.read

    async def worker_read(project: str, servers: Sequence[str]) -> RuntimeClassifications:
        asked.append((project, tuple(servers)))
        if not servers:  # as the worker's route refuses it
            raise LauncherError("the worker refused GET /v1/runtime-classifications: 400")
        return await real(project, servers)

    site.worker.read = worker_read
    owner = site.owner(poll=0.05, drain=0.3)
    await owner.start()
    first = owner.held["crypto"].owned.name
    async with keeping(site, owner):
        projects = {**site.managed.projects, "crypto": ()}
        site.managed = site.managed.model_copy(update={"projects": projects, "revision": 2})
        await eventually(lambda: first not in site.sandboxes(), timeout=60)
        assert "crypto" not in owner.held
        assert site.registered("crypto") == {}
        assert ("crypto", {}) in site.fenced
        assert site.told("crypto") == {"offered": False, "reason": "not_configured"}
        assert connectors.states(site.config, site.layout)["crypto"] == (
            f"no connector: {connectors.NO_SERVER}"
        )
        assert ("crypto", ()) not in asked
        site.managed = site.managed.model_copy(
            update={"projects": {**projects, "crypto": (SERVER,)}, "revision": 3}
        )
        await eventually(lambda: "crypto" in owner.held, timeout=60)
        assert owner.held["crypto"].owned.name != first


async def test_a_revision_that_does_not_compile_holds_no_place(sites: Sites) -> None:
    """Review of M2, L3: with one place, crypto holds it and lattice waits; once crypto's
    revision does not compile, crypto holds no connector and so no place, and lattice's
    connector is made."""
    site = sites()
    owner = site.owner(poll=0.05, drain=0.3)
    owner.max = 1
    site.worker.policies["lattice"] = bound_to(SERVER).encode()
    site.managed = site.managed.model_copy(
        update={"projects": {"crypto": (SERVER,), "lattice": (SERVER,)}}
    )
    await owner.start()
    (first,) = owner.held
    (other,) = [project for project in PROJECTS if project != first]
    async with keeping(site, owner):
        site.worker.policies[first] = NO_COMPILE
        await eventually(lambda: other in owner.held, timeout=60, describe="the other's")
        assert first not in owner.placed


async def test_a_server_awaiting_its_classification_is_listed_until_an_admin_accepts_one(
    sites: Sites,
) -> None:
    """F9 on a host, the owner's side (MC-31): lattice's policy approves papers, added
    through the records, with ``classification: accepted`` and no revision of lattice's in
    force. Its connector is made and holds papers for listings only, admitting none of its
    tools; the registration names it among the servers and as ``awaiting_classification``,
    and lattice's runs are told so, offered nothing. Once an admin's acceptance is in
    force, the next poll serves papers, with the tools the revision admits, and lattice's
    runs are offered it."""
    site = sites(
        lattice=LATTICE.replace('tools: {allow: ["papers_*"]}', "classification: accepted")
    )
    owner = site.owner(poll=0.05, drain=0.3)
    await owner.start()
    found = site.registered("lattice")
    assert (found["servers"], found["left_out"]) == (
        ["papers"],
        {SERVER: "awaiting_policy", "papers": "awaiting_classification"},
    )
    assert "lattice" in owner.held  # its connector runs, to list papers
    held = owner.held["lattice"].compiled.egress.servers["papers"]
    assert held["tools"] == {"allow": [], "deny": []}
    assert site.told("lattice") == {"offered": False, "reason": "awaiting_classification"}
    async with keeping(site, owner):
        accepted = (
            "apiVersion: sandbox-science/v0alpha1\nkind: ToolClassification\nserver: papers\n"
            'tools:\n  papers_search:\n    class: read\n    reason: "Reviewed."\n'
        )
        site.worker.classifications["lattice"] = {"papers": accepted}
        await eventually(
            lambda: site.registered("lattice").get("left_out") == {SERVER: "awaiting_policy"},
            timeout=60,
        )
        assert site.registered("lattice")["servers"] == ["papers"]
        assert site.told("lattice") is None

        def admitted() -> list[str]:
            made = owner.held.get("lattice")
            return made.compiled.egress.servers["papers"]["tools"]["allow"] if made else []

        await eventually(lambda: admitted() == ["papers_search"], timeout=60)


async def test_f9_a_hints_draft_an_admin_accepts_gives_the_projects_runs_its_tools(
    sites: Sites, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F9 end to end on a host, with the worker's own review: papers, approved with
    ``classification: accepted``, is held by lattice's connector for listings only, and
    lattice's runs are offered nothing. The listing its connector reports reaches the
    worker; an admin's draft from its hints, accepted for lattice, is the revision the
    worker answers the owner, whose next poll serves papers's classified tools, and
    lattice's runs are offered them. crypto, which accepted nothing, is untouched."""
    from sandbox_science.contracts.classifications import ListingReport
    from sandbox_science.event_store import EventStore
    from sandbox_science.policy.detection import pin_digest
    from sandbox_science.policy.store import PolicyStore as WorkerPolicyStore
    from sandbox_science.testing import FakeClock
    from sandbox_science.worker.classifications import ClassificationDesk, runtime_classifications
    from sandbox_science.worker.permissions import Permissions
    from sandbox_science.worker.store import Store

    policy = LATTICE.replace('tools: {allow: ["papers_*"]}', "classification: accepted")
    site = sites(lattice=policy)
    store = WorkerPolicyStore(tmp_path / "policy-store")
    loaded = store.add_policy(policy.encode())
    events = EventStore(tmp_path / "policy-store" / "events.db", timeout=5)
    permissions = Permissions(tmp_path / "policy-store" / "events.db")
    worker = Store(tmp_path / "worker.sqlite3")
    desk = ClassificationDesk(
        store, permissions, {"lattice": loaded}.get, worker.classification_receipts,
        FakeClock(), listings=worker.listing_reports,
    )  # fmt: skip
    fixed = site.worker.read

    async def read(project: str, servers: Sequence[str]) -> RuntimeClassifications:
        found = await fixed(project, servers)
        if project != "lattice":
            return found
        accepted = runtime_classifications(store, project, servers)
        return found.model_copy(update={"servers": accepted.servers})

    monkeypatch.setattr(site.worker, "read", read)
    owner = site.owner(poll=0.05, drain=0.3)
    await owner.start()
    try:
        assert site.told("lattice") == {"offered": False, "reason": "awaiting_classification"}
        tools = {
            "papers_search": (hashlib.sha256(b"search").hexdigest(), "read"),
            "papers_save": (hashlib.sha256(b"save").hexdigest(), "unclassified"),
        }
        # The connector's check, as control's hub reports it: its connector's, under the
        # policy revision the owner registered it with, the one the worker has in force.
        revision = site.registered("lattice")["policy"]
        assert revision == loaded.digest
        report = ListingReport.model_validate(
            {
                "project_id": "lattice",
                "server": "papers",
                "tools": [
                    {"name": name, "digest": pin, "hint": hint}
                    for name, (pin, hint) in tools.items()
                ],
                "listing": pin_digest({name: pin for name, (pin, _) in tools.items()}),
                "reporter": "connector",
                "policy": revision,
            }
        )
        desk.report_listing(report, "connector")
        draft = desk.draft_from_hints("lattice", "papers")
        accepted = desk.accept_draft("lattice", "papers", draft.draft, draft.yaml, "Read.", "op-1")
        assert accepted.widenings == ["papers_search"]
        async with keeping(site, owner):

            def admitted() -> set[str]:
                made = owner.held.get("lattice")
                egress = made.compiled.egress if made is not None else None
                if egress is None or "papers" in egress.left_out:
                    return set()
                return set(egress.servers["papers"]["tools"]["allow"])

            await eventually(lambda: admitted() == {"papers_search", "papers_save"}, timeout=60)
            await eventually(lambda: site.told("lattice") is None, timeout=60)
            assert site.registered("lattice")["left_out"] == {SERVER: "awaiting_policy"}
            assert site.told("crypto") is None
    finally:
        permissions.close()
        events.close()


async def test_the_hosts_registrar_waits_for_the_connectors_made_with_a_server(
    sites: Sites,
) -> None:
    """MC-20 and MC-45 on a host: after its provider's update, each connector that attaches
    the provider is attached again in its sandbox with a new token, and no other; once the
    records give no project the server, the owner says no connector sandbox attaches its
    provider only after the old sandbox is deleted."""
    site = sites()
    owner = site.owner(poll=0.05, drain=0.3)
    await owner.start()
    crypto = owner.held["crypto"].owned.name
    tokens = {project: site.registered(project)["token_sha256"] for project in PROJECTS}
    assert owner.attaching(SERVER)
    assert not owner.attaching("notes")
    await owner.reattach(SERVER)
    assert owner.held["crypto"].owned.name == crypto
    assert site.registered("crypto")["token_sha256"] != tokens["crypto"]
    assert site.registered("lattice")["token_sha256"] == tokens["lattice"]
    async with keeping(site, owner):
        site.managed = ManagedConnectors(
            revision=site.managed.revision + 1,
            servers={"papers": site.managed.servers["papers"]},
            projects={"lattice": ("papers",)},
        )
        await eventually(lambda: not owner.attaching(SERVER), timeout=60)
        assert crypto not in site.sandboxes()


async def test_the_hosts_registrar_goes_by_the_provider_a_connector_attaches(
    sites: Sites,
) -> None:
    """MC-50 and CS-31 on a host: both projects serve the server, lattice through a provider
    of its own. Only lattice's sandbox attaches that provider, and its update attaches
    lattice's connector again, not crypto's; the shared provider's update attaches crypto's
    again, not lattice's."""
    site = sites(
        lattice=bound_to(OWN), providers=sorted({SERVER, OWN}), servers=dict(DIRECT["servers"])
    )
    owner = site.owner(poll=0.05, drain=0.3)
    await owner.start()
    assert set(owner.held) == set(PROJECTS)
    tokens = {project: site.registered(project)["token_sha256"] for project in PROJECTS}
    assert owner.attaching(OWN)
    await owner.reattach(OWN)
    assert site.registered("lattice")["token_sha256"] != tokens["lattice"]
    assert site.registered("crypto")["token_sha256"] == tokens["crypto"]
    tokens["lattice"] = site.registered("lattice")["token_sha256"]
    await owner.reattach(SERVER)
    assert site.registered("crypto")["token_sha256"] != tokens["crypto"]
    assert site.registered("lattice")["token_sha256"] == tokens["lattice"]
