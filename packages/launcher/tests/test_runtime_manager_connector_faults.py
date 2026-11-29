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
  registered, and the runtime sandbox the direct path made is replaced.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import pytest

from sandbox_science.contracts.classifications import RuntimeClassifications
from sandbox_science.launcher.config import LauncherError
from sandbox_science.launcher.runtime_manager import RuntimeManager
from sandbox_science.launcher.runtime_manager.connectors import ConnectorSandboxes
from sandbox_science.launcher.runtime_manager.control import ConnectorIssued, ControlError
from sandbox_science.launcher.sandboxes import WorkerUnreachableError
from sandbox_science.launcher.state import write_private
from sandbox_science.orchestrator.confinement.credentials import (
    CONNECTOR_JOURNAL,
    ConnectorCredentials,
    ConnectorFiles,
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
    return shown(site, project) == f"running in {name}"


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
    """Control as the manager asks it for crypto's tokens: its next ``failures`` requests,
    or its next ``token_failures`` that name servers, get a 503."""

    def __init__(self, inner: Any) -> None:
        self.inner, self.failures, self.token_failures = inner, 0, 0

    def issue_connector(self, request: str, project: str, servers: tuple[str, ...]) -> Any:
        if project == "crypto" and (self.failures or (servers and self.token_failures)):
            if self.failures:
                self.failures -= 1
            else:
                self.token_failures -= 1
            raise ControlError("control answered the connector token request with HTTP 503")
        return self.inner.issue_connector(request, project, servers)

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
        memory = directory / "memory"
        files = {
            project: ConnectorFiles(
                memory / f"connector-{project}.json",
                memory / f"connector-{project}.token",
                (SERVER, PAPERS),
            )
            for project in PROJECTS
        }
        self.issuer = ConnectorCredentials(directory / "state" / CONNECTOR_JOURNAL, files)
        self.issuer.start()

    def issue_connector(
        self, request: str, project: str, servers: tuple[str, ...]
    ) -> ConnectorIssued:
        issued = self.issuer.issue(request, project, servers)
        return ConnectorIssued(project=issued.project, token=issued.token)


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
    """A redeploy that names crypto another server, one its policy does not declare, gives
    crypto no connector rather than attaching the old one with its old servers."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    async with serving(manager(site, found)) as first:
        await bootstrapped(site, first)
    narrowed = connector_settings(site)
    narrowed["connectors"]["projects"]["crypto"] = [PAPERS]
    async with serving(manager(site, found, **narrowed)):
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


async def test_control_away_does_not_begin_a_failing_connectors_bound_anew(site: Site) -> None:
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
    async with serving(held):
        assert await site.ask(held, "bootstrap") is None
        await eventually(lambda: journal(site, "crypto").get("attempts", 0) >= 3)
        counted = journal(site, "crypto")["attempts"]
        await site.control.down()
        await asyncio.sleep(3.0)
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
    deletion is tried again, a later replacement waits for it, saying so, and mounts the
    claim once the gateway confirms the sandbox gone."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    held = manager(site, found)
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
        {
            "connectors": configured
            | {
                "projects": {"crypto": configured["projects"]["crypto"]},
                "anchor": {"claims": {"crypto": list(CLAIMS["crypto"])}},
            }
        }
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
    del fewer["connectors"]["projects"]["lattice"]
    del fewer["connectors"]["anchor"]["claims"]["lattice"]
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
    assert first in site.fake()["sandboxes"]
    assert claim_violations(site.tmp_path) != []
    # The automatic check, which would find it too, has nothing left to judge.
    (site.tmp_path / "journal").unlink()
    site.set_fake(providers=[SERVER], undeletable=[])
