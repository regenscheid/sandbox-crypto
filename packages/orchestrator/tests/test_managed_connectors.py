# SPDX-License-Identifier: MIT
"""Control follows the managed records (docs/specs/managed-connectors-and-skills.md, MC-25
to MC-27; fixture F6's control side): the connectors the records give the owners and
runs, within the deployment's projects; ``GET /managed/connectors`` for the Kubernetes
runtime manager and the host launcher, each with its own token; a run offered only the
servers the records still assign; and the approval control observes in an owner's
registration."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from pydantic import TypeAdapter, ValidationError

from sandbox_science.contracts.managed_connectors import ManagedConnectors
from sandbox_science.orchestrator.confinement.connector_access import ConnectorAccess, ManagedSource
from sandbox_science.orchestrator.confinement.connector_hub import ConnectorHub
from sandbox_science.orchestrator.confinement.server import ConnectorAccessSettings, create_app
from sandbox_science.orchestrator.control import ControlError, ControlStore
from sandbox_science.orchestrator.control.store import store_path
from sandbox_science.orchestrator.managed import (
    Actor,
    Assignment,
    Behind,
    ManagedRecords,
    Project,
    Server,
    approvals,
)
from sandbox_science.orchestrator.managed.approvals import PER_HOUR, Observations, observe
from sandbox_science.orchestrator.managed.connectors import entry, view
from sandbox_science.policy.model import McpAuth, McpServer
from sandbox_science.testing import FakeClock

from .managed_support import OPERATOR, assign, unparsed, unreadable_name
from .test_confinement_control import private
from .test_confinement_credentials import FIRST, MANAGER, configured
from .test_confinement_tls import worker_ready

ACCESS = Server(
    url="https://research-mcp.example/mcp",
    auth="headers",
    headers={"CF-Access-Client-Id": "CF_ACCESS_CLIENT_ID"},
    provider="research-access",
    about="Cryptography research servers",
    index=False,
    behind={"e-print-mcp": Behind(about="IACR ePrint", index=True)},
)
LAUNCHER = "test-secret-launcher-fence-capability-0123456789"
ADMIN = Actor(way="app", name="alice", sub="sub-alice", admin=True)


def records_of(state: Path) -> ManagedRecords:
    return ManagedRecords(ControlStore(store_path(state)))


def test_the_records_give_the_owners_each_connector_projects_servers(tmp_path: Path) -> None:
    """MC-25 to MC-27, MC-45: each connector project of the deployment with the servers
    assigned to it, each with its URL, headers and provider; a disabled server is
    unassigned from every project; one whose credential is not applied is held back with
    its reason and given to no owner; a connector project not of the deployment is left
    out; what the index says comes from the servers' purposes."""
    state = tmp_path / "state"
    assign(state, {"crypto": ("research", "papers"), "lattice": ("papers",)}, {"research": ACCESS})
    records = records_of(state)
    records.add(OPERATOR, "server", "keys", Server(auth="bearer", headers={"X-Key": "KEY"}))
    records.add(OPERATOR, "assignment", "lattice/keys", Assignment())
    records.add(OPERATOR, "server", "gone", Server())
    records.add(OPERATOR, "assignment", "lattice/gone", Assignment())
    records.disable(OPERATOR, "gone", expected=1)
    records.add(OPERATOR, "project", "elsewhere", Project())
    found = view(records.control, ("crypto", "lattice"))
    records.control.close()
    served = found.served
    assert served.projects == {"crypto": ("papers", "research"), "lattice": ("papers",)}
    assert set(served.servers) == {"papers", "research"}
    research = served.servers["research"]
    assert (research.url, research.headers, research.provider) == (
        "https://research-mcp.example/mcp",
        {"CF-Access-Client-Id": "CF_ACCESS_CLIENT_ID"},
        "research-access",
    )
    assert research.providers("research", ("other",)) == {"research-access"}
    assert served.servers["papers"].providers("papers", ("other",)) == {"ss-mcp-papers", "other"}
    assert found.assigned == {"crypto": ("papers", "research"), "lattice": ("keys", "papers")}
    assert found.held == {"keys": "awaiting_credential"}
    assert found.outside == ("elsewhere",)
    assert found.about == {
        "research": "Cryptography research servers",
        "research/e-print-mcp": "IACR ePrint",
    }
    assert found.shown == ("keys", "papers", "research/e-print-mcp")
    assert served.revision > 0
    # The answer the owners read checks as theirs.
    assert ManagedConnectors.model_validate_json(served.model_dump_json()) == served


def test_the_policy_entry_a_server_needs_names_its_provider(tmp_path: Path) -> None:
    """MC-16 and MC-32: the entry for each auth mode, its headers bound to the server's
    provider, ``classification: accepted``, so that the project's accepted revision alone
    classifies it, and no tool rule, which stays the operator's. It is an entry the policy
    takes."""
    assert entry("research", ACCESS) == {
        "url": "https://research-mcp.example/mcp",
        "revision": "2025-11-25",
        "auth": {
            "mode": "headers",
            "headers": {"CF-Access-Client-Id": "${provider:research-access.CF_ACCESS_CLIENT_ID}"},
        },
        "classification": "accepted",
    }
    assert McpServer.model_validate(entry("research", ACCESS)).classification == "accepted"
    keyed = entry("keys", Server(auth="bearer", headers={"Authorization": "KEY"}))
    assert keyed["auth"] == {
        "mode": "bearer",
        "provider": "ss-mcp-keys",
        "header": "Authorization",
        "key": "KEY",
    }
    assert entry("signed", Server(auth="oauth"))["auth"] == {
        "mode": "oauth",
        "registration": "dcr",
        "refresh": "gateway",
        "provider": "ss-mcp-signed",
    }


def test_a_read_that_fails_keeps_the_last_one_and_before_any_gives_none(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A read of the records that fails changes nothing a run sees: the last read stands.
    Before the first good read there is none, never an empty set, which the owners would
    follow by retiring every connector."""
    state = tmp_path / "state"
    assign(state, {"crypto": ("papers",)})
    good = store_path(state).read_bytes()
    store_path(state).write_bytes(b"not a database")
    clock = FakeClock()
    control = ControlStore(store_path(state))
    source = ManagedSource(control, ("crypto",), clock=clock)
    assert source() is None
    control.close()
    store_path(state).write_bytes(good)
    control = ControlStore(store_path(state))
    source = ManagedSource(control, ("crypto",), clock=clock)
    found = source()
    assert found is not None
    assert found.served.projects == {"crypto": ("papers",)}
    control.close()
    store_path(state).write_bytes(b"not a database")
    clock.advance(5)
    caplog.set_level(logging.ERROR)
    again = source()
    assert again is not None
    assert again.served.projects == {"crypto": ("papers",)}
    assert any("the last read stands" in r.getMessage() for r in caplog.records)


def test_a_record_that_no_longer_reads_is_held_back_alone(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Re-check of M2, N1: one stored server that no longer reads as one (a key the policy
    could not take, as M1's checks let in) is held back alone, said at error with its kind
    and name, and ``invalid_record`` where it is assigned; every other server stays served.
    A server whose name its kind no longer takes is held back the same way."""
    state = tmp_path / "state"
    research = Server(
        auth="headers",
        headers={"CF-Access-Client-Id": "CF_ACCESS_CLIENT_ID"},
        provider="research-access",  # its credential the operator's, external
    )
    assign(state, {"crypto": ("research", "papers")}, {"research": research})
    unparsed(
        state,
        "server",
        "research",
        json.dumps({"auth": "headers", "headers": {"CF-Access-Client-Id": "cf_id"}}),
    )
    long = unreadable_name(state, "crypto")
    control = ControlStore(store_path(state))
    caplog.set_level(logging.ERROR)
    source = ManagedSource(control, ("crypto",), clock=FakeClock())
    found = source()
    assert found is not None
    assert found.served.projects == {"crypto": ("papers",)}
    assert found.assigned == {"crypto": tuple(sorted((long, "papers", "research")))}
    assert found.held == {"research": "invalid_record", long: "invalid_record"}
    assert set(found.invalid) == {
        "server research",
        f"server {long}",
        f"assignment crypto/{long}",  # its name its kind no longer takes either
    }
    (said,) = [r for r in caplog.records if "no longer read as their kind" in r.getMessage()]
    assert "server research" in said.getMessage()
    control.close()


async def test_until_control_reads_the_records_it_gives_nothing_of_them(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    """Review of M2, finding 2: while control has not read the records since its start,
    both routes the owners read answer 503, never an empty set; the manager's token issue
    and the status answer 503 too; and a run is offered no connector, told why."""
    port, listen = unused_tcp_port_factory(), unused_tcp_port_factory()
    state = tmp_path / "state"
    assign(state, {"crypto": ("research",)}, {"research": ACCESS})
    fence = private(tmp_path / "fence.sha256", hashlib.sha256(LAUNCHER.encode()).hexdigest())
    check = private(tmp_path / "check.sha256", hashlib.sha256(LAUNCHER.encode()).hexdigest())
    worker = web.Application()
    worker.router.add_get("/v1/ready", worker_ready)
    async with TestServer(worker) as backend:
        settings = configured(
            tmp_path,
            str(backend.make_url("")),
            port,
            projects=("crypto",),
            check_token_sha256_file=check,
            connectors=ConnectorAccessSettings(
                listen=f"127.0.0.1:{listen}", directory=tmp_path / "memory", issued=True
            ),
        )
        app = create_app(settings)
        async with TestServer(app) as control, aiohttp.ClientSession() as http:
            store_path(state).write_bytes(b"not a database")  # before control's first read
            manager = {"Authorization": "Bearer " + MANAGER}
            async with http.get(
                f"http://127.0.0.1:{port}/managed/connectors", headers=manager
            ) as refused:
                assert refused.status == 503
            issue = {"request": FIRST, "project": "crypto", "servers": ["research"]}
            async with http.post(
                f"http://127.0.0.1:{port}/connectors/credentials", json=issue, headers=manager
            ) as refused:
                assert refused.status == 503
            status = str(control.make_url("/mcp-status"))
            async with http.get(status, headers={"Authorization": "Bearer " + LAUNCHER}) as no:
                assert no.status == 503
    host = configured(
        tmp_path,
        "http://127.0.0.1:9",
        unused_tcp_port_factory(),
        projects=("crypto",),
        manager_token_sha256_file=None,
        fence_token_sha256_file=fence,
        connectors=ConnectorAccessSettings(
            listen=f"127.0.0.1:{unused_tcp_port_factory()}", directory=tmp_path / "connectors"
        ),
    )
    async with TestServer(create_app(host)) as control, aiohttp.ClientSession() as http:
        own = str(control.make_url("/managed/connectors"))
        async with http.get(own, headers={"Authorization": "Bearer " + LAUNCHER}) as refused:
            assert refused.status == 503
    path = tmp_path / "crypto.json"
    path.write_text(json.dumps({"token_sha256": "0" * 64, "servers": ["research"]}))
    path.chmod(0o600)
    access = ConnectorAccess(
        cast(Any, None), ConnectorHub({"crypto": path}, image_revision="r"), lambda: None
    )
    assert (access.offer("crypto"), access.servers, access.about) == (None, (), {})
    assert access.withheld("crypto") == {"offered": False, "reason": "records_unread"}
    assert "not read the managed records" in access.why("crypto")


def test_a_run_is_offered_only_what_the_records_still_assign(tmp_path: Path) -> None:
    """MC-26: a registration the owner has not replaced yet names a server the records no
    longer assign: no run is offered it; a project the records no longer make a connector
    project is offered none, whatever its registration says."""
    state = tmp_path / "state"
    assign(state, {"crypto": ("papers", "web")})
    path = tmp_path / "crypto.json"
    path.write_text(json.dumps({"token_sha256": "0" * 64, "servers": ["papers", "web"]}))
    path.chmod(0o600)
    hub = ConnectorHub({"crypto": path}, image_revision="r")
    clock = FakeClock()
    control = ControlStore(store_path(state))
    access = ConnectorAccess(
        cast(Any, None), hub, ManagedSource(control, ("crypto",), fresh=1, clock=clock)
    )
    assert access.served("crypto") == ("papers", "web")
    records = ManagedRecords(control)
    records.remove(OPERATOR, "assignment", "crypto/web", expected=1)
    clock.advance(2)
    assert access.served("crypto") == ("papers",)
    records.remove(OPERATOR, "project", "crypto", expected=1)
    clock.advance(2)
    assert access.served("crypto") is None
    assert access.withheld("crypto") == {"offered": False, "reason": "not_configured"}
    control.close()


SERVERS = ("closed", "docs", "papers", "web", "wiki")


def observed_hub(path: Path, control: ControlStore) -> ConnectorHub:
    """Control's hub over ``path``, recording what it reads in ``control`` as it reads it."""
    observations = Observations(control)
    return ConnectorHub({"crypto": path}, image_revision="r", observed=observations.record)


def test_control_observes_an_approval_in_the_owners_registration(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """F6's control side and MC-43: a server the owner left out awaiting its policy or the
    ceiling, held in a later registration under another policy revision, is recorded as an
    event ``approved`` of the way ``owner``, with the revisions, once, and said in a line
    of its own kind; the wait before it as an event ``awaiting``. One served once a slot
    freed, or left out by its rules, is no approval of the operator's: no event, nothing
    said. Neither is a change of a record: no ``managed change:`` line, and the records'
    revision the owners follow does not move."""
    state = tmp_path / "state"
    assign(state, {"crypto": SERVERS})
    control = ControlStore(store_path(state))
    records = ManagedRecords(control)
    path = tmp_path / "crypto.json"
    hub = observed_hub(path, control)

    def registered(found: dict[str, object]) -> None:
        path.write_text(json.dumps({"token_sha256": "0" * 64, **found}))
        path.chmod(0o600)

    before = view(control, ("crypto",)).served.revision
    first = "sha256:" + "1" * 64
    left = {
        "web": "awaiting_policy",
        "wiki": "awaiting_ceiling",
        "docs": "awaiting_slot",
        "closed": "not_in_policy",
    }
    registered({"servers": ["papers"], "left_out": left, "policy": first})
    caplog.set_level(logging.INFO)
    assert hub.registration("crypto") is not None
    revision = "sha256:" + "2" * 64
    registered({"servers": list(SERVERS), "policy": revision})
    for _ in range(3):
        hub.registration("crypto")
    approved = {"policy": revision, "since": first, "held": "served"}
    assert observations(records) == [
        ("awaiting", "crypto/web", {"reason": "awaiting_policy", "policy": first}),
        ("awaiting", "crypto/wiki", {"reason": "awaiting_ceiling", "policy": first}),
        ("approved", "crypto/web", {"before": "awaiting_policy", **approved}),
        ("approved", "crypto/wiki", {"before": "awaiting_ceiling", **approved}),
    ]
    (event,) = [e for e in records.events(name="crypto/web") if e.operation == "approved"]
    assert (event.actor.way, event.actor.name, event.before, event.after) == (
        "owner",
        "control",
        1,
        1,
    )
    lines = [r.getMessage() for r in caplog.records if "observed" in r.getMessage()]
    assert lines == [
        f"managed approval observed: crypto/{server} served under the policy revision "
        f"{revision}, {why} before"
        for server, why in (("web", "awaiting_policy"), ("wiki", "awaiting_ceiling"))
    ]
    assert not any(r.getMessage().startswith("managed change:") for r in caplog.records)
    assert view(control, ("crypto",)).served.revision == before
    control.close()


def observations(records: ManagedRecords) -> list[tuple[str, str, dict[str, object]]]:
    """Control's observations of the owners' registrations, oldest first."""
    return [
        (e.operation, e.name, e.detail)
        for e in reversed(records.events(kind="assignment", limit=1000))
        if e.actor.way == "owner"
    ]


X, Y = "sha256:" + "a" * 64, "sha256:" + "b" * 64


def test_only_the_operators_change_ends_a_wait_as_an_approval(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Review M-1: a server held after awaiting its policy is an approval only under
    another policy revision than the one it last awaited under; under the same one, an
    admin's change of its record ended the wait (its URL or headers made those the policy
    names, or the server or its assignment made again), which is recorded ``held`` and
    said nowhere as an approval. A new policy revision under which it still waits is a new
    ``awaiting``, so a later record change is not taken for that revision's approval. A
    server held after awaiting the ceiling was approved, since no record moves it past the
    ceiling; and one approved into listings only is said held for listings, not served."""
    state = tmp_path / "state"
    assign(state, {"crypto": ("docs", "papers", "web", "wiki")})
    control = ControlStore(store_path(state))
    records = ManagedRecords(control)
    caplog.set_level(logging.INFO)
    observe(control, "crypto", (), {"web": "awaiting_policy"}, X)
    observe(control, "crypto", ("web",), {"web": "awaiting_classification"}, X)  # a record
    observe(control, "crypto", (), {"web": "awaiting_policy"}, X)
    observe(control, "crypto", (), {"web": "awaiting_policy"}, Y)  # another, still waiting
    observe(control, "crypto", ("web",), {}, Y)  # a record again, under Y
    held = {"since": X, "policy": X, "held": "listed"}
    assert observations(records) == [
        ("awaiting", "crypto/web", {"reason": "awaiting_policy", "policy": X}),
        ("held", "crypto/web", {"before": "awaiting_policy", **held}),
        ("awaiting", "crypto/web", {"reason": "awaiting_policy", "policy": X}),
        ("awaiting", "crypto/web", {"reason": "awaiting_policy", "policy": Y}),
        ("held", "crypto/web", {"before": "awaiting_policy", "since": Y, "policy": Y,
                                "held": "served"}),
    ]  # fmt: skip
    assert not [r for r in caplog.records if "approval observed" in r.getMessage()]
    # A wait the assignment's removal and making again ended is no approval either.
    observe(control, "crypto", (), {"docs": "awaiting_policy"}, Y)
    records.remove(OPERATOR, "assignment", "crypto/docs", expected=1)
    records.add(OPERATOR, "assignment", "crypto/docs", Assignment(), expected=2)
    observe(control, "crypto", ("docs",), {}, Y)
    assert [operation for operation, *_ in observations(records)[-2:]] == ["awaiting", "held"]
    # The operator's revision, and the ceiling.
    observe(control, "crypto", (), {"papers": "awaiting_policy", "wiki": "awaiting_ceiling"}, Y)
    found = observe(control, "crypto", ("papers", "wiki"), {"papers": "awaiting_classification"}, X)
    assert [(a.server, a.before, a.held) for a in found] == [
        ("papers", "awaiting_policy", "listed"),
        ("wiki", "awaiting_ceiling", "served"),
    ]
    said = [r.getMessage() for r in caplog.records if "approval observed" in r.getMessage()]
    assert said == [
        f"managed approval observed: crypto/papers held for listings only under the policy "
        f"revision {X}, awaiting_policy before",
        f"managed approval observed: crypto/wiki served under the policy revision {X}, "
        "awaiting_ceiling before",
    ]
    control.close()


def test_an_approval_is_recorded_once_across_polls_and_restarts(tmp_path: Path) -> None:
    """MC-43: control writes an observation once per change of what it sees, whatever its
    polls and restarts: a restarted control reading the same registration again writes
    nothing; an approval made while control was down is recorded at its first read; and a
    server approved into awaiting its classification, which its connector holds for
    listings only (MC-31), is an approval of the operator's, while its later acceptance by
    an admin is not (the worker records that): it is ``served``, ending listings only."""
    state = tmp_path / "state"
    assign(state, {"crypto": SERVERS})
    path = tmp_path / "crypto.json"

    def registered(found: dict[str, object]) -> None:
        path.write_text(json.dumps(found))
        path.chmod(0o600)

    def restarted() -> tuple[ControlStore, ConnectorHub]:
        control = ControlStore(store_path(state))
        return control, observed_hub(path, control)

    def observed(control: ControlStore) -> list[str]:
        return [
            f"{operation} {name}" for operation, name, _ in observations(ManagedRecords(control))
        ]

    token = {"token_sha256": "0" * 64}
    waiting = {"web": "awaiting_policy"}
    registered({**token, "servers": ["papers"], "left_out": waiting, "policy": X})
    control, hub = restarted()
    hub.registration("crypto")
    control.close()
    control, hub = restarted()  # the same registration, read again after a restart
    for _ in range(3):
        hub.registration("crypto")
    assert observed(control) == ["awaiting crypto/web"]
    control.close()
    # Approved into listings only, by a revision stored while control was down.
    listed = {"web": "awaiting_classification"}
    registered({**token, "servers": ["papers", "web"], "left_out": listed, "policy": Y})
    control, hub = restarted()
    hub.registration("crypto")
    assert observed(control) == ["awaiting crypto/web", "approved crypto/web"]
    # An admin's acceptance serves it: no approval of the operator's.
    registered({**token, "servers": ["papers", "web"], "policy": Y})
    hub.registration("crypto")
    control.close()
    control, hub = restarted()
    hub.registration("crypto")
    assert observed(control) == ["awaiting crypto/web", "approved crypto/web", "served crypto/web"]
    control.close()


def test_an_observation_is_no_operation_and_is_recorded_off_the_loop(tmp_path: Path) -> None:
    """The way ``owner`` is control's observations' alone: no operation, from the app, the
    CLI or a file, may be made as it. ``Observations`` records each registration it is
    given on a thread of its own, in order, and has recorded every one once closed; one
    given after, as control stops, is not recorded and raises nothing."""
    state = tmp_path / "state"
    assign(state, {"crypto": ("web",)})
    control = ControlStore(store_path(state))
    records = ManagedRecords(control)
    owner = Actor(way="owner", name="control")
    with pytest.raises(ControlError, match="observation of an owner's") as refused:
        records.add(owner, "server", "other", Server())
    assert refused.value.kind == "policy_denied"
    observations = Observations(control)
    observations("crypto", (), {"web": "awaiting_ceiling"}, None)
    observations("crypto", ("web",), {}, "sha256:" + "3" * 64)
    observations.close()
    assert [e.operation for e in records.events(name="crypto/web")][:2] == ["approved", "awaiting"]
    observations("crypto", (), {"web": "awaiting_policy"}, None)  # stopping: not recorded
    control.close()


def test_an_approval_whose_event_cannot_be_written_is_said_all_the_same(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review note 2: a store that refuses the observations' events, as one made at version
    100 before the way ``owner`` was admitted does, loses the events, not the approvals'
    lines: the one whose event failed is said, control says it keeps the rest in memory
    until it restarts, and an approval it then sees is said from there, as M2 said it, but
    for a wait a record change may have ended (round 2, low 1)."""
    state = tmp_path / "state"
    assign(state, {"crypto": ("web", "wiki")})
    control = ControlStore(store_path(state))
    observe(control, "crypto", (), {"web": "awaiting_ceiling"}, X)

    def refused(*args: object, **kwargs: object) -> None:
        raise sqlite3.IntegrityError("CHECK constraint failed: way IN (...)")

    monkeypatch.setattr(approvals, "event", refused)
    caplog.set_level(logging.INFO)
    observations = Observations(control)
    assert observations.record("crypto", ("web",), {}, Y) == []
    observations.record("crypto", ("web",), {"wiki": "awaiting_policy"}, Y)
    (approved,) = observations.record("crypto", ("web", "wiki"), {}, X)
    assert (approved.server, approved.before) == ("wiki", "awaiting_policy")
    messages = [r.getMessage() for r in caplog.records]
    said = [message for message in messages if "approval observed" in message]
    assert said == [
        f"managed approval observed: crypto/web served under the policy revision {Y}, "
        "awaiting_ceiling before",
        f"managed approval observed: crypto/wiki served under the policy revision {X}, "
        "awaiting_policy before",
    ]
    assert any("kept in memory until control restarts" in message for message in messages)
    assert [o for o, name, _ in observations_of(control) if name == "crypto/wiki"] == []
    # From memory as from the store: a wait a record change may have ended is no approval.
    observations.record("crypto", ("web",), {"wiki": "awaiting_policy"}, X)
    ManagedRecords(control).change(ADMIN, "server", "wiki", Server(about="Wiki"), expected=1)
    assert observations.record("crypto", ("web", "wiki"), {}, Y) == []
    control.close()


def observations_of(control: ControlStore) -> list[tuple[str, str, dict[str, object]]]:
    return observations(ManagedRecords(control))


def test_observations_of_a_flapping_registration_pause_for_an_hour(tmp_path: Path) -> None:
    """Review note 3: an owner whose registrations flap writes at most ``PER_HOUR``
    observations of one assignment an hour, the last ``paused`` with the state it saw;
    after the hour they go on. A pause that saw the server held ends no wait: the approval
    after it ends the wait seen after the hour. Another assignment is not held back."""
    state = tmp_path / "state"
    assign(state, {"crypto": ("web", "wiki")})
    control = ControlStore(store_path(state))
    records = ManagedRecords(control)
    for flip in range(PER_HOUR + 4):
        if flip % 2:
            observe(control, "crypto", ("web",), {"web": "awaiting_classification"}, X)
        else:
            observe(control, "crypto", ("web",), {}, X)
    web = [o for o, name, _ in observations(records) if name == "crypto/web"]
    assert len(web) == PER_HOUR
    assert web[-1] == "paused"
    observe(control, "crypto", (), {"wiki": "awaiting_policy"}, X)
    assert observations(records)[-1][:2] == ("awaiting", "crypto/wiki")
    later = FakeClock(datetime.now(UTC) + timedelta(hours=2))
    observe(control, "crypto", (), {"web": "awaiting_policy"}, X, clock=later)
    observe(control, "crypto", ("web",), {}, Y, clock=later)
    assert [o for o, name, _ in observations(records) if name == "crypto/web"][-2:] == [
        "awaiting",
        "approved",
    ]
    control.close()


def test_a_wait_a_record_change_may_have_ended_is_no_approval(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Review round 2, low 1: a server whose record or assignment changed after the wait
    compared, by anyone but control, is ``held`` when next held, under whatever policy
    revision: hidden while the operator makes an unrelated revision, then made to match the
    policy and assigned again; or changed within one poll of a new revision; or waiting on
    the ceiling. Another server's record, or another assignment, is not this server's."""
    state = tmp_path / "state"
    assign(state, {"crypto": ("docs", "papers", "web", "wiki")})
    control = ControlStore(store_path(state))
    records = ManagedRecords(control)
    caplog.set_level(logging.INFO)
    waiting = {"web": "awaiting_policy", "wiki": "awaiting_policy", "papers": "awaiting_policy"}
    observe(control, "crypto", (), {**waiting, "docs": "awaiting_ceiling"}, X)
    # web: hidden across the operator's unrelated revision Y, then fixed and assigned again.
    records.remove(ADMIN, "assignment", "crypto/web", expected=1)
    observe(control, "crypto", (), {}, Y)  # the owner's registration under Y names no wait
    url = "https://web.example.invalid/mcp"
    records.change(ADMIN, "server", "web", Server(url=url), expected=1)
    records.add(ADMIN, "assignment", "crypto/web", Assignment(), expected=2)
    # wiki and docs: their records changed within the poll that brings Y; papers is the
    # operator's alone, though another server's record and assignment changed.
    records.change(ADMIN, "server", "wiki", Server(about="Wiki"), expected=1)
    records.change(ADMIN, "server", "docs", Server(about="Docs"), expected=1)
    found = observe(control, "crypto", ("docs", "papers", "web", "wiki"), {}, Y)
    assert [(a.server, a.before) for a in found] == [("papers", "awaiting_policy")]
    last = {name: (o, d) for o, name, d in observations(records)}
    assert last["crypto/web"] == (
        "held", {"before": "awaiting_policy", "since": X, "policy": Y, "held": "served"}
    )  # fmt: skip
    assert last["crypto/wiki"][0] == last["crypto/docs"][0] == "held"
    assert last["crypto/papers"][0] == "approved"
    said = [r.getMessage() for r in caplog.records if "approval observed" in r.getMessage()]
    assert said == [
        f"managed approval observed: crypto/papers served under the policy revision {Y}, "
        "awaiting_policy before"
    ]
    control.close()


def test_a_pause_that_saw_a_wait_loses_no_approval(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Review round 2, low 2: a pause that saw the server waiting is that wait, which the
    operator's approval ends as an ``awaiting`` would, written and said though the hour has
    not passed; a record change after the pause makes it ``held`` as after an ``awaiting``,
    which waits for the hour. No second approval is written within the pause, since no
    wait is."""
    state = tmp_path / "state"
    assign(state, {"crypto": ("web", "wiki")})
    control = ControlStore(store_path(state))
    records = ManagedRecords(control)
    listed = {"web": "awaiting_classification", "wiki": "awaiting_classification"}
    for flip in range(PER_HOUR):
        if flip % 2:
            observe(control, "crypto", (), {"web": "awaiting_policy", "wiki": "awaiting_policy"}, X)
        else:
            observe(control, "crypto", ("web", "wiki"), listed, X)
    paused = ("paused", {"state": "awaiting_policy", "policy": X})
    last = {name: (o, d) for o, name, d in observations(records)}
    assert last["crypto/web"] == last["crypto/wiki"] == paused
    records.change(ADMIN, "server", "wiki", Server(about="Wiki"), expected=1)
    caplog.set_level(logging.INFO)
    found = observe(control, "crypto", ("web", "wiki"), listed, Y)
    assert [(a.server, a.before, a.held) for a in found] == [("web", "awaiting_policy", "listed")]
    last = {name: (o, d) for o, name, d in observations(records)}
    assert last["crypto/web"] == (
        "approved", {"before": "awaiting_policy", "since": X, "policy": Y, "held": "listed"}
    )  # fmt: skip
    assert last["crypto/wiki"] == paused  # held, written once the hour has passed
    # The rest of the hour: no wait is written, so no approval either.
    observe(control, "crypto", (), {"web": "awaiting_policy"}, Y)
    assert observe(control, "crypto", ("web",), {}, "sha256:" + "c" * 64) == []
    assert len([n for _, n, _ in observations(records) if n == "crypto/web"]) == PER_HOUR + 1
    said = [r.getMessage() for r in caplog.records if "approval observed" in r.getMessage()]
    assert said == [
        f"managed approval observed: crypto/web held for listings only under the policy "
        f"revision {Y}, awaiting_policy before"
    ]
    later = FakeClock(datetime.now(UTC) + timedelta(hours=2))
    assert observe(control, "crypto", ("web", "wiki"), listed, Y, clock=later) == []
    assert [o for o, n, _ in observations(records) if n == "crypto/wiki"][-1] == "held"
    control.close()


def test_no_run_is_offered_a_listed_server_while_its_registration_is_missing(
    tmp_path: Path,
) -> None:
    """Review M-2 (MC-31, CS-34): while its project's registration is missing, as while
    its owner replaces its connector or after control restarts, a run is offered the
    servers the records assign, but none the project's last registration held for listings
    only: as the hub read it, or, after a restart, as control's observations of it say.
    Never registered, a server is offered as before (the hub refuses its relays if it then
    turns out held so); once served, it is offered in that window again."""
    state = tmp_path / "state"
    assign(state, {"crypto": ("papers", "web")})
    control = ControlStore(store_path(state))
    path = tmp_path / "crypto.json"

    def access(hub: ConnectorHub) -> ConnectorAccess:
        return ConnectorAccess(cast(Any, None), hub, ManagedSource(control, ("crypto",)))

    def registered(found: dict[str, object]) -> None:
        path.write_text(json.dumps({"token_sha256": "0" * 64, **found}))
        path.chmod(0o600)

    observations = Observations(control)
    hub = ConnectorHub({"crypto": path}, image_revision="r", observed=observations.record)
    assert access(hub).served("crypto") == ("papers", "web")
    registered({"servers": ["papers", "web"], "left_out": {"web": "awaiting_classification"}})
    assert access(hub).served("crypto") == ("papers",)
    path.unlink()  # the owner replacing its connector
    assert access(hub).served("crypto") == ("papers",)
    restarted = ConnectorHub({"crypto": path}, image_revision="r")
    assert access(restarted).served("crypto") == ("papers",)
    registered({"servers": ["web"], "left_out": {"web": "awaiting_classification"}})
    hub.registration("crypto")
    path.unlink()
    alone = access(ConnectorHub({"crypto": path}, image_revision="r"))
    records = ManagedRecords(control)
    records.remove(OPERATOR, "assignment", "crypto/papers", expected=1)
    assert alone.served("crypto") is None
    assert alone.withheld("crypto") == {"offered": False, "reason": "awaiting_classification"}
    registered({"servers": ["web"]})  # an admin's acceptance served it
    hub.registration("crypto")
    path.unlink()
    assert access(ConnectorHub({"crypto": path}, image_revision="r")).served("crypto") == ("web",)
    control.close()


async def test_the_owners_read_the_managed_connectors_each_with_its_own_token(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    """MC-25: the Kubernetes runtime manager reads ``GET /managed/connectors`` on control's
    manager listener with its token, the host launcher on control's own listener with its
    fence token; anything else is 404, and the answer holds no value of a credential."""
    port, listen = unused_tcp_port_factory(), unused_tcp_port_factory()
    assign(tmp_path / "state", {"crypto": ("research",)}, {"research": ACCESS})
    worker = web.Application()
    worker.router.add_get("/v1/ready", worker_ready)
    async with TestServer(worker) as backend:
        settings = configured(
            tmp_path,
            str(backend.make_url("")),
            port,
            projects=("crypto", "lattice"),
            connectors=ConnectorAccessSettings(
                listen=f"127.0.0.1:{listen}", directory=tmp_path / "memory", issued=True
            ),
        )
        async with TestServer(create_app(settings)) as control, aiohttp.ClientSession() as http:
            manager = f"http://127.0.0.1:{port}/managed/connectors"
            for token in (None, "test-secret-wrong", LAUNCHER):
                headers = {"Authorization": f"Bearer {token}"} if token else {}
                async with http.get(manager, headers=headers) as refused:
                    assert refused.status == 404
            async with http.get(manager, headers={"Authorization": "Bearer " + MANAGER}) as ok:
                assert ok.status == 200
                found = ManagedConnectors.model_validate(await ok.json())
            assert found.projects == {"crypto": ("research",)}
            assert found.servers["research"].provider == "research-access"
            # Control's own listener has the route for the host launcher's fence token only,
            # which this deployment does not have.
            own = str(control.make_url("/managed/connectors"))
            async with http.get(own, headers={"Authorization": "Bearer " + MANAGER}) as none:
                assert none.status == 404
            # The manager's issue names only servers the records assign to the project.
            issue = {"request": FIRST, "project": "lattice", "servers": ["research"]}
            async with http.post(
                f"http://127.0.0.1:{port}/connectors/credentials",
                json=issue,
                headers={"Authorization": "Bearer " + MANAGER},
            ) as refused:
                assert refused.status == 400
    fence = private(tmp_path / "fence.sha256", hashlib.sha256(LAUNCHER.encode()).hexdigest())
    host = configured(
        tmp_path,
        "http://127.0.0.1:9",
        unused_tcp_port_factory(),
        projects=("crypto",),
        manager_token_sha256_file=None,
        fence_token_sha256_file=fence,
        connectors=ConnectorAccessSettings(
            listen=f"127.0.0.1:{unused_tcp_port_factory()}", directory=tmp_path / "connectors"
        ),
    )
    async with TestServer(create_app(host)) as control, aiohttp.ClientSession() as http:
        own = str(control.make_url("/managed/connectors"))
        async with http.get(own, headers={"Authorization": "Bearer " + MANAGER}) as refused:
            assert refused.status == 404
        async with http.get(own, headers={"Authorization": "Bearer " + LAUNCHER}) as ok:
            assert ok.status == 200
            assert ManagedConnectors.model_validate(await ok.json()).projects == {
                "crypto": ("research",)
            }
            assert "test-secret" not in await ok.text()


def test_a_record_whose_approval_the_policy_could_not_take_is_refused(tmp_path: Path) -> None:
    """Review of M2, L5 (MC-16): the records take a server's name, its credential headers
    and its provider keys only as the policy does, so that the entry an approval needs is
    always one the policy takes: a name past 56 characters (``ss-mcp-<name>``), a
    lowercase or ``_``-led key, a header with ``_`` or ``.``, are refused when written."""
    records = records_of(tmp_path / "state")
    longest = "a" * 56
    records.add(OPERATOR, "server", longest, Server())
    with pytest.raises(ControlError) as refused:
        records.add(OPERATOR, "server", "a" * 57, Server())
    assert refused.value.kind == "invalid_request"
    for headers in ({"X-Api-Key": "api_key"}, {"X-Api-Key": "_KEY"}, {"X_Api_Key": "KEY"},
                    {"X.Api.Key": "KEY"}):  # fmt: skip
        with pytest.raises(ValidationError):
            Server(auth="headers", headers=headers)
    auth: TypeAdapter[McpAuth] = TypeAdapter(McpAuth)
    for server in (
        Server(auth="headers", headers={"X-Api-Key": "API_KEY"}),
        Server(auth="bearer", headers={"Authorization": "TOKEN"}),
        Server(auth="oauth"),
        Server(),
    ):
        auth.validate_python(entry(longest, server)["auth"])
    records.control.close()


def test_the_status_says_which_assigned_server_no_longer_reads_and_which_provider_waits(
    tmp_path: Path,
) -> None:
    """Re-check of M2, N1 and L-c: control's status says ``invalid_record`` for a server
    whose stored record no longer reads, where it is assigned, with no approval (the
    operator mends or removes the record); and ``provider_not_attached`` for one whose
    provider the owner does not attach, with the deployment's setting that attaches it."""
    from sandbox_science.orchestrator.confinement.connector_hub import (
        ConnectorRegistration,
        ProjectConnector,
    )
    from sandbox_science.orchestrator.confinement.server import _mcp_status

    state = tmp_path / "state"
    research = Server(
        auth="headers",
        headers={"CF-Access-Client-Id": "CF_ACCESS_CLIENT_ID"},
        provider="research-access",  # its credential the operator's, external
    )
    assign(state, {"crypto": ("research", "papers", "wiki")}, {"research": research})
    unparsed(state, "server", "research", json.dumps({"auth": "headers", "headers": {"X": "x"}}))
    control = ControlStore(store_path(state))
    found = view(control, ("crypto",))
    control.close()
    registration = ConnectorRegistration(
        token_sha256="0" * 64, servers=("papers",), left_out={"wiki": "provider_not_attached"}
    )
    commands: dict[Literal["policy", "ceiling", "max", "provider"], str] = {
        "provider": "[mcp_direct] providers in the launcher's config, then up"
    }
    status = _mcp_status(
        {"crypto": ProjectConnector(connected=True, since=None)},
        {"crypto": registration},
        found,
        {},
        commands,
    )
    servers = status.projects["crypto"].servers
    assert (servers["research"].reason, servers["research"].approval) == ("invalid_record", None)
    assert servers["wiki"].reason == "provider_not_attached"
    assert servers["wiki"].approval is not None
    assert servers["wiki"].approval.command == commands["provider"]
    assert servers["papers"].state == "served"


def test_an_assignment_that_no_longer_reads_serves_its_server_to_none(tmp_path: Path) -> None:
    """Second re-check of M2, NL-1: an assignment whose own body no longer reads holds its
    server back from its project alone, ``invalid_record`` there in the status, while the
    server stays served to each project a sound assignment gives it."""
    from sandbox_science.orchestrator.confinement.connector_hub import ProjectConnector
    from sandbox_science.orchestrator.confinement.server import _mcp_status

    state = tmp_path / "state"
    assign(state, {"crypto": ("research", "papers"), "lattice": ("papers",)})
    unparsed(state, "assignment", "crypto/papers", json.dumps({"extra": 1}))
    control = ControlStore(store_path(state))
    found = view(control, ("crypto", "lattice"))
    control.close()
    assert found.served.projects == {"crypto": ("research",), "lattice": ("papers",)}
    assert set(found.served.servers) == {"papers", "research"}
    assert found.assigned["crypto"] == ("papers", "research")
    assert found.invalid == ("assignment crypto/papers",)
    assert (found.reason("crypto", "papers"), found.reason("lattice", "papers")) == (
        "invalid_record",
        None,
    )
    up = ProjectConnector(connected=True, since=None)
    status = _mcp_status({"crypto": up, "lattice": up}, {}, found, {}, {})
    papers = status.projects["crypto"].servers["papers"]
    assert (papers.reason, papers.approval) == ("invalid_record", None)
    assert status.projects["lattice"].servers["papers"].reason is None
