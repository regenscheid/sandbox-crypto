# SPDX-License-Identifier: MIT
"""The Kubernetes runtime manager's connector sandboxes when what they are made from changes,
or a step fails (docs/specs/connector-sandboxes.md, CS-10, CS-25, CS-29 to CS-31, CS-39),
against the fake CLI's stand-ins:

- a connector is current only while everything it was made from equals what the manager
  wants: a new image, new servers or a revision made while the manager was down replace
  it, fenced first, and none is ever attached again under other inputs;
- the fence comes before anything that can fail, and is tried again at the next poll;
  after it, a revision that does not compile or leaves every server out gives the project
  no connector, and any other failure retires the old one and its recovery makes the new;
- the worker, control or the gateway being away uses none of the ten attempts, and a
  teardown or a new set of inputs begins them anew;
- a deletion the gateway does not confirm is tried again, its claim held meanwhile, and an
  unbind the worker could not make is tried at each poll;
- a token the attach was given is never given again, and a crash between the fence and its
  record never revives the fenced connector;
- projects the settings no longer name lose their sandboxes, a teardown leaves no token
  registered, and the runtime sandbox the direct path made is replaced;
- a fenced project reads to control as one whose connector is down, never as one its
  policy leaves with no server, a blocked one and one not attached again since the start
  included;
- the operator's ``request replace-connector`` never holds the serve loop, a sandbox kept
  after its deletion's bound is shown and costs no later replacement its claim wait, and a
  claim is free only once no sandbox can still come up on it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from sandbox_science.contracts.classifications import RuntimeClassifications
from sandbox_science.contracts.managed_connectors import ManagedConnectors
from sandbox_science.launcher import runtime_owner
from sandbox_science.launcher.config import LauncherError
from sandbox_science.launcher.mcp import OpenShellError
from sandbox_science.launcher.runtime_manager import RuntimeManager
from sandbox_science.launcher.runtime_manager.connectors import (
    CLAIM_LABEL,
    CLAIMS_LABEL,
    MAX_LIST_PAGES,
    REMOTE,
    ConnectorSandboxes,
    Held,
    Kept,
    claims_label,
    delete_unnamed,
)
from sandbox_science.launcher.runtime_manager.control import ConnectorIssued, ControlError
from sandbox_science.launcher.runtime_manager.records import ManagerRequest
from sandbox_science.launcher.runtime_owner import FileOwnership, Owned
from sandbox_science.launcher.sandboxes import WorkerUnreachableError
from sandbox_science.launcher.state import private_dir, write_private
from sandbox_science.orchestrator.confinement.credentials import (
    CONNECTOR_JOURNAL,
    ConnectorCredentials,
)

from .manager_support import live_connectors
from .test_connector_owner import Worker
from .test_direct_mcp import LATTICE, SERVER, direct_files
from .test_runtime_manager import Bindings, Site, eventually, running, serving
from .test_runtime_manager import direct_files as direct_settings
from .test_runtime_manager import site as site
from .test_runtime_manager_connectors import (
    CLAIMS,
    PAPERS,
    PROJECT_LABEL,
    PROJECTS,
    claim_violations,
    connected,
    connector_settings,
    connectors,
    created,
    manager,
    mounted,
    of,
    worker,
)
from .test_runtime_manager_connectors import (
    every_connector_mounts_an_idle_anchor_claim as every_connector_mounts_an_idle_anchor_claim,
)

pytestmark = pytest.mark.slow

SHORT = 30.0
NEW_IMAGE = "registry.example.test/orchestrator@sha256:" + "1" * 64
NO_SERVERS = (
    b"apiVersion: sandbox-science/v0alpha1\nkind: ProjectPolicy\nmetadata: {name: crypto}\n"
)
"""A revision of crypto's policy that declares no MCP server."""


def digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def journal(site: Site, project: str) -> dict[str, Any]:
    path = site.root / "connectors" / project / "infrastructure-recovery.json"
    return json.loads(path.read_text()) if path.exists() else {}


def shown(site: Site, project: str) -> str:
    try:
        return str(site.status().get("connectors", {}).get(project, ""))
    except (FileNotFoundError, ValueError):
        return ""


def running_in(site: Site, project: str, name: str) -> bool:
    """Status says the project's connector runs in ``name``, whatever it adds of a sandbox
    kept after its deletion's bound."""
    return shown(site, project).partition("; kept ")[0] == f"running in {name}"


def successor(site: Site, project: str, *before: str) -> str | None:
    """The project's one connector sandbox not among ``before``, once it runs."""
    names = [name for name in of(site, project) if name not in before]
    live = set(live_connectors(site.tmp_path).values())
    if len(names) == 1 and names[0] in live and running_in(site, project, names[0]):
        return names[0]
    return None


def two_projects(site: Site) -> dict[str, bytes]:
    files = direct_files(site.tmp_path)
    return {"crypto": (files / "policy.yaml").read_bytes(), "lattice": LATTICE.encode()}


def sandboxes_of(held: RuntimeManager) -> ConnectorSandboxes:
    assert held.connectors is not None
    return held.connectors


class FlakyControl:
    """Control as the manager asks it for crypto's tokens and unregisters: its next
    ``failures`` requests, or its next ``token_failures`` that name servers, get a 503."""

    def __init__(self, inner: Any) -> None:
        self.inner, self.failures, self.token_failures = inner, 0, 0

    def issue_connector(
        self, request: str, project: str, servers: tuple[str, ...], *reasons: Any
    ) -> Any:
        if project == "crypto" and (self.failures or (servers and self.token_failures)):
            if self.failures:
                self.failures -= 1
            else:
                self.token_failures -= 1
            raise ControlError("control answered the connector token request with HTTP 503")
        return self.inner.issue_connector(request, project, servers, *reasons)

    def unregister_connector(self, request: str, project: str) -> None:
        if project == "crypto" and self.failures:
            self.failures -= 1
            raise ControlError("control answered the connector unregister with HTTP 503")
        self.inner.unregister_connector(request, project)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


class RefusingWorker(Worker):
    """Refuses every bind of crypto's connectors."""

    async def bind_connector(self, project: str, sandbox_id: str, policy: str) -> str:
        if project == "crypto":
            raise LauncherError("the worker refused POST /v1/runtime-sandboxes: conflict")
        return await super().bind_connector(project, sandbox_id, policy)


class MendedWorker(RefusingWorker):
    mended = False

    async def bind_connector(self, project: str, sandbox_id: str, policy: str) -> str:
        if self.mended:
            return await Worker.bind_connector(self, project, sandbox_id, policy)
        return await super().bind_connector(project, sandbox_id, policy)


class FlakyUnbindWorker(Worker):
    failures = 0

    async def unbind_runtime(self, sandbox_id: str) -> bool:
        if self.failures:
            self.failures -= 1
            raise LauncherError(
                f"the worker did not answer DELETE /v1/runtime-sandboxes/{sandbox_id}"
            )
        return await super().unbind_runtime(sandbox_id)


class StepWorker(Worker):
    """The worker away while ``away``, and refusing the next ``refusals`` binds."""

    away = False
    refusals = 0

    async def read(self, project: str, servers: Sequence[str]) -> RuntimeClassifications:
        if self.away:
            raise WorkerUnreachableError(
                "the worker did not answer GET /v1/runtime-classifications: refused"
            )
        return await super().read(project, servers)

    async def bind_connector(self, project: str, sandbox_id: str, policy: str) -> str:
        if project == "crypto" and self.refusals:
            self.refusals -= 1
            raise LauncherError("the worker refused POST /v1/runtime-sandboxes: conflict")
        return await super().bind_connector(project, sandbox_id, policy)


class IssuingControl:
    """The manager's client over control's real ``ConnectorCredentials``."""

    def __init__(self, directory: Path) -> None:
        self.issuer = ConnectorCredentials(
            directory / "state" / CONNECTOR_JOURNAL,
            directory / "memory",
            PROJECTS,
            lambda project: (SERVER, PAPERS),
        )
        self.issuer.start()

    def issue_connector(
        self,
        request: str,
        project: str,
        servers: tuple[str, ...],
        left_out: Any = None,
        policy: str | None = None,
    ) -> ConnectorIssued:
        issued = self.issuer.issue(request, project, servers, left_out, policy)
        return ConnectorIssued(project=issued.project, token=issued.token)

    def unregister_connector(self, request: str, project: str) -> None:
        self.issuer.unregister(request, project)


async def bootstrapped(site: Site, held: RuntimeManager) -> None:
    assert await site.ask(held, "bootstrap") is None
    await eventually(lambda: connected(site, *PROJECTS), describe="the connectors")


# What a connector is made from.


async def test_a_new_image_reaches_every_connector(site: Site) -> None:
    """An upgrade gives control and the manager a new image: every connector, made from the
    old one, which control's handshake refuses, is fenced and made anew with it."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    async with serving(manager(site, found)) as first:
        await bootstrapped(site, first)
    site.set_fake(providers=[SERVER], control_image=NEW_IMAGE)
    async with serving(manager(site, found, image=NEW_IMAGE)) as second:
        assert await site.ask(second, "replace") is None
        await eventually(running(site))
        await eventually(
            lambda: (
                connected(site, *PROJECTS)
                and all(connectors(site)[of(site, p)[0]]["image"] == NEW_IMAGE for p in PROJECTS)
            ),
            timeout=SHORT,
            describe="the connectors of the new image",
        )


async def test_a_site_that_narrows_a_projects_servers_reaches_its_connector(site: Site) -> None:
    """A change of the records while the manager is away that gives crypto another server,
    one its policy does not declare, gives crypto no connector at its next start rather than
    attaching the old one with its old servers (MC-25)."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    async with serving(manager(site, found)) as first:
        await bootstrapped(site, first)
    assert site.control.managed is not None
    site.control.managed["projects"]["crypto"] = [PAPERS]
    async with serving(manager(site, found)):
        await eventually(
            lambda: shown(site, "crypto") == "no connector: its policy leaves every server out",
            timeout=SHORT,
        )
        assert of(site, "crypto") == []


async def test_a_crash_after_the_fence_never_revives_the_fenced_predecessor(site: Site) -> None:
    """A manager that stopped after control answered the fence of a new revision, before
    its record went, leaves the record of a connector made from the old one: the next
    manager never attaches it, and makes crypto's anew."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    async with serving(manager(site, found)) as first_manager:
        await bootstrapped(site, first_manager)
        control = first_manager.control
    (first,) = of(site, "crypto")
    directory = site.root / "connectors" / "crypto"
    current = json.loads((directory / "current.json").read_text())
    found.policies["crypto"] += b"# a new revision\n"
    request, servers = secrets.token_hex(16), tuple(current["servers"])
    write_private(
        directory / "credentials.json",
        json.dumps({"request": request, "servers": list(servers), "started": False}) + "\n",
    )
    await asyncio.to_thread(control.issue_connector, request, "crypto", servers)
    before = len(site.steps())
    async with serving(manager(site, found)):
        await eventually(lambda: connected(site, "crypto") and of(site, "crypto") != [first])
    assert [s for s in site.steps()[before:] if s.startswith(f"openshell connector {first} ")] == []


# The fence first, and a failure at each step.

STEPS = ("read", "fence", "compile", "no servers", "token", "create", "bind", "upload", "exec")


@pytest.mark.parametrize("step", STEPS)
async def test_a_failure_at_each_step_of_a_replacement_comes_after_its_fence(
    site: Site, step: str
) -> None:
    """CS-29 for crypto's new revision, a step failing once. Before the fence: a worker
    that does not answer changes nothing until it does, and a fence control refuses is
    tried again at the next poll. After it, the old connector's token is no longer
    registered at once: a revision that does not compile, or leaves every server out,
    gives crypto no connector and retires the old one; any other failure retires it too,
    and the recovery makes the successor, bound to the new revision."""
    site.set_fake(providers=[SERVER])
    found = StepWorker(two_projects(site))
    held = manager(site, found)
    sandboxes = sandboxes_of(held)
    flaky = FlakyControl(sandboxes.control)
    sandboxes.control = cast(Any, flaky)
    async with serving(held):
        await bootstrapped(site, held)
        (first,) = of(site, "crypto")
        (lattice,) = of(site, "lattice")
        token = site.control.connector_token("crypto")
        policy = {"compile": b"not: [a policy", "no servers": NO_SERVERS}.get(
            step, found.policies["crypto"] + b"# a new revision\n"
        )
        if step == "read":
            found.away = True
        elif step == "fence":
            flaky.failures = 1
        elif step == "token":
            flaky.token_failures = 1
        elif step == "bind":
            found.refusals = 1
        elif step in ("create", "upload", "exec"):
            site.set_fake(providers=[SERVER], **{f"fail_connector_{step}": 1})
        found.policies["crypto"] = policy
        revision = digest(policy)
        if step == "read":
            await site.ticks()
            assert of(site, "crypto") == [first]
            assert site.control.connector_token("crypto") == token  # nothing changed
            found.away = False
        else:
            await eventually(
                lambda: site.control.connector_token("crypto") != token, describe="the fence"
            )
        if step in ("compile", "no servers"):
            why = (
                "its policy revision does not compile"
                if step == "compile"
                else "its policy leaves every server out"
            )
            await eventually(lambda: shown(site, "crypto").startswith(f"no connector: {why}"))
            await eventually(lambda: first not in connectors(site), describe="the retirement")
            assert of(site, "crypto") == []
            assert site.control.connector_token("crypto") is None
            # CS-29: a revision that does not compile leaves crypto's connector down, its
            # runs' calls connector_unavailable; one with no server has its runs told so.
            assert site.control.reading("crypto") == ("down" if step == "compile" else "policy")
        else:
            await eventually(
                lambda: (
                    successor(site, "crypto", first) is not None
                    and ("bind", "crypto", revision) in found.events
                ),
                timeout=SHORT,
                describe="crypto's successor",
            )
            await eventually(lambda: first not in connectors(site), describe="the retirement")
        assert of(site, "lattice") == [lattice]


@pytest.mark.parametrize("then", ["nothing", "control restarts"])
async def test_a_replacement_that_could_not_fence_is_tried_again(site: Site, then: str) -> None:
    """A fence control answers with an error is tried at the next poll, and the next
    revision is bound, in a new sandbox, whatever control did meanwhile."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    held = manager(site, found)
    sandboxes = sandboxes_of(held)
    flaky = FlakyControl(sandboxes.control)
    sandboxes.control = cast(Any, flaky)
    async with serving(held):
        await bootstrapped(site, held)
        (first,) = of(site, "crypto")
        flaky.failures = 1
        found.policies["crypto"] += b"# a narrowing revision\n"
        revision = digest(found.policies["crypto"])
        await eventually(
            lambda: (
                (fenced := sandboxes.tried.get("crypto")) is not None and fenced.policy == revision
            )
        )
        if then == "control restarts":
            site.control.restart()
        await eventually(
            lambda: (
                ("bind", "crypto", revision) in found.events
                and of(site, "crypto") != [first]
                and connected(site, "crypto")
            ),
            timeout=SHORT,
        )


# The recovery's bound.


async def test_a_teardown_lets_the_next_bootstrap_make_a_connector_whose_recovery_gave_up(
    site: Site,
) -> None:
    """A recovery that gave up is begun anew by the operator's teardown, so the next
    bootstrap makes the connector once what failed is mended."""
    site.set_fake(providers=[SERVER])
    found = MendedWorker(two_projects(site))
    async with serving(manager(site, found)) as held:
        assert await site.ask(held, "bootstrap") is None
        await eventually(lambda: journal(site, "crypto").get("blocked") is True)
        found.mended = True
        assert await site.ask(held, "stop") is None
        assert await site.ask(held, "bootstrap") is None
        await eventually(running(site))
        await eventually(lambda: connected(site, "lattice"))
        await eventually(lambda: connected(site, "crypto"), timeout=SHORT)


async def test_a_new_revision_gets_a_try_after_the_recovery_gave_up(site: Site) -> None:
    site.set_fake(providers=[SERVER])
    found = MendedWorker(two_projects(site))
    async with serving(manager(site, found)) as held:
        assert await site.ask(held, "bootstrap") is None
        await eventually(lambda: journal(site, "crypto").get("blocked") is True)
        found.mended = True
        found.policies["crypto"] += b"# a revision that the worker binds\n"
        await eventually(lambda: connected(site, "crypto"), timeout=SHORT)


async def test_status_says_when_a_connectors_recovery_gave_up(site: Site) -> None:
    site.set_fake(providers=[SERVER])
    found = RefusingWorker(two_projects(site))
    async with serving(manager(site, found)) as held:
        assert await site.ask(held, "bootstrap") is None
        await eventually(lambda: journal(site, "crypto").get("blocked") is True)
        await site.ticks()
        said = shown(site, "crypto")
        assert said.startswith("gave up after 10 attempts: "), said
        assert "replace-connector --project crypto" in said


async def test_control_away_does_not_begin_a_failing_connectors_bound_anew(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    site.set_fake(providers=[SERVER])
    found = RefusingWorker(two_projects(site))
    held = RuntimeManager(
        site.settings(**connector_settings(site)),
        classifications=found.read,
        connector_api=found,
        poll=0.02,
        health_interval=0.05,
        steady=0.5,
        delays=(0.3,) * 6,
        gateway_backoff=(0.05, 0.2),
        gateway_interval=0.5,
        connector_poll=0.05,
        connector_drain=0.3,
    )
    recovery = sandboxes_of(held).recovery["crypto"]
    observe = recovery.observe
    paused: dict[str, float] = {}
    """The first and the latest of crypto's recovery's looks that found it paused, in a row."""

    def observed(state: str, clock: Any, steady: float) -> None:
        if state == "paused":
            paused.setdefault("since", clock.monotonic())
            paused["last"] = clock.monotonic()
        else:
            paused.clear()
        observe(state, clock, steady)

    monkeypatch.setattr(recovery, "observe", observed)

    def paused_for() -> float:
        return paused["last"] - paused["since"] if paused else 0.0

    async with serving(held):
        assert await site.ask(held, "bootstrap") is None
        await eventually(lambda: journal(site, "crypto").get("attempts", 0) >= 3)
        counted = journal(site, "crypto")["attempts"]
        await site.control.down()
        # Long enough paused that a bound begun anew would show: twice its steady minute.
        await eventually(lambda: paused_for() >= 2 * held.steady, describe="the pause")
        await site.control.up(site.tls)
        await site.ticks()
        assert journal(site, "crypto").get("attempts", 0) >= counted


async def test_the_worker_away_uses_no_attempt(site: Site) -> None:
    """A connector whose process ended while the worker is away waits for it, which uses
    none of its ten attempts, and status says why; it is attached again once the worker
    answers, never attached under inputs nothing confirmed."""
    site.set_fake(providers=[SERVER])
    found = StepWorker(two_projects(site))
    async with serving(manager(site, found)) as held:
        await bootstrapped(site, held)
        names = {project: of(site, project)[0] for project in PROJECTS}
        used = journal(site, "crypto").get("attempts", 0)
        found.away = True
        site.control.restart()  # every connector's process ends
        await eventually(lambda: shown(site, "crypto").startswith("not made: the worker answers"))
        await site.ticks()
        assert journal(site, "crypto").get("attempts", 0) == used
        found.away = False
        await eventually(lambda: connected(site, *PROJECTS), describe="the connectors again")
        assert {project: of(site, project)[0] for project in PROJECTS} == names


# Deletions and unbinds.


async def test_a_retirement_that_failed_to_delete_does_not_hold_its_claim(site: Site) -> None:
    """A replaced connector the gateway does not delete keeps its record and its claim; the
    deletion is tried again, a later replacement, its predecessor still draining, waits for
    it, saying so, and mounts the claim once the gateway confirms the sandbox gone."""
    site.set_fake(providers=[SERVER], behaviour="connector-busy")  # relays in flight
    found = worker(site)
    held = manager(site, found, drain=30.0)
    sandboxes = sandboxes_of(held)
    async with serving(held):
        await bootstrapped(site, held)
        (first,) = of(site, "crypto")
        site.set_fake(providers=[SERVER], undeletable=[first])
        found.policies["crypto"] += b"# a second revision\n"
        second = await eventually(lambda: successor(site, "crypto", first))
        await eventually(lambda: any(d.tries for d in sandboxes.deleting.values()))
        assert first in connectors(site)
        found.policies["crypto"] += b"# a third revision\n"
        await eventually(
            lambda: shown(site, "crypto").startswith("waiting for an old sandbox's deletion"),
            describe="the wait for the old sandbox",
        )
        site.set_fake(providers=[SERVER], undeletable=[])
        third = await eventually(lambda: successor(site, "crypto", first, second), timeout=SHORT)
        made = {made["name"]: mounted(made["driver_config"]) for made in created(site)}
        assert made[third] == made[first] == CLAIMS["crypto"][0]
        assert first not in connectors(site)


async def test_an_undeletable_old_sandbox_does_not_stop_its_projects_connector(site: Site) -> None:
    """At a start, the current connector, Ready and made from what is wanted, is attached
    again first; a recorded sandbox stuck deleting is tried again in the background, and
    never ends the adopt."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    first_manager = manager(site, found)
    sandboxes = sandboxes_of(first_manager)
    async with serving(first_manager):
        await bootstrapped(site, first_manager)
        (first,) = of(site, "crypto")
        site.set_fake(providers=[SERVER], undeletable=[first])
        found.policies["crypto"] += b"# a second revision\n"
        second = await eventually(
            lambda: next(
                (n for n in of(site, "crypto") if n != first and running_in(site, "crypto", n)),
                None,
            )
        )
        await eventually(lambda: any(d.tries for d in sandboxes.deleting.values()))
    sandboxes_now = site.fake()["sandboxes"]
    sandboxes_now[first]["phase"] = "Deleting"
    site.set_fake(providers=[SERVER], sandboxes=sandboxes_now, undeletable=[first])
    async with serving(manager(site, found)):
        await eventually(lambda: running_in(site, "crypto", second), timeout=SHORT)
    site.set_fake(providers=[SERVER], undeletable=[])


async def test_a_deletion_the_gateway_is_slow_to_confirm_holds_its_claim_until_it_is_gone(
    site: Site,
) -> None:
    """A gateway slow to delete and a claim slow to detach: the successor of a successor
    mounts the first claim again only once the gateway confirmed its sandbox gone and the
    volume detached."""
    site.set_fake(providers=[SERVER], delete_delay=1.0, detach_delay=0.5)
    found = worker(site)
    async with serving(manager(site, found)) as held:
        await bootstrapped(site, held)
        (first,) = of(site, "crypto")
        found.policies["crypto"] += b"# a second revision\n"
        second = await eventually(lambda: successor(site, "crypto", first))
        found.policies["crypto"] += b"# a third revision\n"
        await eventually(lambda: successor(site, "crypto", first, second), timeout=SHORT)


async def test_a_failed_unbind_of_a_replaced_connector_is_tried_again(site: Site) -> None:
    site.set_fake(providers=[SERVER])
    found = FlakyUnbindWorker(two_projects(site))
    async with serving(manager(site, found)) as held:
        await bootstrapped(site, held)
        (first,) = of(site, "crypto")
        old_id = connectors(site)[first]["id"]
        found.failures = 1
        found.policies["crypto"] += b"# a new revision\n"
        await eventually(lambda: first not in connectors(site) and connected(site, "crypto"))
        await eventually(lambda: old_id in found.unbound, timeout=SHORT)


@pytest.mark.parametrize("change", ["lattice removed", "connectors turned off"])
async def test_a_project_the_settings_no_longer_name_loses_its_connector(
    site: Site, change: str
) -> None:
    """At the next start the connector sandboxes of a project the settings no longer name,
    or of every project once connectors are off, are deleted by identity and unbound."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    async with serving(manager(site, found)) as first:
        await bootstrapped(site, first)
    ids = {sandbox["id"] for sandbox in connectors(site).values()}
    configured = connector_settings(site)["connectors"]
    changed: dict[str, Any] = (
        {"connectors": configured | {"projects": ["crypto"]}}
        if change == "lattice removed"
        else {"connectors": None}
    )
    async with serving(manager(site, found, **changed)) as second:
        await eventually(running(site))
        if change == "lattice removed":
            await eventually(lambda: of(site, "lattice") == [], describe="lattice's deletion")
        assert await site.ask(second, "stop") is None
    assert {project: of(site, project) for project in PROJECTS} == {p: [] for p in PROJECTS}
    assert ids <= set(found.unbound)


async def test_a_project_dropped_from_the_site_loses_its_connector(site: Site) -> None:
    site.set_fake(providers=[SERVER])
    found = worker(site)
    async with serving(manager(site, found)) as first:
        await bootstrapped(site, first)
    (dropped,) = of(site, "lattice")
    fewer = connector_settings(site)
    fewer["connectors"]["projects"] = ["crypto"]
    async with serving(manager(site, found, **fewer)) as second:
        await eventually(lambda: connected(site, "crypto"))
        assert await site.ask(second, "stop") is None
    assert dropped not in connectors(site)


async def test_stop_delete_leaves_no_connector_token_registered(site: Site) -> None:
    site.set_fake(providers=[SERVER])
    found = worker(site)
    async with serving(manager(site, found)) as held:
        await bootstrapped(site, held)
        assert await site.ask(held, "stop") is None
        assert {p: site.control.connector_token(p) for p in PROJECTS} == dict.fromkeys(PROJECTS)
        assert {p: site.control.reading(p) for p in PROJECTS} == dict.fromkeys(PROJECTS, "down")


# Tokens.


async def test_a_token_handed_to_a_sandbox_is_never_given_to_the_next_attach(site: Site) -> None:
    """A token control answered is marked used at once: the next request, whether an attach
    ended before its ready line or the manager stopped in between, gets another."""
    found = worker(site)
    sandboxes = ConnectorSandboxes(
        site.settings(**connector_settings(site)),
        cli=cast(Any, None),
        env={},
        control=cast(Any, IssuingControl(site.tmp_path / "control")),
        api=found,
        read=found.read,
    )
    first = await sandboxes._token("crypto", (SERVER,))
    second = await sandboxes._token("crypto", (SERVER,))
    assert first.token is not None
    assert second.token != first.token


async def test_every_exec_gets_a_token_no_earlier_exec_read(site: Site) -> None:
    site.set_fake(providers=[SERVER])
    found = worker(site)
    async with serving(manager(site, found, start_timeout=3)) as held:
        await bootstrapped(site, held)
        (name,) = of(site, "crypto")
        before = len(site.steps())
        site.set_fake(providers=[SERVER], behaviour="connector-late-ready")
        site.control.restart()

        def tokens() -> list[str]:
            return [
                step.split()[-1]
                for step in site.steps()[before:]
                if step.startswith(f"openshell connector {name} token ")
            ]

        await eventually(lambda: len(tokens()) >= 1)
        site.set_fake(providers=[SERVER], behaviour="")
        await eventually(lambda: len(tokens()) >= 2 and connected(site, *PROJECTS))
        slow, next_one = tokens()[:2]
        assert slow != next_one


# The runtime beside connectors.


async def test_turning_connectors_on_replaces_the_runtime_the_direct_path_made(
    site: Site,
) -> None:
    """A runtime sandbox the direct path made holds its provider and MCP endpoints: the
    first start with connectors replaces it, saying so, so that the runtime holds no MCP
    egress beside them."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    async with serving(site.manager(Bindings(), found.read, **direct_settings(site))) as direct:
        assert await site.ask(direct, "bootstrap") is None
    old = site.record()
    assert old is not None
    async with serving(manager(site, found)):
        await eventually(lambda: (now := site.record()) is not None and now["name"] != old["name"])
        await eventually(running(site))
        await eventually(lambda: connected(site, *PROJECTS), describe="the connectors")
        record = site.record()
        assert record is not None
        runtime = site.fake()["sandboxes"][record["name"]]
        held = {"providers": runtime.get("providers", []), "mcp": "mcp-" in runtime["policy"]}
        assert held == {"providers": [], "mcp": False}, held
        assert old["name"] not in site.fake()["sandboxes"]


# The automatic claim check.


async def test_the_claim_check_finds_a_claim_freed_before_its_sandbox_is_gone(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check releases a claim only once the gateway confirmed its sandbox gone, never
    when its deletion was asked: a deletion that drops its record whatever the gateway did
    lets the next replacement mount a claim a sandbox still holds, which the check finds."""
    original = ConnectorSandboxes._delete_record

    async def dropping(self: ConnectorSandboxes, project: str, record: Path) -> bool:
        try:
            return await original(self, project, record)
        finally:
            record.unlink(missing_ok=True)

    monkeypatch.setattr(ConnectorSandboxes, "_delete_record", dropping)
    site.set_fake(providers=[SERVER])
    found = worker(site)
    async with serving(manager(site, found)) as held:
        await bootstrapped(site, held)
        (first,) = of(site, "crypto")
        site.set_fake(providers=[SERVER], undeletable=[first])
        found.policies["crypto"] += b"# a second revision\n"
        second = await eventually(lambda: successor(site, "crypto", first))
        site.set_fake(providers=[SERVER], undeletable=[first, second])
        found.policies["crypto"] += b"# a third revision\n"

        def third() -> str | None:
            return next(
                (
                    made["name"]
                    for made in created(site)
                    if made["labels"][PROJECT_LABEL] == "crypto"
                    and made["name"] not in (first, second)
                ),
                None,
            )

        await eventually(third, timeout=SHORT, describe="the third create")
    assert {first, second} <= set(site.fake()["sandboxes"])
    assert claim_violations(site.tmp_path) != []
    # The automatic check, which would find it too, has nothing left to judge.
    (site.tmp_path / "journal").unlink()
    site.set_fake(providers=[SERVER], undeletable=[])


# What runs read while a project is fenced (CS-34).


async def test_a_replacement_waiting_for_the_gateway_leaves_its_project_down(site: Site) -> None:
    """A new revision while the gateway is away fences crypto at once, and its replacement
    waits for the gateway: meanwhile control reads crypto as a project whose connector is
    down, whose runs are offered its servers and wait for it, never as one its policy
    leaves with none; once the gateway answers, crypto's successor runs."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    async with serving(manager(site, found)) as held:
        await bootstrapped(site, held)
        (first,) = of(site, "crypto")
        site.set_fake(providers=[SERVER], behaviour="gateway-refuses")
        await eventually(lambda: site.status().get("note_kind") == "gateway_unreachable")
        token = site.control.connector_token("crypto")
        found.policies["crypto"] += b"# a new revision\n"
        await eventually(
            lambda: site.control.connector_token("crypto") != token, describe="the fence"
        )
        await site.ticks()
        assert site.control.reading("crypto") == "down"
        assert site.control.reading("lattice") == "served"
        site.set_fake(providers=[SERVER], behaviour="")
        await eventually(lambda: successor(site, "crypto", first), timeout=SHORT)
        assert site.control.reading("crypto") == "served"


async def test_a_project_blocked_at_its_adopt_is_fenced(site: Site) -> None:
    """A start that finds a record of crypto's under another ID blocks crypto, and fences
    it: a process of the previous manager's that outlived its exec (KRB-11) takes no relay
    on the token it had, until the operator settles the record."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    async with serving(manager(site, found)) as first_manager:
        await bootstrapped(site, first_manager)
    assert site.control.reading("crypto") == "served"  # the stopped manager's token stands
    stray = site.root / "connectors" / "crypto" / "records" / "abcdef012345-b.json"
    stray.write_text(json.dumps({"name": "ss-conn-0123456789", "id": "recorded-id"}))
    stray.chmod(0o600)
    now = site.fake()["sandboxes"]
    now["ss-conn-0123456789"] = {"id": "someone-else", "phase": "Ready", "image": "x", "policy": ""}
    site.set_fake(providers=[SERVER], sandboxes=now)
    async with serving(manager(site, found)):
        await eventually(
            lambda: shown(site, "crypto").startswith("blocked: "), describe="the block"
        )
        await eventually(
            lambda: site.control.reading("crypto") == "down", timeout=SHORT, describe="the fence"
        )
        await eventually(lambda: connected(site, "lattice"))
        assert site.control.reading("lattice") == "served"


async def test_a_revision_made_before_the_first_adopt_is_fenced(site: Site) -> None:
    """A start with the gateway away attaches no connector until it answers; a revision
    made meanwhile fences crypto at once, since a fence needs control and the runtime's
    record alone, so that the previous manager's connector takes no relay under the old
    one; once the gateway answers, crypto's connector is made from the new revision."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    async with serving(manager(site, found)) as first_manager:
        await bootstrapped(site, first_manager)
    (first,) = of(site, "crypto")
    site.set_fake(providers=[SERVER], behaviour="gateway-refuses")
    async with serving(manager(site, found)):
        await site.ticks()
        assert site.control.reading("crypto") == "served"  # nothing changed: kept
        found.policies["crypto"] += b"# a new revision\n"
        revision = digest(found.policies["crypto"])
        await eventually(
            lambda: site.control.reading("crypto") == "down", timeout=SHORT, describe="the fence"
        )
        assert not (site.root / "connectors" / "crypto" / "current.json").exists()
        assert site.control.reading("lattice") == "served"
        site.set_fake(providers=[SERVER], behaviour="")
        await eventually(
            lambda: (
                successor(site, "crypto", first) is not None
                and ("bind", "crypto", revision) in found.events
            ),
            timeout=SHORT,
            describe="crypto's connector of the new revision",
        )


# The operator's replacement, and sandboxes kept after their deletion's bound.


async def test_replace_connector_never_holds_the_serve_loop(site: Site) -> None:
    """``request replace-connector`` while crypto's replacement waits for an anchor claim is
    answered at once, the waiting replacement giving way, and the manager goes on looking
    at control meanwhile: the work is the project's own task."""
    site.set_fake(providers=[SERVER], behaviour="connector-busy")  # relays in flight
    found = worker(site)
    held = manager(site, found, drain=30.0)
    async with serving(held):
        await bootstrapped(site, held)
        (first,) = of(site, "crypto")
        found.policies["crypto"] += b"# a second revision\n"
        await eventually(lambda: successor(site, "crypto", first))
        found.policies["crypto"] += b"# a third revision\n"
        # Both claims mounted by connectors draining: the replacement waits, holding its lock.
        await eventually(lambda: shown(site, "crypto").startswith("waiting for an anchor claim"))
        selected = ManagerRequest(
            nonce="replacement-" + secrets.token_hex(16),
            instance=held.instance,
            action="replace-connector",
            project="crypto",
        )
        (site.root / "request.json").write_text(selected.model_dump_json(exclude_none=True))
        held.requested.set()

        def answered() -> dict[str, Any] | None:
            try:
                found = json.loads((site.root / "result.json").read_text())
            except (FileNotFoundError, ValueError):
                return None
            return found if found.get("nonce") == selected.nonce else None

        receipt = await eventually(answered, timeout=5.0, describe="the receipt")
        assert receipt.get("error") is None
        before = site.control.health_calls
        await eventually(
            lambda: site.control.health_calls >= before + 5,
            timeout=5.0,
            describe="the serve loop's next looks at control",
        )


async def test_a_replacement_the_operator_asked_for_says_why_it_stopped(site: Site) -> None:
    """The receipt only says what was started: a replacement whose fence control does not
    answer stops, said in status until the project's connector runs again, which its
    recovery makes once control answers."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    async with serving(manager(site, found)) as held:
        await bootstrapped(site, held)
        (first,) = of(site, "crypto")
        await site.control.down()
        assert await site.ask(held, "replace-connector", "crypto") is None
        await eventually(
            lambda: shown(site, "crypto").startswith("request replace-connector stopped: "),
            describe="why it stopped",
        )
        await site.control.up(site.tls)
        await eventually(lambda: successor(site, "crypto", first), timeout=SHORT)


def kept_after_its_bound(site: Site, found: Worker, drain: float = 0.3) -> RuntimeManager:
    """A manager whose deletions give up after a second, its claim wait at its default."""
    return RuntimeManager(
        site.settings(**connector_settings(site)),
        classifications=found.read,
        connector_api=found,
        poll=0.02,
        health_interval=0.05,
        delays=(0.02,) * 6,
        gateway_backoff=(0.05, 0.2),
        gateway_interval=0.5,
        connector_poll=0.05,
        connector_drain=drain,
        connector_delete_delays=(0.2,),
        connector_delete_bound=1.0,
    )


async def kept(site: Site, held: RuntimeManager, found: Worker) -> tuple[str, str]:
    """Crypto's first connector replaced and kept, its deletion given up; its second."""
    await bootstrapped(site, held)
    (first,) = of(site, "crypto")
    site.set_fake(providers=[SERVER], undeletable=[first])
    found.policies["crypto"] += b"# a second revision\n"
    second = await eventually(lambda: successor(site, "crypto", first))
    sandboxes = sandboxes_of(held)
    await eventually(
        lambda: (
            not any(deletion.project == "crypto" for deletion in sandboxes.deleting.values())
            and not sandboxes.retiring
        ),
        describe="the first's deletion given up",
    )
    assert first in connectors(site)
    return first, second


async def test_status_names_a_sandbox_whose_deletion_gave_up(site: Site) -> None:
    site.set_fake(providers=[SERVER])
    found = worker(site)
    async with serving(kept_after_its_bound(site, found)) as held:
        first, second = await kept(site, held, found)
        await site.ticks()
        said = shown(site, "crypto")
        assert said.startswith(f"running in {second}; kept {first} after its deletion's"), said
        assert "request replace-connector --project crypto" in said
    site.set_fake(providers=[SERVER], undeletable=[])


async def test_a_kept_sandbox_does_not_cost_the_next_replacement_its_claim_wait(
    site: Site,
) -> None:
    """The kept sandbox holds one claim and the running connector the other: the next
    revision retires the running one at its fence, which control's unregister closes at
    once in a quiet project, so the replacement waits only for the claim that frees with
    it: neither its whole claim wait for one that cannot, nor the predecessor's drain, nor
    a canary's look."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    async with serving(kept_after_its_bound(site, found, drain=30.0)) as held:
        first, second = await kept(site, held, found)
        found.policies["crypto"] += b"# a third revision\n"
        seen: set[str] = set()

        def third() -> str | None:
            seen.add(shown(site, "crypto"))
            return successor(site, "crypto", first, second)

        try:
            await eventually(third, timeout=15.0, describe="crypto's third connector")
        except AssertionError as exc:
            raise AssertionError(f"{exc}; status showed {sorted(seen)}") from None
    site.set_fake(providers=[SERVER], undeletable=[])


async def test_a_replacement_whose_claims_are_both_kept_stops_and_says_what_frees_them(
    site: Site,
) -> None:
    """Both of crypto's claims mounted by sandboxes kept after their deletion's bound: no
    claim can free until the operator acts, so the replacement stops at once, saying what
    to do, rather than wait its whole bound."""
    found = worker(site)
    sandboxes = ConnectorSandboxes(
        site.settings(**connector_settings(site)),
        cli=cast(Any, None),
        env={},
        control=cast(Any, None),
        api=found,
        read=found.read,
    )
    sandboxes.allowed = lambda: None
    records = private_dir(sandboxes.directory("crypto") / "records")
    for suffix in ("a", "b"):
        record = records / f"0123456789ab-{suffix}.json"
        FileOwnership(record).write(Owned(f"ss-conn-012345678{suffix}", f"id-{suffix}"))
        sandboxes.kept[record] = Kept("crypto", f"ss-conn-012345678{suffix}", "not confirmed")
    with pytest.raises(LauncherError, match="kept after their deletion's bound"):
        await asyncio.wait_for(sandboxes._idle_claim("crypto"), 5)


# Looks that find nothing can be decided now.


class NoRevisionFor(Worker):
    """The worker with no policy revision in force for the projects ``missing`` names."""

    missing: frozenset[str] = frozenset()

    async def read(self, project: str, servers: Sequence[str]) -> RuntimeClassifications:
        if project in self.missing:
            return RuntimeClassifications.model_validate(
                {
                    "project_id": project,
                    "servers": [{"server": server} for server in servers],
                    "policy": {},
                }
            )
        return await super().read(project, servers)


async def test_a_project_with_no_revision_is_not_tried_at_every_tick(
    site: Site, capsys: pytest.CaptureFixture[str]
) -> None:
    """A project named before its policy is granted (CS-27): nothing can be decided for its
    connector yet, so its recovery spends no attempt, backs off, says so once, and status
    says what it waits for; the other project's connector runs."""
    site.set_fake(providers=[SERVER])
    found = NoRevisionFor(two_projects(site))
    found.missing = frozenset({"lattice"})
    async with serving(manager(site, found)) as held:
        assert await site.ask(held, "bootstrap") is None
        await eventually(lambda: connected(site, "crypto"))
        capsys.readouterr()
        await asyncio.sleep(2.0)  # forty of the recovery's looks (a tick of 0.05 s)
        said = capsys.readouterr().out
        status = shown(site, "lattice")
    tries = said.count("automatic project lattice's connector replacement attempt")
    assert tries <= 3, f"{tries} attempt lines in 2 s; status {status!r}"
    assert "no policy revision" in status, status
    assert status.startswith("waiting: "), status
    assert said.count("project lattice's connector waits") <= 1, said


async def test_a_wait_is_backed_off_as_an_attempt_is_and_said_once(site: Site) -> None:
    """Each look that finds nothing can be decided waits longer before the next, as attempts
    do, spends none, and is said once while its reason holds; once the reason is gone the
    attempt is made, and counted."""
    said: list[str] = []
    found = NoRevisionFor(two_projects(site))
    found.missing = frozenset({"crypto"})
    sandboxes = ConnectorSandboxes(
        site.settings(**connector_settings(site)),
        cli=cast(Any, None),
        env={},
        control=cast(Any, None),
        api=found,
        read=found.read,
        delays=(1.0, 2.0, 4.0),
        say=said.append,
    )
    sandboxes.allowed = lambda: None
    sandboxes.managed = read_records(site)
    sandboxes.directory("crypto")  # as the watch makes it
    recovery = sandboxes.recovery["crypto"]
    waits: list[int] = []
    for _ in range(4):
        await sandboxes._attempt("crypto", recovery)
        waits.append(round(recovery.next_at - sandboxes.clock.monotonic()))
    assert waits == [1, 2, 4, 4]
    assert recovery.attempts == 0
    assert len([line for line in said if "crypto's connector waits" in line]) == 1
    assert sandboxes.status()["crypto"].startswith(
        "waiting: the worker names no policy revision in force for it"
    )


class UnlistedCli:
    """The gateway as the sweep meets it: a ``sandbox list`` the manager cannot read."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.listed = 0

    async def run(self, *args: str, timeout: float = 120.0) -> str:
        if args[:2] == ("sandbox", "list"):
            self.listed += 1
            return '{"items": "not the listing the sweep reads"}'
        return await self.inner.run(*args, timeout=timeout)

    async def sandbox(self, name: str) -> Any:
        return await self.inner.sandbox(name)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


async def test_a_listing_the_sweep_cannot_read_never_stops_a_connector_being_made(
    site: Site, capsys: pytest.CaptureFixture[str]
) -> None:
    """The sweep is a backstop: a ``sandbox list`` answer the manager cannot read skips it,
    said once, and every project's connector is made all the same."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    held = manager(site, found)
    unlisted = UnlistedCli(sandboxes_of(held).cli)
    sandboxes_of(held).cli = cast(Any, unlisted)
    async with serving(held):
        await bootstrapped(site, held)
        assert unlisted.listed >= len(PROJECTS)
    said = capsys.readouterr().out
    assert said.count("the sweep of unrecorded connector sandboxes is skipped") == 1, said


async def test_the_sweep_takes_only_this_managers_unrecorded_connectors(site: Site) -> None:
    """Only a sandbox of this manager's name scheme, labelled for this project and this
    deployment's claims, with an ID and no record, is taken, its labels at the top level or
    under ``metadata``; one that names the claim it mounts is recorded as holding it alone."""
    held = manager(site, worker(site))
    sandboxes = sandboxes_of(held)
    ours = claims_label(CLAIMS["crypto"])
    both = {PROJECT_LABEL: "crypto", CLAIMS_LABEL: ours}
    other = {PROJECT_LABEL: "lattice", CLAIMS_LABEL: ours}
    listed: list[dict[str, Any]] = [
        {"name": "ss-conn-0123456789", "id": "taken", "labels": both | {CLAIM_LABEL: "b"}},
        {"name": "ss-conn-0123456788", "id": "taken-too", "metadata": {"labels": both}},
        {"name": "ss-orch-0123456789", "id": "runtime", "labels": both},
        {"name": "ss-0123456789abcdef", "id": "research", "labels": both},
        {"name": "ss-conn-1111111111", "id": "other-project", "labels": other},
        {
            "name": "ss-conn-2222222222",
            "id": "other-deployment",
            "labels": {PROJECT_LABEL: "crypto", CLAIMS_LABEL: "0" * 16},
        },
        {"name": "ss-conn-3333333333", "id": "no-claims", "labels": {PROJECT_LABEL: "crypto"}},
        {"name": "ss-conn-33333333333", "id": "long-name", "labels": both},
        {"name": "SS-CONN-4444444444", "id": "upper-name", "labels": both},
        {"name": "ss-conn-5555555555", "labels": both},
        {"name": "ss-conn-6666666666", "id": "recorded", "labels": both},
    ]

    async def listing() -> list[dict[str, Any]]:
        return listed

    sandboxes._listed = listing  # type: ignore[method-assign]
    swept = await sandboxes._sweep("crypto", {"ss-conn-6666666666"})
    assert sorted(owned.id or "" for _, owned in swept) == ["taken", "taken-too"]
    records = {owned.id: record.name for record, owned in swept}
    assert records["taken"].endswith("-b.json")  # holds the claim it names alone
    assert not records["taken-too"].endswith(("-a.json", "-b.json"))  # either, unnamed


async def test_a_listing_longer_than_its_bound_is_said_once(site: Site) -> None:
    """A gateway that lists more sandboxes than the sweep reads (``MAX_LIST_PAGES``) has
    the rest left to the next adopt, which is said once, not at every adopt."""
    said: list[str] = []
    sandboxes = ConnectorSandboxes(
        site.settings(**connector_settings(site)),
        cli=cast(Any, SimpleNamespace(run=endless_pages)),
        env={},
        control=cast(Any, None),
        api=worker(site),
        read=worker(site).read,
        say=said.append,
    )
    for _ in range(2):
        entries = await sandboxes._listed()
        assert len(entries) == MAX_LIST_PAGES
    assert len([line for line in said if "the gateway lists more than" in line]) == 1


async def endless_pages(*args: str, timeout: float = 120.0) -> str:
    """A ``sandbox list`` page that always names a next one."""
    page = {"sandboxes": [{"name": "ss-0123456789abcdef", "id": "x"}], "next_page_token": "x"}
    return json.dumps(page)


async def test_a_connector_request_leaves_the_runtimes_failure_note_alone(site: Site) -> None:
    """A request about the connectors or their provider says nothing of the runtime: the
    note of an automatic action of the runtime's that failed stays until the runtime's own
    next action, or a request about the runtime, settles it."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    async with serving(manager(site, found)) as held:
        await bootstrapped(site, held)
        held._noted("action", "action_failed", "automatic action failed: synthetic")
        await site.ticks()
        assert site.status()["note"] == "automatic action failed: synthetic"
        assert await site.ask(held, "refresh-provider") is None
        await site.ticks()
        assert site.status()["note"] == "automatic action failed: synthetic"


# Creates of unknown outcome.


class SlowCreate:
    """The gateway as the manager's first connector create meets it: no answer in time,
    and the sandbox made two seconds later all the same."""

    def __init__(self, inner: Any) -> None:
        self.inner, self.done = inner, False
        self.later: list[asyncio.Future[str]] = []
        self.names: list[str] = []

    async def run(self, *args: str, timeout: float = 120.0) -> str:
        if args[:2] == ("sandbox", "create") and args[3].startswith("ss-conn-") and not self.done:
            self.done = True
            self.names.append(args[3])
            given = list(args)
            at = given.index("--policy") + 1  # the gateway has the request's policy
            copy = Path(given[at]).with_name("policy-sent-to-the-gateway.yaml")
            copy.write_bytes(Path(given[at]).read_bytes())
            given[at] = str(copy)

            async def made() -> str:
                await asyncio.sleep(2.0)
                return await self.inner.run(*given, timeout=timeout)

            self.later.append(asyncio.ensure_future(made()))
            raise OpenShellError(f"openshell sandbox create gave no answer within {timeout:g} s")
        return await self.inner.run(*args, timeout=timeout)

    async def sandbox(self, name: str) -> Any:
        return await self.inner.sandbox(name)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


def unrecorded(site: Site) -> list[str]:
    """The connector sandboxes the gateway has that no record of the manager's names."""
    texts = {path.read_text() for path in (site.root / "connectors").glob("*/records/*.json")}
    return [name for name in connectors(site) if not any(name in text for text in texts)]


async def test_a_create_of_unknown_outcome_never_leaves_an_unrecorded_sandbox(site: Site) -> None:
    """A create whose command gave no answer keeps its record, and its claim, while a
    sandbox may still come up under it: the one the gateway makes late takes its ID and is
    deleted by it, and the project's connector mounts the other claim meanwhile."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    held = manager(site, found)
    slow = SlowCreate(sandboxes_of(held).cli)
    sandboxes_of(held).cli = cast(Any, slow)
    async with serving(held):
        assert await site.ask(held, "bootstrap") is None
        await eventually(lambda: bool(slow.later) and slow.later[0].done(), timeout=SHORT)
        assert unrecorded(site) == []
        (late,) = slow.names
        await eventually(lambda: late not in connectors(site), timeout=SHORT, describe="its end")
        assert unrecorded(site) == []
        await eventually(lambda: connected(site, *PROJECTS), timeout=SHORT)


async def test_an_unrecorded_connector_sandbox_of_this_manager_is_deleted_at_the_adopt(
    site: Site,
) -> None:
    """A connector sandbox the gateway lists with this manager's name scheme and crypto's
    labels, which no record names, came up after its create's record went: the next adopt
    records it and deletes it by its ID, unbound. One with another deployment's claims
    label is left alone."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    async with serving(manager(site, found)) as first_manager:
        await bootstrapped(site, first_manager)
    ours, theirs = "ss-conn-0123456789", "ss-conn-9876543210"
    now = site.fake()["sandboxes"]
    for name, label in ((ours, claims_label(CLAIMS["crypto"])), (theirs, "0" * 16)):
        now[name] = {
            "id": f"{name}-id",
            "phase": "Ready",
            "image": "x",
            "policy": "",
            "labels": {PROJECT_LABEL: "crypto", CLAIMS_LABEL: label},
        }
    site.set_fake(providers=[SERVER], sandboxes=now)
    async with serving(manager(site, found)):
        await eventually(lambda: ours not in connectors(site), timeout=SHORT, describe="its end")
        await eventually(lambda: f"{ours}-id" in found.unbound)
        assert theirs in connectors(site)
        await eventually(lambda: connected(site, "lattice"))
    now = site.fake()["sandboxes"]
    del now[theirs]
    site.set_fake(providers=[SERVER], sandboxes=now)


# Projects no longer named.


async def test_two_passes_over_the_unnamed_records_report_only_what_the_gateway_kept(
    site: Site,
) -> None:
    """Each record's deletion has one owner: two passes at once over the records of
    projects no longer named, as the start's and a teardown's could be, delete each
    sandbox once, and report nothing kept that the gateway confirmed gone."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    held = manager(site, found)
    async with serving(held):
        await bootstrapped(site, held)
    made = sorted(connectors(site))
    root = site.root / "connectors"
    passes = await asyncio.gather(
        delete_unnamed(root, (), held.cli, found, timeout=30),
        delete_unnamed(root, (), held.cli, found, timeout=30),
    )
    assert connectors(site) == {}
    assert [deleted.blocked for deleted in passes] == [{}, {}]
    assert sorted(name for deleted in passes for name in deleted.names) == made


class RefusingUnbindWorker(Worker):
    """Refuses each unbind, as the worker refuses one of a project the manager's client
    no longer lists (``policy_denied``)."""

    async def unbind_runtime(self, sandbox_id: str) -> bool:
        raise LauncherError(
            f"the worker refused DELETE /v1/runtime-sandboxes/{sandbox_id}: policy_denied"
        )


async def test_a_dropped_projects_refused_unbind_is_said_once_and_left(
    site: Site, capsys: pytest.CaptureFixture[str]
) -> None:
    """The worker refuses every unbind of a project the settings no longer name: its
    binding, inert with its sandbox gone, is left, said once, and journals nothing that
    would keep the project's directory."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    async with serving(manager(site, found)) as first:
        await bootstrapped(site, first)
    (dropped,) = of(site, "lattice")
    fewer = connector_settings(site)
    fewer["connectors"]["projects"] = ["crypto"]
    refusing = RefusingUnbindWorker(two_projects(site))
    async with serving(manager(site, refusing, **fewer)):
        await eventually(lambda: dropped not in connectors(site), timeout=SHORT)
        await eventually(
            lambda: not (site.root / "connectors" / "lattice").exists(),
            timeout=SHORT,
            describe="lattice's records and journals gone",
        )
    said = capsys.readouterr().out
    left = "is left: the worker refuses it for a project the settings no longer name"
    assert said.count(left) == 1, said
    assert "removed at the next poll" not in said


# What the manager holds, apart for each project.


class AwayFor(Worker):
    """The worker away for the projects ``away`` names, answering the others."""

    away: frozenset[str] = frozenset()

    async def read(self, project: str, servers: Sequence[str]) -> RuntimeClassifications:
        if project in self.away:
            raise WorkerUnreachableError(
                "the worker did not answer GET /v1/runtime-classifications: timed out"
            )
        return await super().read(project, servers)


def unserved(site: Site, found: Worker) -> ConnectorSandboxes:
    """A project's connectors as the manager holds them, never served."""
    sandboxes = ConnectorSandboxes(
        site.settings(**connector_settings(site)),
        cli=cast(Any, None),
        env={},
        control=cast(Any, None),
        api=found,
        read=found.read,
    )
    sandboxes.allowed = lambda: None
    sandboxes.managed = read_records(site)
    return sandboxes


def read_records(site: Site) -> ManagedConnectors:
    """The managed connectors, as the manager's read of control gives them."""
    return ManagedConnectors.model_validate(site.control.managed)


async def test_a_wait_for_the_worker_is_noted_so_that_the_managers_alert_fires(
    site: Site, capsys: pytest.CaptureFixture[str]
) -> None:
    """CS-31: the worker stops answering the manager's calls for lattice, and lattice's
    connector waits, spending no attempt, for as long as that lasts. The manager notes it
    (``connector_waiting``, the kind the alert on its notes reads), with its project and
    why, logged as its notes are; crypto's runs on. Once the worker answers again the note
    clears. A project with no policy revision yet waits unnoted (CS-27)."""
    site.set_fake(providers=[SERVER])
    found = AwayFor(two_projects(site))
    async with serving(manager(site, found)) as held:
        assert await site.ask(held, "bootstrap") is None
        await eventually(lambda: connected(site, "crypto", "lattice"))
        capsys.readouterr()
        found.away = frozenset({"lattice"})
        await eventually(lambda: site.status().get("note_kind") == "connector_waiting", timeout=10)
        noted = site.status()
        said = capsys.readouterr().out
        assert "project lattice's connector waits: the worker" in str(noted["note"]), noted
        assert "note connector_waiting since " in said, said  # logged, for the alert
        assert connected(site, "crypto")
        found.away = frozenset()
        await eventually(lambda: site.status().get("note_kind") is None, timeout=10)
    missing = NoRevisionFor(two_projects(site))
    missing.missing = frozenset({"lattice"})
    sandboxes = unserved(site, missing)
    heard: list[tuple[str, str | None]] = []
    sandboxes.note = lambda project, why: heard.append((project, why))
    assert await sandboxes._read("lattice") is not None
    sandboxes._lasting("lattice")
    assert heard == []


async def test_one_projects_unread_inputs_never_pause_anothers_recovery(site: Site) -> None:
    """The worker not answering crypto's read pauses crypto's recovery alone: lattice's
    goes on, and status gives the worker's absence as crypto's reason alone."""
    found = AwayFor(two_projects(site))
    found.away = frozenset({"crypto"})
    sandboxes = unserved(site, found)
    assert await sandboxes._read("crypto") is None
    assert sandboxes._state("crypto") == "paused"
    assert sandboxes._state("lattice") == "down"
    shown_now = sandboxes.status()
    assert shown_now["crypto"].startswith("not made: the worker answers")
    assert shown_now["lattice"] == "not made yet"


async def test_status_says_a_connector_attached_under_an_earlier_control_is_attached_again(
    site: Site,
) -> None:
    """A connector whose process runs, attached under a control instance that has since
    restarted, is down to the recovery: status says it is attached again, not running."""
    sandboxes = unserved(site, worker(site))
    name = "ss-conn-0123456789"
    sandboxes.held["crypto"] = Held(
        cast(Any, None),
        CLAIMS["crypto"][0],
        (SERVER,),
        "{}",
        Owned(name, "sandbox-id"),
        site.root / "record.json",
        process=cast(Any, SimpleNamespace(returncode=None)),
        instance="earlier",
    )
    sandboxes.instance = lambda: "earlier"
    assert sandboxes.status()["crypto"] == f"running in {name}"
    sandboxes.instance = lambda: "later"
    assert sandboxes._state("crypto") == "down"
    assert sandboxes.status()["crypto"].startswith(f"attached again in {name} shortly")


async def test_the_connector_threads_come_with_connectors_alone_and_end_with_the_manager(
    site: Site,
) -> None:
    assert site.manager().connector_threads is None
    found = worker(site)
    held = manager(site, found)
    threads = held.connector_threads
    assert threads is not None
    async with serving(held):
        await site.ticks()
    with pytest.raises(RuntimeError):
        threads.submit(print)


async def test_a_direct_path_runtime_is_found_without_its_providers(site: Site) -> None:
    """OpenShell 0.1.10's ``sandbox get`` prints no providers: a runtime sandbox the direct
    path made is found by its project label and its MCP endpoints, its policy given as the
    authored document."""
    held = manager(site, worker(site))
    owned = Owned("ss-orch-0123456789", "sandbox-id")
    policy = {
        "network_policies": {
            f"mcp-{SERVER}": {
                "endpoints": [{"host": "mcp.example.test", "port": 443, "protocol": "mcp"}]
            },
            "sandbox-science-state-service": {
                "endpoints": [{"host": "state.example.test", "port": 443}]
            },
        }
    }
    direct: dict[str, object] = {
        "id": "sandbox-id",
        "name": owned.name,
        "phase": "Ready",
        "labels": {PROJECT_LABEL: "crypto"},
        "policy": policy,
    }
    assert held._direct_leftover(owned, direct) == "a project label, MCP endpoints"
    assert held._direct_leftover(owned, direct | {"labels": {}}) == "MCP endpoints"
    plain = {"network_policies": {"sandbox-science-state-service": {"endpoints": []}}}
    assert held._direct_leftover(owned, direct | {"labels": {}, "policy": plain}) is None


async def test_the_fake_connector_is_refused_a_token_not_current_or_held_already(
    site: Site,
) -> None:
    """The stand-in presents its token as a real connector does: a second process with the
    token a running one holds is refused, and so is one whose token control no longer
    registers, so that a manager handing a token twice, or a stale one, fails here."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    held = manager(site, found)
    async with serving(held):
        await bootstrapped(site, held)
        (name,) = of(site, "crypto")
        argv = runtime_owner.connector_argv(
            str(site.cli), name, held.settings.python, remote=REMOTE
        )

        async def presented() -> str:
            process = await asyncio.create_subprocess_exec(
                *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
            )
            output, _ = await asyncio.wait_for(process.communicate(), SHORT)
            assert process.returncode == 1
            return output.decode()

        assert "already holds the token" in await presented()
    site.control.restart()  # every project unregistered, its connector's process ended
    assert "not the project's current one" in await presented()
