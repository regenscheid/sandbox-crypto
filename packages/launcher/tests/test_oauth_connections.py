# SPDX-License-Identifier: MIT
"""A managed ``oauth`` server's connection end to end (docs/specs/managed-connectors-and-
skills.md, MC-51 to MC-60; fixtures F16, F17's store side, F19 and F20), with the registrar
on a host, its auth jobs' requests made from processes of its own to a fake authorization
server through a test proxy, and the fake OpenShell CLI for the gateway. The registrar
holds the grant's refresh token sealed in control, refreshes the access token at quiet
moments and revokes the grant (the owner's decision of 2026-12-15, MC-57's option C):

- F16: an admin connects; the registrar's discovery finds the server's authorization
  server and registers a client; the attempt's URL asks S256, ``resource`` and the scopes;
  the registrar, not the browser, exchanges the code; the provider holds the access token
  on a stable placeholder, and control the refresh token, sealed; nothing of ours keeps a
  token, the code, the verifier or the state in clear, in the store, a log, an event, an
  answer or the CLI's journal;
- a confidential client's secret is sealed, and reaches only the token requests;
- an exchange the gateway does not take has its tokens revoked, where the metadata names
  an endpoint;
- discovery stops at a host the auth hosts do not list, naming it, with no process made;
- F19: a refresh refused for its grant is ``reconnect_needed``, and past the token's expiry
  control relays none of its calls; trouble that passes is tried again in the window;
- F20: a disconnect revokes the grant (RFC 7009), said whatever came of it, then, once no
  connector attaches it, the provider is deleted; a reconnect revokes the old grant once
  the new one is installed, and a removed server's grant is revoked as a disconnect's;
- the refresh at a quiet moment, its rotated refresh token kept sealed, a lost report told
  again rather than a refresh made twice, and the 401's bounds.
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
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from sandbox_science.contracts.oauth import (
    ACCESS_KEY,
    CallsAnswer,
    CallsAsked,
    Exchanged,
    open_value,
)
from sandbox_science.contracts.sealing import CredentialReport, Envelope
from sandbox_science.launcher.config import LauncherError, ReportRefusedError
from sandbox_science.launcher.mcp import OpenShell
from sandbox_science.launcher.oauth_registrar import (
    Exchange,
    Memory,
    OAuthRegistrar,
    memory_file,
)
from sandbox_science.launcher.registrar import Registrar, make_key
from sandbox_science.launcher.runtime_manager.auth import AuthSandboxes
from sandbox_science.launcher.runtime_manager.settings import RuntimeManagerSettings
from sandbox_science.launcher.sealed_provider import read_key
from sandbox_science.launcher.state import private_dir
from sandbox_science.orchestrator.control import ControlError, ControlStore
from sandbox_science.orchestrator.control.errors import CONFLICT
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
from sandbox_science.orchestrator.managed.credentials import uses as credentials_uses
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
CALLBACK = f"{ORIGIN}/oauth/callback/notes/{'s' * 22}"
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
        self.paused_at: list[float] = []
        self.in_flight: list[int] = []
        self.said: list[str] = []
        self.records.add(
            OPERATOR, "server", "notes", Server(url=SERVER_URL, auth="oauth", about="Notes")
        )

    # The registrar's control, in this process (``ConnectionsControl``).

    def connections(self) -> Any:
        return managed.jobs(self.records)

    def connection_report(self, server: str, report: Any) -> None:
        try:
            managed.report(self.records, server, report)
        except ControlError as exc:
            if exc.kind != CONFLICT:
                raise
            # As control's listener answers it (409), and both of its clients raise it.
            raise ReportRefusedError(exc.message) from None

    def calls(self, server: str, asked: CallsAsked) -> CallsAnswer:
        self.paused.append((server, asked))
        self.paused_at.append(time.time())
        flight = self.in_flight.pop(0) if self.in_flight else 0
        return CallsAnswer(in_flight=flight, paused=asked.pause is not None)

    def registrar(
        self, place: World, hosts: frozenset[str] = HOSTS, **kwargs: Any
    ) -> OAuthRegistrar:
        return OAuthRegistrar(
            key_file=self.key_file,
            cli=OpenShell.at(str(self.cli), place.env),
            control=self,
            memory=self.key_file.with_name("oauth-exchanged.json"),
            hosts=hosts,
            # The fake world's names resolve only through its test proxy, which the job
            # takes for hosts listed as private alone (review note 4).
            private=hosts,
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

    async def reconnected(self, place: World, registrar: OAuthRegistrar) -> None:
        """An admin's Reconnect of a live connection, signed in and exchanged."""
        made = managed.connect(
            self.records, ADMIN, "notes", expected=self.connection().revision, origin=ORIGIN,
            binding=BINDING,
        )  # fmt: skip
        assert made.url is not None
        answered = await place.sign_in(made.url)
        managed.callback(
            self.records, ADMIN, answered["state"], server="notes", binding=BINDING,
            code=answered["code"], iss=answered.get("iss"),
        )  # fmt: skip
        await registrar.once()

    def sealed_refresh(self) -> str:
        """The grant's refresh token control keeps, opened with the registrar's key as the
        job opens it: the test's own check, never the product's."""
        found = self.connection().connection
        assert found.registration is not None
        with self.control.read() as tx:
            (held,) = tx.sql.execute(
                "SELECT refresh FROM managed_connections WHERE server='notes'"
            ).fetchone()
        sealed = Envelope.model_validate_json(held)
        key = read_key(self.key_file)
        bound = found.registration.bound(
            key.deployment, "notes", sealed.write, "refresh_token", sealed.sealed_at
        )
        return open_value(key, sealed, bound)

    def no_value_kept(self, values: list[str], caplog: pytest.LogCaptureFixture) -> None:
        """None of ``values`` in clear in the store, an answer, an event, a log line, what
        the registrar said or the CLI's journal."""
        stored = self.stored()
        shown = json.dumps(
            [self.connection().model_dump(mode="json")]
            + [e.model_dump(mode="json") for e in self.records.events()]
        )
        logged = "\n".join(record.getMessage() for record in caplog.records)
        said = "\n".join(self.said)
        journal = self.journal.read_text() if self.journal.exists() else ""
        for value in values:
            for where, text in (("store", stored), ("answers", shown), ("logs", logged),
                                ("said", said), ("journal", journal)):  # fmt: skip
                assert value not in text, where


@pytest.fixture
def site(tmp_path: Path) -> Deployment:
    return Deployment(tmp_path)


@pytest.fixture(autouse=True)
def fixed_segment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each discovery's redirect URI as these tests name it: its random segment fixed
    (control makes a new one for each registration)."""
    monkeypatch.setattr(managed, "_segment", lambda: "s" * 22)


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
    # The provider holds the access token on a stable placeholder; nothing refreshes in the
    # gateway; control holds the refresh token, sealed to the registrar's key (option C).
    (access,) = authority.access
    (refresh,) = authority.refresh
    gateway = site.gateway()
    digest = gateway["provider_values"]["ss-mcp-notes"][ACCESS_KEY]
    assert digest == hashlib.sha256(access.encode()).hexdigest()
    assert "ss-mcp-notes" not in gateway.get("refresh", {})
    assert gateway["stable"]["ss-mcp-notes"] is True
    profile = gateway["profile_files"][gateway["provider_types"]["ss-mcp-notes"]]
    assert "stable_placeholder: true" in profile
    assert "oauth2_refresh_token" not in profile
    assert "endpoints" not in profile
    assert site.sealed_refresh() == refresh
    assert found.expires_at is not None
    # Served to the owners as a bearer token in Authorization, with the scopes it holds
    # (review N8: a project given the server, so that this checks something).
    site.records.add(OPERATOR, "project", "crypto", Project())
    site.records.add(OPERATOR, "assignment", "crypto/notes", Assignment())
    served = view(site.control, ["crypto"]).served
    given = served.servers["notes"]
    assert (given.headers, given.scheme, given.scopes) == (
        {"Authorization": ACCESS_KEY}, "Bearer", ("notes:read",),
    )  # fmt: skip
    # Nothing of ours keeps a value in clear: the store, the events, the answers, the logs
    # and the CLI's journal.
    secrets_ = [access, refresh, answered["code"], answered["state"], form["code_verifier"]]
    site.no_value_kept(secrets_, caplog)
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
    site: Deployment, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    authority = FakeAuthority(methods=("client_secret_basic",))
    async with world(tmp_path / "oauth", authority) as place:
        await site.connected(place, site.registrar(place))
        expires_in(site, 10 * 60)
        await site.registrar(place).once()  # a refresh, with the same client
    ((_client, kept),) = authority.clients.items()
    secret = kept["client_secret"]
    assert site.connection().connection.state == "connected"
    for asked in authority.paths("/token"):
        assert asked["headers"]["Authorization"].startswith("Basic ")
    assert [asked["form"]["grant_type"] for asked in authority.paths("/token")] == [
        "authorization_code", "refresh_token",
    ]  # fmt: skip
    assert "ss-mcp-notes" not in site.gateway().get("refresh", {})
    site.no_value_kept([secret], caplog)
    # The registration access token is dropped.
    assert kept["registration_access_token"] not in site.stored()


async def test_tokens_the_gateway_does_not_take_are_revoked(
    site: Deployment, tmp_path: Path
) -> None:
    """A grant the gateway did not take is handed to control, which queues it for
    revocation, made at the next poll and tried again as a disconnect's is (review L-5)."""
    state = site.gateway()
    site.fake.write_text(json.dumps({**state, "behaviour": "provider-fails"}))
    async with world(tmp_path / "oauth") as place:
        registrar = site.registrar(place)
        await site.connected(place, registrar)
        assert site.connection().connection.revoking == 1
        await registrar.once()  # the queued grant's revocation
        authority = place.authority
    found = site.connection().connection
    assert (found.state, found.revoking) == ("awaiting_connection", 0)
    assert "the gateway did not take the token" in (found.reason or "")
    (refresh,) = authority.refresh
    assert authority.revoked == [refresh]
    assert authority.refresh[refresh].revoked
    assert "did not take was revoked at the authorization server" in (found.revocation or "")
    with site.control.read() as tx:
        (held,) = tx.sql.execute("SELECT refresh FROM managed_connections").fetchone()
        assert tx.sql.execute("SELECT count(*) FROM managed_revocations").fetchone() == (0,)
    assert held is None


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


async def test_a_refused_grant_is_reconnect_needed_and_past_expiry_no_call_is_relayed_f19(
    site: Deployment, tmp_path: Path
) -> None:
    """F19, option C: the registrar's refresh refused for its grant (revoked or expired at
    the authorization server) is ``reconnect_needed``; within the token's life it is still
    served; past it, control relays none of its calls."""
    async with world(tmp_path / "oauth") as place:
        registrar = site.registrar(place)
        await site.connected(place, registrar)
        place.authority.refresh_error = "invalid_grant"
        expires_in(site, 10 * 60)
        await registrar.once()
    found = site.connection().connection
    assert found.state == "reconnect_needed"
    assert "refused the grant" in (found.reason or "")
    (event,) = [e for e in site.records.events(name="notes") if e.operation == "refresh_failed"]
    assert event.detail["failure"] == "invalid_grant"
    # Still within the token's life: served, and its calls relayed.
    assert "notes" not in view(site.control, ["crypto"]).closed
    # Past it: control relays none, its index naming it unavailable for its reason.
    expires_in(site, -1)
    assert "reconnect_needed" in view(site.control, ["crypto"]).closed["notes"]


async def test_a_refresh_in_trouble_is_said_and_tried_again_in_the_window(
    site: Deployment, tmp_path: Path
) -> None:
    """MC-57, option C: trouble that passes (the token endpoint answering 503) is kept and
    shown, the connection still connected, and the refresh made again once its backoff has
    passed (review L-3: each pauses calls, and may make an auth sandbox), not at each poll,
    even past the token's expiry, when control relays none of its calls."""
    async with world(tmp_path / "oauth") as place:
        registrar = site.registrar(place)
        await site.connected(place, registrar)
        place.authority.refresh_error = "transient"
        expires_in(site, 10 * 60)
        await registrar.once()
        assert refreshes(place) == 1
        found = site.connection().connection
        assert (found.state, found.refresh_failure) == ("connected", found.refresh_failure)
        assert "503" in (found.refresh_failure or "")
        expires_in(site, -1)
        assert "could refresh it" in view(site.control, ["crypto"]).closed["notes"]
        await registrar.once()
        assert refreshes(place) == 1  # within its backoff, past expiry too
        failures, after = registrar.backoff["notes"]
        assert failures == 1
        assert after - registrar._now() > 50_000
        place.authority.refresh_error = None
        registrar.backoff["notes"] = (failures, 0)  # the backoff passed
        await registrar.once()
        assert refreshes(place) == 2
        assert "notes" not in registrar.backoff
    found = site.connection().connection
    assert (found.state, found.refresh_failure) == ("connected", None)
    assert found.expires_at is not None
    assert found.expires_at > time.time() * 1000
    assert "notes" not in view(site.control, ["crypto"]).closed


async def test_a_disconnect_revokes_the_grant_then_the_provider_goes_after_the_drain_f20(
    site: Deployment, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """F20, option C: the server held back at once; its calls paused and drained; its
    refresh token revoked at the pinned revocation endpoint (RFC 7009, with its hint); the
    outcome shown; the sealed token overwritten; then, once no connector attaches it, the
    provider deleted."""
    async with world(tmp_path / "oauth") as place:
        registrar = site.registrar(place)
        await site.connected(place, registrar)
        refresh = site.sealed_refresh()
        before = site.connection()
        made = managed.disconnect(site.records, ADMIN, "notes", expected=before.revision)
        assert made.connection.state == "awaiting_connection"
        assert made.revocation_endpoint == f"{ISSUER}/revoke"
        # Held back from every project at once: no owner is given it.
        assert "notes" not in view(site.control, ["crypto"]).served.servers
        # The provider is kept until the grant is revoked...
        assert pending(site.records).removed == ()
        site.paused.clear()
        await registrar.once()
        authority = place.authority
        assert authority.revoked == [refresh]
        assert authority.refresh[refresh].revoked
        (revoked,) = authority.paths("/revoke")
        assert revoked["form"]["token_type_hint"] == "refresh_token"
        assert [call.pause is not None for _, call in site.paused] == [True, False]
        found = site.connection().connection
        assert (found.step, found.revocation) == (
            None, "revoked at the authorization server (RFC 7009)",
        )  # fmt: skip
        with site.control.read() as tx:
            (held,) = tx.sql.execute("SELECT refresh FROM managed_connections").fetchone()
        assert held is None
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
    site.no_value_kept([refresh], caplog)
    with pytest.raises(ControlError, match="not connected"):
        managed.disconnect(site.records, ADMIN, "notes", expected=site.connection().revision)


@pytest.mark.parametrize(
    ("authority", "shown"),
    [
        (FakeAuthority(revocation=False), "names no revocation endpoint"),
        (FakeAuthority(revoke_status=400), "not revoked: the revocation endpoint answered"),
    ],
)
async def test_a_revocation_not_made_is_shown_never_silent(
    site: Deployment, tmp_path: Path, authority: FakeAuthority, shown: str
) -> None:
    async with world(tmp_path / "oauth", authority) as place:
        registrar = site.registrar(place)
        await site.connected(place, registrar)
        managed.disconnect(site.records, ADMIN, "notes", expected=site.connection().revision)
        await registrar.once()
    found = site.connection().connection
    assert found.step is None
    assert shown in (found.revocation or "")


async def test_a_revocation_in_trouble_is_tried_again_then_said(
    site: Deployment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Trouble that passes (a 503) is tried again at each poll for ``REVOKE_TRYING``, the
    provider kept meanwhile, then said as a failure."""
    from sandbox_science.launcher import oauth_registrar

    async with world(tmp_path / "oauth", FakeAuthority(revoke_status=503)) as place:
        registrar = site.registrar(place)
        await site.connected(place, registrar)
        managed.disconnect(site.records, ADMIN, "notes", expected=site.connection().revision)
        await registrar.once()
        assert site.connection().connection.step == "disconnecting"
        with site.control.read() as tx:
            assert credentials_uses(tx.sql, "notes")
        monkeypatch.setattr(oauth_registrar, "REVOKE_TRYING", 0.0)
        await registrar.once()
    found = site.connection().connection
    assert found.step is None
    assert "not revoked" in (found.revocation or "")


async def test_a_removed_servers_grant_is_revoked_as_a_disconnects(
    site: Deployment, tmp_path: Path
) -> None:
    """MC-45, option C: a server removed has its grant revoked with the registration it
    was issued under, which is then dropped."""
    async with world(tmp_path / "oauth") as place:
        registrar = site.registrar(place)
        await site.connected(place, registrar)
        refresh = site.sealed_refresh()
        record = site.records.record("server", "notes")
        site.records.remove(OPERATOR, "server", "notes", expected=record.revision)
        await registrar.once()
        assert place.authority.revoked == [refresh]
    with site.control.read() as tx:
        body, secret, held = tx.sql.execute(
            "SELECT body, secret, refresh FROM managed_connections"
        ).fetchone()
    assert (json.loads(body)["registration"], secret, held) == (None, None, None)


def expires_in(site: Deployment, seconds: float) -> None:
    """The connection's access token of ``notes`` expiring ``seconds`` from now, as control
    keeps it from its token response."""
    with site.control.write() as tx:
        (body,) = tx.sql.execute(
            "SELECT body FROM managed_connections WHERE server='notes'"
        ).fetchone()
        found = json.loads(body)
        found["expires_at"] = int((time.time() + seconds) * 1000)
        tx.sql.execute(
            "UPDATE managed_connections SET revision=revision+1, body=? WHERE server='notes'",
            (json.dumps(found),),
        )


def refreshes(place: World) -> int:
    return sum(
        1
        for asked in place.authority.paths("/token")
        if asked["form"]["grant_type"] == "refresh_token"
    )


async def test_a_reconnect_installs_the_new_grant_and_revokes_the_old(
    site: Deployment, tmp_path: Path
) -> None:
    """MC-58, option C: a reconnect is a new flow; its access token updates the provider
    onto its stable placeholder, so that no connector is attached again; its refresh token
    replaces the old, sealed; and the old grant is queued, then revoked at the next poll."""
    async with world(tmp_path / "oauth") as place:
        registrar = site.registrar(place)
        await site.connected(place, registrar)
        old = site.sealed_refresh()
        first = site.gateway()["provider_values"]["ss-mcp-notes"][ACCESS_KEY]
        await site.reconnected(place, registrar)
        assert site.connection().connection.revoking == 1
        await registrar.once()  # the old grant's revocation
        authority = place.authority
    gateway = site.gateway()
    assert gateway["provider_values"]["ss-mcp-notes"][ACCESS_KEY] != first
    assert gateway["placeholder_epochs"]["ss-mcp-notes"] == 1  # one placeholder kept
    assert authority.revoked == [old]
    assert authority.refresh[old].revoked
    new = site.sealed_refresh()
    assert new != old
    assert not authority.refresh[new].revoked
    found = site.connection().connection
    assert found.state == "connected"
    assert "old grant was revoked" in (found.revocation or "")
    assert [e.operation for e in site.records.events(name="notes")].count("reconnect") == 1


async def test_the_calls_go_on_once_the_update_is_applied_with_the_tokens_expiry(
    site: Deployment, tmp_path: Path
) -> None:
    """Lab F22: the registrar pushes the refreshed token alone, with its expiry, and its
    ``--wait`` returns once the sandboxes applied it, when the connections that carried
    the old token are already closed: the server's calls stay paused until then, and go on
    at once, with no hold past it."""
    async with world(tmp_path / "oauth") as place:
        await site.connected(place, site.registrar(place))
        state = site.gateway()
        site.fake.write_text(json.dumps({**state, "apply_delay": 1.0}))
        registrar = site.registrar(place)
        expires_in(site, 10 * 60)
        site.paused.clear()
        site.paused_at.clear()
        await registrar.once()
        assert refreshes(place) == 1
    assert [call.pause is not None for _, call in site.paused] == [True, False]
    paused, resumed = site.paused_at
    gateway = site.gateway()
    applied = gateway["applied_at"]["ss-mcp-notes"]
    assert paused < applied - 1.0  # paused before the update, through its wait
    assert applied <= resumed < applied + 2.0  # at once after it: no hold
    expires = site.connection().connection.expires_at
    assert expires is not None
    assert gateway["expiries"]["ss-mcp-notes"] == {ACCESS_KEY: expires // 1000 * 1000}
    journal = site.journal.read_text()
    assert journal.count("provider update ss-mcp-notes OAUTH_ACCESS_TOKEN\n") == 1
    assert journal.count("provider expiry ss-mcp-notes OAUTH_ACCESS_TOKEN\n") == 1
    assert gateway["placeholder_epochs"]["ss-mcp-notes"] == 1  # one placeholder kept
    assert any("refreshed at a quiet moment" in said for said in site.said)


async def test_a_provider_of_another_profile_is_not_refreshed_onto(
    site: Deployment, tmp_path: Path
) -> None:
    """A refreshed token goes onto the stable placeholder of the registrar's own profile
    alone: a provider of another profile (an ordinary credential, whose running processes
    keep the old value) is ``reconnect_needed``, and no refresh token is spent for it."""
    async with world(tmp_path / "oauth") as place:
        registrar = site.registrar(place)
        await site.connected(place, registrar)
        state = site.gateway()
        state["provider_types"]["ss-mcp-notes"] = "ss-mcp-0123456789abcdef01234567"
        site.fake.write_text(json.dumps(state))
        expires_in(site, 10 * 60)
        site.paused.clear()
        await registrar.once()
        assert refreshes(place) == 0
    assert site.paused == []
    assert "provider update" not in site.journal.read_text()
    found = site.connection().connection
    assert found.state == "reconnect_needed"
    assert "another profile" in (found.reason or "")


async def test_a_token_is_refreshed_at_a_quiet_moment_in_its_window(
    site: Deployment, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """MC-57 with labs F21 and F22, option C: new calls paused, none in flight, the refresh
    made with the sealed refresh token and the provider updated onto its stable
    placeholder, the calls resumed once the update is applied; no connector attached
    again; the new expiry kept, and the refresh token the server issued in place of the
    old kept sealed."""
    caplog.set_level(logging.DEBUG)
    async with world(tmp_path / "oauth") as place:
        await site.connected(place, site.registrar(place))
        old = site.sealed_refresh()
        registrar = site.registrar(place)
        expires_in(site, 10 * 60)  # within the quiet window, before the forced point
        site.paused.clear()
        await registrar.once()
        authority = place.authority
        assert refreshes(place) == 1
    asked = [(server, call.pause is not None) for server, call in site.paused]
    assert asked == [("notes", True), ("notes", False)]  # paused, then resumed
    gateway = site.gateway()
    assert site.journal.read_text().count("provider update ss-mcp-notes") == 1
    assert gateway["placeholder_epochs"]["ss-mcp-notes"] == 1
    found = site.connection().connection
    assert found.expires_at is not None
    assert found.expires_at > (time.time() + 30 * 60) * 1000
    new = site.sealed_refresh()
    assert new != old
    assert old not in authority.refresh  # rotated: the old is spent
    (access,) = [token for token, grant in authority.access.items() if not grant.revoked][-1:]
    assert (
        gateway["provider_values"]["ss-mcp-notes"][ACCESS_KEY]
        == hashlib.sha256(access.encode()).hexdigest()
    )
    # Every refresh moves the expiry: no event.
    assert next(e.operation for e in site.records.events(name="notes")) == "exchanged"
    site.no_value_kept([old, new, access], caplog)


async def test_a_refresh_that_issues_no_new_refresh_token_keeps_the_old(
    site: Deployment, tmp_path: Path
) -> None:
    async with world(tmp_path / "oauth", FakeAuthority(rotate_refresh=False)) as place:
        await site.connected(place, site.registrar(place))
        old = site.sealed_refresh()
        expires_in(site, 10 * 60)
        await site.registrar(place).once()
        assert refreshes(place) == 1
    assert site.sealed_refresh() == old
    assert site.connection().connection.refreshed_at is not None


@pytest.mark.parametrize("seconds", [10 * 60, 2 * 60])
async def test_a_refresh_whose_report_was_lost_is_told_again_not_made_twice(
    site: Deployment, tmp_path: Path, seconds: float
) -> None:
    """The server replaces the refresh token at each use: a refresh whose report control
    did not take is remembered and told again, not made a second time with the spent
    token, within its gap or (2 minutes before expiry) past it, the server's jobs of the
    poll it is told at waiting for the next."""
    async with world(tmp_path / "oauth") as place:
        await site.connected(place, site.registrar(place))
        registrar = site.registrar(place)
        expires_in(site, seconds)
        told = site.connection_report
        lost = [True]

        def flaky(server: str, report: Any) -> None:
            if lost and report.kind == "refresh":
                lost.clear()
                raise LauncherError("control did not answer")
            told(server, report)

        site.connection_report = flaky  # type: ignore[method-assign]
        await registrar.once()
        assert refreshes(place) == 1
        await registrar.once()
        assert refreshes(place) == 1  # told again, not made again
        authority = place.authority
    held = site.sealed_refresh()
    assert held in authority.refresh
    assert not authority.refresh[held].revoked


async def test_a_lost_refresh_report_is_told_again_with_its_provider_gone(
    site: Deployment, tmp_path: Path
) -> None:
    """A refresh whose report control did not take is told before the provider is checked:
    control then holds the grant's current refresh token, which the reconnect a missing
    provider asks revokes, rather than the spent one."""
    async with world(tmp_path / "oauth") as place:
        await site.connected(place, site.registrar(place))
        registrar = site.registrar(place)
        expires_in(site, 10 * 60)
        told = site.connection_report

        def lost(server: str, report: Any) -> None:
            if report.kind == "refresh":
                raise LauncherError("control did not answer")
            told(server, report)

        site.connection_report = lost  # type: ignore[method-assign]
        await registrar.once()
        assert refreshes(place) == 1
        site.connection_report = told  # type: ignore[method-assign]
        state = site.gateway()
        state["providers"] = [p for p in state["providers"] if p != "ss-mcp-notes"]
        site.fake.write_text(json.dumps(state))
        await registrar.once()  # the lost report told
        held = site.sealed_refresh()
        assert held in place.authority.refresh
        assert not place.authority.refresh[held].revoked  # the current grant's token
        assert site.connection().connection.state == "connected"
        await registrar.once()  # then the provider found missing
    assert site.connection().connection.state == "reconnect_needed"
    assert refreshes(place) == 1


async def test_a_reconnect_in_the_quiet_window_is_not_refreshed_with_the_grant_it_replaced(
    site: Deployment, tmp_path: Path
) -> None:
    """The poll that installs a reconnect's grant and revokes the old refreshes nothing:
    a refresh with the old grant, revoked, would make the new connection
    ``reconnect_needed`` (or, with no revocation endpoint, put the old grant's token back)."""
    async with world(tmp_path / "oauth") as place:
        registrar = site.registrar(place)
        await site.connected(place, registrar)
        old = site.sealed_refresh()
        expires_in(site, 10 * 60)  # the old token in the quiet window
        await site.reconnected(place, registrar)
        await registrar.once()  # the old grant's revocation
        assert refreshes(place) == 0
        authority = place.authority
    assert site.connection().connection.state == "connected"
    assert authority.revoked == [old]
    new = site.sealed_refresh()
    assert new != old
    assert not authority.refresh[new].revoked


def lose_refreshes(site: Deployment) -> Callable[[], None]:
    """Control taking no refresh report, until the function returned is called."""
    told = site.connection_report

    def lost(server: str, report: Any) -> None:
        if report.kind == "refresh":
            raise LauncherError("control did not answer")
        told(server, report)

    site.connection_report = lost  # type: ignore[method-assign]

    def heal() -> None:
        site.connection_report = told  # type: ignore[method-assign]

    return heal


async def test_a_refresh_lost_as_a_disconnect_came_has_its_new_token_revoked(
    site: Deployment, tmp_path: Path
) -> None:
    """The server replaced the refresh token, and control did not take the report before
    an admin disconnected: the registrar tells it first, and the revocation is given the
    token the server issued, not the one it spent, which revoking would leave the grant
    live."""
    async with world(tmp_path / "oauth") as place:
        registrar = site.registrar(place)
        await site.connected(place, registrar)
        old = site.sealed_refresh()
        expires_in(site, 10 * 60)
        heal = lose_refreshes(site)
        await registrar.once()
        assert refreshes(place) == 1
        heal()
        managed.disconnect(site.records, ADMIN, "notes", expected=site.connection().revision)
        await registrar.once()  # the lost refresh told
        await registrar.once()  # the revocation
        authority = place.authority
    (issued,) = authority.refresh
    assert issued != old
    assert authority.revoked == [issued]
    assert authority.refresh[issued].revoked
    found = site.connection().connection
    assert found.revocation == "revoked at the authorization server (RFC 7009)"


async def test_a_refresh_lost_before_a_reconnect_has_its_new_token_revoked_after_it(
    site: Deployment, tmp_path: Path
) -> None:
    """As at a disconnect: the reconnect's exchange waits a poll for the lost refresh to be
    told, then queues the token the server issued in place of the one control held, and it
    is revoked at the next."""
    async with world(tmp_path / "oauth") as place:
        registrar = site.registrar(place)
        await site.connected(place, registrar)
        expires_in(site, 10 * 60)
        heal = lose_refreshes(site)
        await registrar.once()
        heal()
        (issued,) = place.authority.refresh
        await site.reconnected(place, registrar)  # the lost refresh told
        assert site.connection().connection.step == "exchanging"
        await registrar.once()  # the exchange
        await registrar.once()  # the old grant's revocation
        authority = place.authority
    assert authority.revoked == [issued]
    assert site.connection().connection.state == "connected"
    assert site.sealed_refresh() not in (issued,)


@pytest.mark.parametrize("reconnect", [False, True])
async def test_a_disconnect_during_an_exchange_has_the_grant_it_got_revoked(
    site: Deployment, tmp_path: Path, reconnect: bool
) -> None:
    """Review M-1: an admin disconnects after the job asked to spend the code: the job
    installs the grant it got and reports it, which control then queues, as no connection
    takes it; the next poll revokes it beside the connection's own, and the disconnect
    says which grant came to what."""
    async with world(tmp_path / "oauth") as place:
        registrar = site.registrar(place)
        if reconnect:
            await site.connected(place, registrar)
        old = site.sealed_refresh() if reconnect else None
        answered = site.connections
        asked = [0]

        def disconnecting() -> Any:
            found = answered()
            if found.exchange:
                asked[0] += 1
                if asked[0] == 2:  # the job's spend check: yes, then the disconnect
                    managed.disconnect(
                        site.records, ADMIN, "notes", expected=site.connection().revision
                    )
            return found

        site.connections = disconnecting  # type: ignore[method-assign]
        if reconnect:
            await site.reconnected(place, registrar)
        else:
            await site.connected(place, registrar)
        site.connections = answered  # type: ignore[method-assign]
        found = site.connection().connection
        assert (found.step, found.revoking) == ("disconnecting", 1)
        await registrar.once()  # the disconnect's revocation, and the queued grant's
        authority = place.authority
    issued = [token for token in authority.refresh if token != old]
    (new,) = issued
    assert authority.refresh[new].revoked
    assert set(authority.revoked) == ({new, old} if old else {new})
    found = site.connection().connection
    assert (found.state, found.step, found.revoking) == ("awaiting_connection", None, 0)
    assert "the grant an exchange got that the connection did not take was revoked" in (
        found.revocation or ""
    )
    with site.control.read() as tx:
        (held,) = tx.sql.execute("SELECT refresh FROM managed_connections").fetchone()
    assert held is None


async def test_a_refresh_stopped_at_its_push_keeps_the_token_issued(
    site: Deployment, tmp_path: Path
) -> None:
    """Review L-2: the job hands the registrar the new refresh token, sealed, before it
    updates the provider; a job stopped then (here past its bound, the gateway's update
    hanging) loses no grant: the registrar kept it, and tells control at the next poll."""
    async with world(tmp_path / "oauth") as place:
        await site.connected(place, site.registrar(place))
        old = site.sealed_refresh()
        state = site.gateway()
        site.fake.write_text(json.dumps({**state, "apply_delay": 30}))
        registrar = site.registrar(place, timeout=8.0)
        expires_in(site, 10 * 60)
        await registrar.once()  # its bound passes during the update: it is killed
        assert refreshes(place) == 1
        assert site.sealed_refresh() == old  # control was not told yet
        kept = json.loads(memory_file(site.key_file.parent).read_text())
        assert "notes" in kept["refreshes"]
        state = site.gateway()
        site.fake.write_text(json.dumps({**state, "apply_delay": 0}))
        await registrar.once()  # told first; nothing else of it this poll
        authority = place.authority
    (issued,) = authority.refresh
    assert issued != old
    assert site.sealed_refresh() == issued
    assert not authority.refresh[issued].revoked
    assert json.loads(memory_file(site.key_file.parent).read_text())["refreshes"] == {}
    assert refreshes(place) == 1


async def test_no_grant_stays_in_the_registrars_memory_once_control_took_it(
    site: Deployment, tmp_path: Path
) -> None:
    """Review L-6: a report is kept only until control takes it; the file is rewritten
    then, what it held overwritten."""
    async with world(tmp_path / "oauth") as place:
        registrar = site.registrar(place)
        await site.connected(place, registrar)
        refresh = site.sealed_refresh()
        managed.disconnect(site.records, ADMIN, "notes", expected=site.connection().revision)
        await registrar.once()
    remembered = memory_file(site.key_file.parent).read_text()
    assert Memory.model_validate_json(remembered) == Memory()
    with site.control.read() as tx:
        (held,) = tx.sql.execute("SELECT refresh FROM managed_connections").fetchone()
    assert held is None
    assert refresh not in remembered


async def test_a_report_control_refuses_has_its_grant_revoked_by_the_registrar(
    site: Deployment, tmp_path: Path
) -> None:
    """A report control will never take (409: an attempt it does not know) holds a grant
    no connection holds: the registrar revokes it, says so, and forgets the report."""
    async with world(tmp_path / "oauth") as place:
        registrar = site.registrar(place)
        await site.connected(place, registrar)
        held = site.connection().connection
        assert held.registration is not None
        with site.control.read() as tx:
            (sealed,) = tx.sql.execute("SELECT refresh FROM managed_connections").fetchone()
        grant = Envelope.model_validate_json(sealed)
        stray = Exchange(
            attempt="f" * 32,
            report=managed_exchanged("f" * 32, grant),
            registration=held.registration,
            since=registrar._now(),
        )
        registrar._remember(Memory(servers={"notes": stray}))
        await registrar.once()
        authority = place.authority
    (token,) = authority.refresh
    assert authority.revoked == [token]
    assert any("control did not take a report holding a grant" in said for said in site.said)
    # Third review, 6: what came of it is told control, which shows it with the connection.
    found = site.connection().connection
    assert "a grant whose report control could not take was revoked" in (found.revocation or "")
    (event,) = [e for e in site.records.events(name="notes") if e.operation == "revoked"]
    assert event.detail["grant"] == "orphan"
    assert Memory.model_validate_json(memory_file(site.key_file.parent).read_text()) == Memory()


def managed_exchanged(attempt: str, grant: Envelope) -> Exchanged:
    return Exchanged(attempt=attempt, outcome="connected", scopes=("notes:read",), refresh=grant)


async def test_no_sandbox_and_no_pause_while_the_token_endpoint_is_no_auth_host(
    site: Deployment, tmp_path: Path
) -> None:
    """Review L-3: a refresh whose token endpoint is not an auth host now fails as trouble
    that passes before anything is made: no auth sandbox, no pause, no request."""
    async with world(tmp_path / "oauth") as place:
        await site.connected(place, site.registrar(place))
        registrar = site.registrar(place, hosts=frozenset({SERVER_HOST}))
        expires_in(site, 10 * 60)
        site.paused.clear()
        await registrar.once()
        assert refreshes(place) == 0
    assert site.paused == []
    found = site.connection().connection
    assert (found.state, found.refresh_failure) == (
        "connected", "the token endpoint is not among the auth hosts now",
    )  # fmt: skip
    assert registrar.backoff["notes"][0] == 1


async def test_the_pause_is_held_while_the_job_runs(site: Deployment, tmp_path: Path) -> None:
    """Review L-7: the server's pause is renewed while its refresh's job runs, so no call
    goes on before the job returns, however long the gateway's update takes."""
    async with world(tmp_path / "oauth") as place:
        await site.connected(place, site.registrar(place))
        state = site.gateway()
        site.fake.write_text(json.dumps({**state, "apply_delay": 1.5}))
        registrar = site.registrar(place, renew=0.3)
        expires_in(site, 10 * 60)
        site.paused.clear()
        site.paused_at.clear()
        await registrar.once()
        assert refreshes(place) == 1
    pauses = [call.pause is not None for _, call in site.paused]
    assert pauses[0]
    assert not pauses[-1]
    assert pauses.count(True) >= 3  # renewed while the update waited for its apply
    applied = site.gateway()["applied_at"]["ss-mcp-notes"]
    assert site.paused_at[-1] >= applied  # resumed after the update returned


async def test_a_quiet_attempt_waits_for_calls_in_flight_and_tries_again_later(
    site: Deployment, tmp_path: Path
) -> None:
    async with world(tmp_path / "oauth") as place:
        await site.connected(place, site.registrar(place))
        registrar = site.registrar(place, drain=0.5)
        expires_in(site, 10 * 60)
        site.paused.clear()
        site.in_flight = [1] * 50  # a call that does not end
        await registrar.once()
        assert refreshes(place) == 0
        assert site.paused[-1][1].resume  # its calls go on
        assert any("stayed in flight" in said for said in site.said)
        site.in_flight = []
        await registrar.once()  # the next poll, quiet now
        assert refreshes(place) == 1


@pytest.mark.parametrize("seconds", [3.5 * 60, 2 * 60, -60])
async def test_near_or_past_its_expiry_the_token_is_refreshed_whatever_is_in_flight(
    site: Deployment, tmp_path: Path, seconds: float
) -> None:
    """From ``FORCED`` before expiry, and within ``LEFT`` of it or past it, whatever the
    gap: nothing else refreshes it."""
    async with world(tmp_path / "oauth") as place:
        await site.connected(place, site.registrar(place))
        registrar = site.registrar(place, drain=30)
        registrar.rotated_at["notes"] = registrar._now()  # within the gap
        expires_in(site, seconds)
        site.in_flight = [3] * 50
        started = time.monotonic()
        await registrar.once()
        if seconds > 3 * 60:
            assert refreshes(place) == 0  # within the gap, outside the margin
            return
        assert refreshes(place) == 1
        assert time.monotonic() - started < 25  # no wait for what is in flight
        assert site.paused[-1][1].resume
    expires = site.connection().connection.expires_at
    assert expires is not None
    assert expires > time.time() * 1000


async def test_outside_the_window_the_registrar_leaves_the_token_alone(
    site: Deployment, tmp_path: Path
) -> None:
    async with world(tmp_path / "oauth") as place:
        await site.connected(place, site.registrar(place))
        registrar = site.registrar(place)
        expires_in(site, 30 * 60)
        site.paused.clear()
        await registrar.once()
        assert refreshes(place) == 0
    assert site.paused == []


async def test_a_short_lived_token_is_refreshed_no_sooner_than_its_gap(
    site: Deployment, tmp_path: Path
) -> None:
    async with world(tmp_path / "oauth", FakeAuthority(lifetime=10 * 60)) as place:
        await site.connected(place, site.registrar(place))
        registrar = site.registrar(place)
        await registrar.once()  # its token is in the window at once
        await registrar.once()  # its new token too, within the gap: still one
        assert refreshes(place) == 1


async def test_a_401_has_the_token_refreshed_once_and_a_refused_grant_is_reconnect_needed(
    site: Deployment, tmp_path: Path
) -> None:
    """MC-58: a call answered 401 has the registrar refresh once at its next quiet moment,
    outside any window; a refresh then refused is ``reconnect_needed``."""
    async with world(tmp_path / "oauth") as place:
        await site.connected(place, site.registrar(place))
        registrar = site.registrar(place)
        managed.trouble(site.control, "crypto", "notes", "unauthorized")
        place.authority.refresh_error = "invalid_grant"
        await registrar.once()
    assert [asked.pause is not None for _, asked in site.paused] == [True, False]  # drained
    found = site.connection().connection
    assert found.state == "reconnect_needed"
    assert "refused the grant" in (found.reason or "")


async def test_a_401_after_the_refresh_it_asked_is_reconnect_needed_with_no_more(
    site: Deployment, tmp_path: Path
) -> None:
    """Review M3: a 401's refresh is made once, at a quiet moment; the server refusing the
    new token too makes the connection ``reconnect_needed``, and no refresh repeats."""
    async with world(tmp_path / "oauth") as place:
        await site.connected(place, site.registrar(place))
        registrar = site.registrar(place)
        managed.trouble(site.control, "crypto", "notes", "unauthorized")
        await registrar.once()
        assert refreshes(place) == 1
        assert not any(job.rotate for job in managed.jobs(site.records).watch)
        assert site.connection().connection.state == "connected"
        managed.trouble(site.control, "crypto", "notes", "unauthorized")
        found = site.connection().connection
        assert found.state == "reconnect_needed"
        await registrar.once()
        assert refreshes(place) == 1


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
