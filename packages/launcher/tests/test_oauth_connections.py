# SPDX-License-Identifier: MIT
"""A managed ``oauth`` server's connection end to end (docs/specs/managed-connectors-and-
skills.md, MC-51 to MC-60; fixtures F16, F17's store side, F19 and F20), with the registrar
on a host, its auth jobs' requests made from processes of its own to a fake authorization
server through a test proxy, and the fake OpenShell CLI for the gateway:

- F16: an admin connects; the registrar's discovery finds the server's authorization
  server and registers a client; the attempt's URL asks S256, ``resource`` and the scopes;
  the registrar, not the browser, exchanges the code; the provider holds the access token
  and the gateway's refresh is configured with the refresh token; nothing of ours keeps a
  token, the code, the verifier or the state, in the store, a log, an event or an answer;
- a confidential client's secret is sealed, and reaches only the token request and the
  gateway's refresh;
- an exchange the gateway does not take has its tokens revoked, where the metadata names
  an endpoint;
- discovery stops at a host the auth hosts do not list, naming it, with no process made;
- F19: a refresh the gateway parks is ``reconnect_needed``, and past the token's expiry
  control relays none of its calls; F20: a disconnect deletes the refresh configuration,
  then, once no connector attaches it, the provider.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from sandbox_science.contracts.oauth import ACCESS_KEY, CallsAnswer, CallsAsked
from sandbox_science.contracts.sealing import CredentialReport
from sandbox_science.launcher.mcp import OpenShell
from sandbox_science.launcher.oauth_registrar import OAuthRegistrar
from sandbox_science.launcher.registrar import Registrar, make_key
from sandbox_science.launcher.runtime_manager.auth import AuthSandboxes
from sandbox_science.launcher.runtime_manager.settings import RuntimeManagerSettings
from sandbox_science.launcher.state import private_dir
from sandbox_science.orchestrator.control import ControlError, ControlStore
from sandbox_science.orchestrator.control.store import store_path
from sandbox_science.orchestrator.managed import (
    Actor,
    Assignment,
    ManagedRecords,
    Project,
    Server,
)
from sandbox_science.orchestrator.managed import connections as managed
from sandbox_science.orchestrator.managed.connectors import view
from sandbox_science.orchestrator.managed.credentials import pending, record_key, report
from sandbox_science.testing.oauth import (
    AUTH_HOST,
    ISSUER,
    SERVER_HOST,
    SERVER_URL,
    FakeAuthority,
    World,
    world,
)

from .conftest import openshell_stand_in
from .manager_support import KATA, settings_document
from .test_runtime_manager_fetches import TARGETS, Worker, _reader

pytestmark = pytest.mark.slow

ADMIN = Actor(way="app", name="carol", sub="sub-carol", admin=True)
OPERATOR = Actor(way="cli", name="andy")
ORIGIN = "http://127.0.0.1:18200"
CALLBACK = f"{ORIGIN}/oauth/callback/notes"
BINDING = "test-binding-" + "b" * 31
HOSTS = frozenset({AUTH_HOST, SERVER_HOST})


class Deployment:
    """A control store with an ``oauth`` server, the registrar's key and the fake gateway."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.state = tmp_path / "state"
        self.control = ControlStore(store_path(self.state))
        self.records = ManagedRecords(self.control)
        self.key_file = private_dir(tmp_path / "sealing") / "registrar.json"
        record_key(self.state, make_key(self.key_file, "host-0123456789abcdef"))
        self.fake = tmp_path / "openshell.json"
        self.fake.write_text(json.dumps({"providers": [], "sandboxes": {}}))
        self.journal = tmp_path / "journal"
        self.cli = openshell_stand_in(
            tmp_path / "bin" / "openshell", FAKE_OPENSHELL=self.fake, FAKE_JOURNAL=self.journal
        )
        self.paused: list[tuple[str, CallsAsked]] = []
        self.in_flight: list[int] = []
        self.reattached: list[str] = []
        self.said: list[str] = []
        self.records.add(
            OPERATOR, "server", "notes", Server(url=SERVER_URL, auth="oauth", about="Notes")
        )

    # The registrar's control, in this process (``ConnectionsControl``).

    def connections(self) -> Any:
        return managed.jobs(self.records)

    def connection_report(self, server: str, report: Any) -> None:
        managed.report(self.records, server, report)

    def calls(self, server: str, asked: CallsAsked) -> CallsAnswer:
        self.paused.append((server, asked))
        flight = self.in_flight.pop(0) if self.in_flight else 0
        return CallsAnswer(in_flight=flight, paused=asked.pause is not None)

    def registrar(
        self, place: World, hosts: frozenset[str] = HOSTS, **kwargs: Any
    ) -> OAuthRegistrar:
        async def reattach(provider: str) -> None:
            self.reattached.append(provider)

        return OAuthRegistrar(
            key_file=self.key_file,
            cli=OpenShell.at(str(self.cli), place.env),
            control=self,
            reattach=reattach,
            memory=self.key_file.with_name("oauth-exchanged.json"),
            hosts=hosts,
            say=self.said.append,
            **kwargs,
        )

    def gateway(self) -> dict[str, Any]:
        return json.loads(self.fake.read_text())

    def connection(self) -> managed.Shown:
        return managed.connection(self.records, "notes")

    def stored(self) -> str:
        """Every row of every table of the control store, as text."""
        with sqlite3.connect(store_path(self.state)) as db:
            tables = [n for (n,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            return "\n".join(
                repr(row) for table in tables for row in db.execute(f"SELECT * FROM {table}")
            )

    async def connected(self, place: World, registrar: OAuthRegistrar) -> dict[str, str]:
        """An admin's Connect, the discovery, the sign-in and the exchange: what the
        browser carried to the callback."""
        first = managed.connect(
            self.records, ADMIN, "notes", expected=0, origin=ORIGIN, binding=BINDING
        )
        assert first.url is None
        assert first.shown.connection.step == "discovering"
        await registrar.once()
        found = self.connection()
        assert found.connection.step == "ready", found.connection.reason
        made = managed.connect(
            self.records, ADMIN, "notes", expected=found.revision, origin=ORIGIN, binding=BINDING
        )
        assert made.url is not None
        answered = await place.sign_in(made.url)
        managed.callback(
            self.records,
            ADMIN,
            answered["state"],
            server="notes",
            binding=BINDING,
            code=answered["code"],
            iss=answered.get("iss"),
        )
        await registrar.once()
        return {**answered, "url": made.url}


@pytest.fixture
def site(tmp_path: Path) -> Deployment:
    return Deployment(tmp_path)


async def test_an_admins_connect_is_discovered_registered_signed_in_and_exchanged_f16(
    site: Deployment, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with world(tmp_path / "oauth") as place:
        registrar = site.registrar(place)
        answered = await site.connected(place, registrar)
        authority = place.authority
    found = site.connection().connection
    assert (found.state, found.scopes) == ("connected", ("notes:read",))
    assert found.connected_by == "carol"
    registration = found.registration
    assert registration is not None
    assert (registration.issuer, registration.auth_method) == (ISSUER, "none")
    assert registration.resource == SERVER_URL
    # The registration: our redirect URI, the two grants, no secret for a public client.
    ((client, kept),) = authority.clients.items()
    assert registration.client_id == client
    assert kept["asked"]["redirect_uris"] == [CALLBACK]
    assert kept["asked"]["grant_types"] == ["authorization_code", "refresh_token"]
    # The attempt asked S256, the resource and the scopes the server named.
    (asked,) = authority.paths("/authorize")
    query = asked["query"]
    assert query["code_challenge_method"] == "S256"
    assert query["resource"] == SERVER_URL
    assert query["scope"] == "notes:read"
    assert query["redirect_uri"] == CALLBACK
    assert query["client_id"] == client
    # The registrar, not the browser, exchanged the code, with the verifier and resource.
    (exchange,) = authority.paths("/token")
    form = exchange["form"]
    assert form["grant_type"] == "authorization_code"
    assert form["code"] == answered["code"]
    assert form["resource"] == SERVER_URL
    assert form["redirect_uri"] == CALLBACK
    challenge = hashlib.sha256(form["code_verifier"].encode()).digest()
    assert base64.urlsafe_b64encode(challenge).rstrip(b"=").decode() == query["code_challenge"]
    # The provider holds the access token; the gateway refreshes with the refresh token.
    (access,) = authority.access
    (refresh,) = authority.refresh
    gateway = site.gateway()
    digest = gateway["provider_values"]["ss-mcp-notes"][ACCESS_KEY]
    assert digest == hashlib.sha256(access.encode()).hexdigest()
    configured = gateway["refresh"]["ss-mcp-notes"]
    assert configured["secrets"]["refresh_token"] == hashlib.sha256(refresh.encode()).hexdigest()
    assert configured["material"] == {
        "client_id": client,
        "token_endpoint_auth_method": "none",
        "resource": SERVER_URL,
    }
    assert configured["expires_at_ms"] == found.expires_at
    assert gateway["provider_types"]["ss-mcp-notes"].startswith("ss-mcp-")
    profile = gateway["profile_files"][gateway["provider_types"]["ss-mcp-notes"]]
    assert "oauth2_refresh_token" in profile
    assert f"token_url: {ISSUER}/token" in profile
    assert "endpoints" not in profile
    # Served to the owners as a bearer token in Authorization, with the scopes it holds
    # (review N8: a project given the server, so that this checks something).
    site.records.add(OPERATOR, "project", "crypto", Project())
    site.records.add(OPERATOR, "assignment", "crypto/notes", Assignment())
    served = view(site.control, ["crypto"]).served
    given = served.servers["notes"]
    assert (given.headers, given.scheme, given.scopes) == (
        {"Authorization": ACCESS_KEY}, "Bearer", ("notes:read",),
    )  # fmt: skip
    # Nothing of ours keeps a value: the store, the events, the answers and the logs.
    secrets_ = [access, refresh, answered["code"], answered["state"], form["code_verifier"]]
    stored = site.stored()
    shown = json.dumps(
        [site.connection().model_dump(mode="json")]
        + [e.model_dump(mode="json") for e in site.records.events()]
    )
    logged = "\n".join(record.getMessage() for record in caplog.records) + "\n".join(site.said)
    journal = site.journal.read_text()
    for value in secrets_:
        assert value not in stored
        assert value not in shown
        assert value not in logged
        assert value not in journal
    # The events of MC-60: begun, discovered, called back, exchanged, by whom.
    operations = [(e.operation, e.actor.name) for e in reversed(site.records.events(name="notes"))]
    assert operations[-5:] == [
        ("connect", "carol"),
        ("discovered", "carol"),
        ("connect", "carol"),
        ("callback", "carol"),
        ("exchanged", "carol"),
    ]


async def test_a_confidential_clients_secret_is_sealed_and_reaches_only_its_uses(
    site: Deployment, tmp_path: Path
) -> None:
    authority = FakeAuthority(methods=("client_secret_basic",))
    async with world(tmp_path / "oauth", authority) as place:
        await site.connected(place, site.registrar(place))
    ((_client, kept),) = authority.clients.items()
    secret = kept["client_secret"]
    assert site.connection().connection.state == "connected"
    (exchange,) = authority.paths("/token")
    assert exchange["headers"]["Authorization"].startswith("Basic ")
    configured = site.gateway()["refresh"]["ss-mcp-notes"]
    assert configured["secrets"]["client_secret"] == hashlib.sha256(secret.encode()).hexdigest()
    assert configured["material"]["token_endpoint_auth_method"] == "client_secret_basic"
    assert secret not in site.stored()
    # The registration access token is dropped.
    assert kept["registration_access_token"] not in site.stored()


async def test_tokens_the_gateway_does_not_take_are_revoked(
    site: Deployment, tmp_path: Path
) -> None:
    state = site.gateway()
    site.fake.write_text(json.dumps({**state, "behaviour": "refresh-configure-fails"}))
    async with world(tmp_path / "oauth") as place:
        await site.connected(place, site.registrar(place))
        authority = place.authority
    found = site.connection().connection
    assert found.state == "awaiting_connection"
    assert "the gateway did not take the tokens" in (found.reason or "")
    (access,) = authority.access
    (refresh,) = authority.refresh
    assert authority.revoked == [refresh, access]
    assert authority.refresh[refresh].revoked
    (event,) = [e for e in site.records.events(name="notes") if e.operation == "exchanged"]
    assert event.detail["revoked"] == "revoked"


async def test_discovery_stops_at_a_host_the_auth_hosts_do_not_list(
    site: Deployment, tmp_path: Path
) -> None:
    async with world(tmp_path / "oauth") as place:
        registrar = site.registrar(place, hosts=frozenset({SERVER_HOST}))
        managed.connect(site.records, ADMIN, "notes", expected=0, origin=ORIGIN, binding=BINDING)
        await registrar.once()
        found = site.connection().connection
        assert (found.state, found.step, found.host) == (
            "connecting",
            "awaiting_auth_hosts",
            AUTH_HOST,
        )
        assert place.authority.paths("/register") == []
        assert all(not reached.startswith(AUTH_HOST) for reached in place.reached)
        # The server's own host unlisted: no process at all.
        empty = site.registrar(place, hosts=frozenset())
        await empty.once()
        found = site.connection().connection
        assert found.host == SERVER_HOST
        # Listed at last, the discovery goes on at the next poll.
        await site.registrar(place).once()
        assert site.connection().connection.step == "ready"


async def test_a_parked_refresh_is_reconnect_needed_and_past_expiry_no_call_is_relayed_f19(
    site: Deployment, tmp_path: Path
) -> None:
    async with world(tmp_path / "oauth") as place:
        registrar = site.registrar(place)
        await site.connected(place, registrar)
        state = site.gateway()
        state["refresh"]["ss-mcp-notes"].update(
            status="reauthorization_required", recovery="reauthorize", failure="oauth_invalid_grant"
        )
        site.fake.write_text(json.dumps(state))
        await registrar.once()
    found = site.connection().connection
    assert found.state == "reconnect_needed"
    assert "reauthorize" in (found.reason or "")
    (event,) = [e for e in site.records.events(name="notes") if e.operation == "refresh_failed"]
    assert (event.detail["recovery"], event.detail["failure"]) == (
        "reauthorize",
        "oauth_invalid_grant",
    )
    # Still within the token's life: served, and its calls relayed.
    assert "notes" not in view(site.control, ["crypto"]).closed
    # Past it: control relays none, its index naming it unavailable for its reason.
    with site.control.write() as tx:
        body = json.loads(
            tx.sql.execute("SELECT body FROM managed_connections WHERE server='notes'").fetchone()[
                0
            ]
        )
        body["expires_at"] = 1
        tx.sql.execute(
            "UPDATE managed_connections SET revision=revision+1, body=? WHERE server='notes'",
            (json.dumps(body),),
        )
    assert "reconnect_needed" in view(site.control, ["crypto"]).closed["notes"]


async def test_a_disconnect_deletes_the_refresh_then_the_provider_after_the_drain_f20(
    site: Deployment, tmp_path: Path
) -> None:
    async with world(tmp_path / "oauth") as place:
        registrar = site.registrar(place)
        await site.connected(place, registrar)
        before = site.connection()
        made = managed.disconnect(site.records, ADMIN, "notes", expected=before.revision)
        assert made.connection.state == "awaiting_connection"
        assert made.revocation_endpoint == f"{ISSUER}/revoke"
        # Held back from every project at once: no owner is given it.
        assert "notes" not in view(site.control, ["crypto"]).served.servers
        # The provider is kept until the refresh configuration is deleted...
        assert pending(site.records).removed == ()
        await registrar.once()
        assert "ss-mcp-notes" not in site.gateway().get("refresh", {})
        assert site.connection().connection.step is None
        # ... and then deleted by the credentials' registrar once nothing attaches it.
        attached = {"ss-mcp-notes"}

        async def reattach(provider: str) -> None:
            return None

        def told(server: str, said: CredentialReport) -> None:
            report(site.records, server, said)

        credentials = Registrar(
            key_file=site.key_file,
            cli=OpenShell.at(str(site.cli), {}),
            attachable=(),
            read=lambda: pending(site.records),
            report=told,
            attaching=lambda provider: provider in attached,
            reattach=reattach,
            memory=site.key_file.with_name("written.json"),
            say=site.said.append,
        )
        await credentials.once()
        assert "ss-mcp-notes" in site.gateway()["providers"]  # still attached: the drain
        attached.clear()
        await credentials.once()
        assert "ss-mcp-notes" not in site.gateway()["providers"]
    operations = [e.operation for e in site.records.events(name="notes")]
    assert "disconnect" in operations
    assert "disconnected" in operations
    with pytest.raises(ControlError, match="not connected"):
        managed.disconnect(site.records, ADMIN, "notes", expected=site.connection().revision)


def expires_in(site: Deployment, seconds: float) -> None:
    """The gateway's access token of ``notes`` expiring ``seconds`` from now."""
    state = site.gateway()
    state["refresh"]["ss-mcp-notes"]["expires_at_ms"] = int((time.time() + seconds) * 1000)
    site.fake.write_text(json.dumps(state))


def rotations(site: Deployment) -> int:
    return site.journal.read_text().count("provider refresh rotate ss-mcp-notes")


async def test_a_reconnect_configures_a_new_epoch_and_attaches_each_connector_again(
    site: Deployment, tmp_path: Path
) -> None:
    """MC-58: a reconnect is a new flow and a new refresh configuration, whose epoch has the
    owner attach each connector again; its access token replaces the old one."""
    async with world(tmp_path / "oauth") as place:
        registrar = site.registrar(place)
        await site.connected(place, registrar)
        assert site.reattached == []
        first = site.gateway()["provider_values"]["ss-mcp-notes"][ACCESS_KEY]
        made = managed.connect(
            site.records,
            ADMIN,
            "notes",
            expected=site.connection().revision,
            origin=ORIGIN,
            binding=BINDING,
        )
        assert made.url is not None
        answered = await place.sign_in(made.url)
        managed.callback(
            site.records,
            ADMIN,
            answered["state"],
            server="notes",
            binding=BINDING,
            code=answered["code"],
            iss=answered["iss"],
        )
        await registrar.once()
    gateway = site.gateway()
    assert site.reattached == ["ss-mcp-notes"]
    assert gateway["refresh"]["ss-mcp-notes"]["epoch"] == 2
    assert gateway["provider_values"]["ss-mcp-notes"][ACCESS_KEY] != first
    assert site.connection().connection.state == "connected"
    assert [e.operation for e in site.records.events(name="notes")].count("reconnect") == 1


async def test_a_token_is_rotated_at_a_quiet_moment_in_its_window(
    site: Deployment, tmp_path: Path
) -> None:
    """MC-57 with lab F21's corrections: new calls paused, none in flight, the rotation made,
    the calls held past the sandboxes' settings poll, then resumed; no connector attached
    again, and the new expiry reported."""
    async with world(tmp_path / "oauth") as place:
        await site.connected(place, site.registrar(place))
        registrar = site.registrar(place, hold=0.2)
        expires_in(site, 10 * 60)  # within the quiet window, before the forced point
        site.paused.clear()
        await registrar.once()
    assert rotations(site) == 1
    asked = [(server, call.pause is not None) for server, call in site.paused]
    assert asked == [("notes", True), ("notes", False)]  # paused, then resumed
    assert site.reattached == []
    expiry = site.gateway()["refresh"]["ss-mcp-notes"]["expires_at_ms"]
    assert site.connection().connection.expires_at == expiry
    assert expiry > (time.time() + 30 * 60) * 1000
    # A mint moves the provider's revision: nothing reads that as a change of the credential.
    assert next(e.operation for e in site.records.events(name="notes")) == "exchanged"


async def test_a_quiet_attempt_waits_for_calls_in_flight_and_tries_again_later(
    site: Deployment, tmp_path: Path
) -> None:
    async with world(tmp_path / "oauth") as place:
        await site.connected(place, site.registrar(place))
        registrar = site.registrar(place, drain=0.5, hold=0.1)
        expires_in(site, 10 * 60)
        site.paused.clear()
        site.in_flight = [1] * 50  # a call that does not end
        await registrar.once()
        assert rotations(site) == 0
        assert site.paused[-1][1].resume  # its calls go on
        assert any("stayed in flight" in said for said in site.said)
        site.in_flight = []
        await registrar.once()  # the next poll, quiet now
        assert rotations(site) == 1


async def test_at_the_windows_end_the_token_is_rotated_whatever_is_in_flight(
    site: Deployment, tmp_path: Path
) -> None:
    async with world(tmp_path / "oauth") as place:
        await site.connected(place, site.registrar(place))
        registrar = site.registrar(place, drain=30, hold=0.1)
        expires_in(site, 3.5 * 60)  # past the forced point, before the gateway's lead
        site.in_flight = [3] * 50
        started = time.monotonic()
        await registrar.once()
        assert rotations(site) == 1
        assert time.monotonic() - started < 25  # no wait for what is in flight
        assert site.paused[-1][1].resume


@pytest.mark.parametrize("seconds", [30 * 60, 2 * 60])
async def test_outside_the_window_the_registrar_leaves_the_refresh_alone(
    site: Deployment, tmp_path: Path, seconds: float
) -> None:
    """Before the window opens, and within the gateway's own lead (its sweep may fire)."""
    async with world(tmp_path / "oauth") as place:
        await site.connected(place, site.registrar(place))
        registrar = site.registrar(place, hold=0.1)
        expires_in(site, seconds)
        site.paused.clear()
        await registrar.once()
    assert rotations(site) == 0
    assert site.paused == []


async def test_a_short_lived_token_is_rotated_no_sooner_than_its_gap(
    site: Deployment, tmp_path: Path
) -> None:
    async with world(tmp_path / "oauth") as place:
        await site.connected(place, site.registrar(place))
        state = site.gateway()
        site.fake.write_text(json.dumps({**state, "refresh_lifetime": 10 * 60}))
        registrar = site.registrar(place, hold=0.1)
        expires_in(site, 10 * 60)
        await registrar.once()
        await registrar.once()  # its new token is in the window at once: still one
    assert rotations(site) == 1


async def test_a_reconnect_whose_rotation_fails_needs_reconnecting_and_reattaches(
    site: Deployment, tmp_path: Path
) -> None:
    """Review L6: the new epoch is configured, its rotation fails: the new grant is revoked,
    each connector is attached again for the epoch, and control shows ``reconnect_needed``
    rather than ``connected`` while its connectors' handles fail closed."""
    async with world(tmp_path / "oauth") as place:
        registrar = site.registrar(place)
        await site.connected(place, registrar)
        made = managed.connect(
            site.records, ADMIN, "notes", expected=site.connection().revision, origin=ORIGIN,
            binding=BINDING,
        )  # fmt: skip
        assert made.url is not None
        answered = await place.sign_in(made.url)
        managed.callback(
            site.records, ADMIN, answered["state"], server="notes", binding=BINDING,
            code=answered["code"], iss=answered["iss"],
        )  # fmt: skip
        state = site.gateway()
        site.fake.write_text(json.dumps({**state, "behaviour": "refresh-rotate-fails"}))
        await registrar.once()
        revoked = place.authority.paths("/revoke")
    found = site.connection().connection
    assert found.state == "reconnect_needed"
    assert site.reattached == ["ss-mcp-notes"]
    assert len(revoked) == 2  # the refresh token, then the access token


async def test_no_code_is_spent_once_control_has_ended_its_exchange(
    site: Deployment, tmp_path: Path
) -> None:
    """Review L5: the job asks the registrar just before the token request, and the
    registrar asks control then: an attempt control no longer has exchanging (a disconnect
    meanwhile) has its code left unspent, and nothing is reported or remembered."""
    async with world(tmp_path / "oauth") as place:
        registrar = site.registrar(place)
        first = managed.connect(
            site.records, ADMIN, "notes", expected=0, origin=ORIGIN, binding=BINDING
        )
        assert first.url is None
        await registrar.once()
        made = managed.connect(
            site.records, ADMIN, "notes", expected=site.connection().revision, origin=ORIGIN,
            binding=BINDING,
        )  # fmt: skip
        assert made.url is not None
        answered = await place.sign_in(made.url)
        managed.callback(
            site.records, ADMIN, answered["state"], server="notes", binding=BINDING,
            code=answered["code"], iss=answered["iss"],
        )  # fmt: skip
        asked: list[str] = []
        jobs = site.connections

        def connections() -> Any:
            # The poll hands the exchange out; by the job's question, it was disconnected.
            asked.append("asked")
            if len(asked) == 2:
                managed.disconnect(
                    site.records, ADMIN, "notes", expected=site.connection().revision
                )
            return jobs()

        site.connections = connections  # type: ignore[method-assign]
        await registrar.once()
        tokens = place.authority.paths("/token")
    assert len(asked) == 2
    assert tokens == []  # the code was never spent
    assert "ss-mcp-notes" not in [p["name"] for p in site.gateway()["providers"]]
    assert not site.key_file.with_name("oauth-exchanged.json").exists()
    assert any("not spent" in said for said in site.said)


async def test_a_401_has_the_token_rotated_once_and_a_failed_rotation_is_reconnect_needed(
    site: Deployment, tmp_path: Path
) -> None:
    """MC-58: a call answered 401 has the registrar rotate once at its next quiet moment,
    outside any window; a rotation that then fails makes the connection
    ``reconnect_needed``."""
    async with world(tmp_path / "oauth") as place:
        await site.connected(place, site.registrar(place))
        registrar = site.registrar(place, hold=0.1)
        managed.trouble(site.control, "crypto", "notes", "unauthorized")
        state = site.gateway()
        site.fake.write_text(json.dumps({**state, "behaviour": "refresh-parks"}))
        await registrar.once()
    assert [asked.pause is not None for _, asked in site.paused] == [True, False]  # drained
    found = site.connection().connection
    assert found.state == "reconnect_needed"
    assert "reauthorize" in (found.reason or "")


async def test_a_401_after_the_rotation_it_asked_is_reconnect_needed_with_no_more(
    site: Deployment, tmp_path: Path
) -> None:
    """Review M3: a 401's rotation is made once, at a quiet moment; the server refusing the
    new token too makes the connection ``reconnect_needed``, and no rotation repeats."""
    async with world(tmp_path / "oauth") as place:
        await site.connected(place, site.registrar(place))
        registrar = site.registrar(place, hold=0.1)
        managed.trouble(site.control, "crypto", "notes", "unauthorized")
        await registrar.once()
        assert rotations(site) == 1
        assert not any(job.rotate for job in managed.jobs(site.records).watch)
        assert site.connection().connection.state == "connected"
        managed.trouble(site.control, "crypto", "notes", "unauthorized")
        found = site.connection().connection
        assert found.state == "reconnect_needed"
        await registrar.once()
        assert rotations(site) == 1


AUTH_HELPERS = """apiVersion: sandbox-science/v0alpha1
kind: ProjectPolicy
metadata: {name: helpers}
defaults: {action: deny}
network:
  rules:
  - name: auth-endpoints
    operation: http
    action: allow
    match: {hosts: [auth.example.test, mcp.example.test], methods: [GET, POST], ports: [443]}
  - name: skill-sources
    operation: git
    action: allow
    match: {hosts: [git.example.test], git_service: upload-pack}
"""


def auth_sandboxes(site: Deployment, text: str | None) -> tuple[AuthSandboxes, Worker]:
    """The runtime manager's auth sandboxes on the fake gateway, its helper policy ``text``."""
    tmp_path = site.tmp_path
    ceiling = tmp_path / "ceiling.yaml"
    ceiling.write_text("apiVersion: sandbox-science/v0alpha1\nkind: PoolCeiling\n")
    ca = tmp_path / "ca.pem"
    ca.write_text("unused\n")
    document = settings_document(
        tmp_path, manager_url="https://localhost:8444", ca=ca, cli=site.cli
    )
    document["worker"] = {
        "url": "https://worker.example.test:8100",
        "token_file": str(tmp_path / "secret" / "manager.token"),
        "ca_file": str(ca),
        "project": "crypto",
    }
    document["fetches"] = {
        "image": "registry.example.test/minimal@sha256:" + "1" * 64,
        "python": sys.executable,
        "placement": KATA,
        "claim": "sandbox-science-fetch-anchor",
        "ceiling_file": str(ceiling),
        "targets_file": str(TARGETS),
    }
    settings = RuntimeManagerSettings.model_validate(document)
    worker = Worker()
    made = AuthSandboxes(
        settings,
        cli=OpenShell.at(str(site.cli), {}),
        api=worker,
        read=_reader(text),
        lock=asyncio.Lock(),
        say=site.said.append,
    )
    return made, worker


async def test_in_kubernetes_each_auth_job_runs_in_an_auth_sandbox_of_its_own(
    site: Deployment, tmp_path: Path
) -> None:
    """MC-52: the runtime manager's own process makes no request: a discovery and an
    exchange each run in an auth sandbox made from the helper policy's auth rules narrowed to
    their hosts on 443, labelled for the helpers and the job, bound to the helper policy's
    revision, and deleted and unbound after."""
    helpers, worker = auth_sandboxes(site, AUTH_HELPERS)
    async with world(tmp_path / "oauth") as place:
        registrar = site.registrar(place, helpers=helpers, sandboxed=True, hosts=frozenset())
        await site.connected(place, registrar)
    assert site.connection().connection.state == "connected"
    state = site.gateway()
    made = [c for c in state["created"] if c["name"].startswith("ss-auth-")]
    assert len(made) == 2  # the discovery's and the exchange's
    assert all(c["labels"]["sandbox-science.io/project"] == "ss-helpers" for c in made)
    jobs = [c["labels"]["sandbox-science.io/auth"] for c in made]
    assert jobs[0] == site.connection().connection.discovery
    with sqlite3.connect(store_path(site.state)) as db:
        (attempt,) = db.execute("SELECT attempt FROM managed_attempts").fetchone()
    assert jobs[1] == attempt
    assert not any(name.startswith("ss-auth-") for name in state["sandboxes"])
    assert len(worker.bound) == 2
    assert len(worker.unbound) == 2
    assert {policy for _, _, policy in worker.bound} == {
        "sha256:" + hashlib.sha256(AUTH_HELPERS.encode()).hexdigest()
    }
    assert site.journal.read_text().count("exec ss-auth-") == 2


async def test_in_kubernetes_a_connection_waits_for_the_helper_policy_or_fails_without_fetches(
    site: Deployment, tmp_path: Path
) -> None:
    helpers, _ = auth_sandboxes(site, None)
    async with world(tmp_path / "oauth") as place:
        managed.connect(site.records, ADMIN, "notes", expected=0, origin=ORIGIN, binding=BINDING)
        await site.registrar(place, helpers=helpers, sandboxed=True).once()
        found = site.connection().connection
        assert (found.step, found.host) == ("awaiting_auth_hosts", SERVER_HOST)
        assert "no helper policy" in (found.reason or "")
        assert site.gateway().get("created", []) == []
        await site.registrar(place, sandboxed=True).once()
    found = site.connection().connection
    assert (found.state, found.step) == ("awaiting_connection", None)
    assert "[fetches]" in (found.reason or "")


async def test_a_provider_gone_under_a_live_connection_is_reconnect_needed(
    site: Deployment, tmp_path: Path
) -> None:
    async with world(tmp_path / "oauth") as place:
        registrar = site.registrar(place)
        await site.connected(place, registrar)
        state = site.gateway()
        state["providers"] = [p for p in state["providers"] if p != "ss-mcp-notes"]
        site.fake.write_text(json.dumps(state))
        await registrar.once()
    found = site.connection().connection
    assert found.state == "reconnect_needed"
    assert "connect it again" in (found.reason or "")
