# SPDX-License-Identifier: MIT
"""A managed ``oauth`` server's connection in the control store
(docs/specs/managed-connectors-and-skills.md, MC-51 to MC-60): the attempt and its
callback's checks, what is sealed and cleared, the registrar's jobs and reports, the scope
and reconnect states, and disconnect. The registrar's own part is the launcher's tests'
(``test_oauth_connections``)."""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from sandbox_science.contracts import sealing
from sandbox_science.contracts.oauth import (
    ACCESS_KEY,
    Discovered,
    Exchanged,
    Refreshed,
    Registration,
    Unrefreshed,
    open_value,
    seal_value,
)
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
from sandbox_science.orchestrator.managed.credentials import pending, record_key, uses

ADMIN = Actor(way="app", name="carol", sub="sub-carol", admin=True)
MEMBER = Actor(way="app", name="bob", sub="sub-bob", admin=False)
OPERATOR = Actor(way="cli", name="andy")
CALLBACK = "https://ws.example.test/oauth/callback"
URL = "https://mcp.example.test/mcp"
CODE = "test-secret-code-0123456789"
REGISTRATION = Registration(
    issuer="https://auth.example.test",
    authorization_endpoint="https://auth.example.test/authorize?tenant=t1",
    token_endpoint="https://auth.example.test/token",
    revocation_endpoint="https://auth.example.test/revoke",
    resource=URL,
    scopes=("notes:read",),
    iss_required=True,
    auth_method="none",
    client_id="client-1",
    redirect_uri=CALLBACK,
)


class Store:
    def __init__(self, tmp_path: Path) -> None:
        self.state = tmp_path / "state"
        self.control = ControlStore(store_path(self.state))
        self.records = ManagedRecords(self.control)
        self.key = sealing.generate("research/atlas-test")
        record_key(self.state, sealing.public(self.key))
        self.records.add(OPERATOR, "server", "notes", Server(url=URL, auth="oauth"))

    def connection(self) -> managed.Shown:
        return managed.connection(self.records, "notes")

    def registered(self, registration: Registration = REGISTRATION) -> managed.Shown:
        """A connect, and the registrar's discovery of ``registration``."""
        found = self.connection()
        made = managed.connect(
            self.records, ADMIN, "notes", expected=found.revision, callback=CALLBACK
        )
        discovery = made.shown.connection.discovery
        assert discovery is not None
        said = Discovered(write=discovery, outcome="registered", registration=registration)
        return managed.report(self.records, "notes", said)

    def attempt(self, scopes: tuple[str, ...] = ()) -> tuple[managed.Started, dict[str, str]]:
        made = managed.connect(
            self.records, ADMIN, "notes", expected=self.connection().revision, callback=CALLBACK,
            scopes=scopes,
        )  # fmt: skip
        assert made.url is not None
        return made, {k: v[0] for k, v in parse_qs(urlsplit(made.url).query).items()}

    def exchanged(self, scopes: tuple[str, ...] = ("notes:read",)) -> managed.Shown:
        """An attempt signed in, called back and exchanged."""
        made, query = self.attempt()
        managed.callback(self.records, ADMIN, query["state"], code=CODE, iss=REGISTRATION.issuer)
        (job,) = managed.jobs(self.records).exchange  # as the registrar asks it
        attempt = made.shown.connection.attempt
        assert job.attempt == attempt
        said = Exchanged(attempt=job.attempt, outcome="connected", scopes=scopes, expires_at=10**13)
        return managed.report(self.records, "notes", said)

    def rows(self, table: str) -> list[sqlite3.Row]:
        with sqlite3.connect(store_path(self.state)) as db:
            db.row_factory = sqlite3.Row
            return db.execute(f"SELECT * FROM {table}").fetchall()


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path)


def test_a_first_connect_asks_a_discovery_and_only_an_admin_or_the_operator_may(
    store: Store,
) -> None:
    with pytest.raises(ControlError, match="admins"):
        managed.connect(store.records, MEMBER, "notes", expected=0, callback=CALLBACK)
    made = managed.connect(store.records, ADMIN, "notes", expected=0, callback=CALLBACK)
    assert made.url is None
    found = made.shown.connection
    assert (found.state, found.step, found.redirect_uri) == ("connecting", "discovering", CALLBACK)
    (job,) = managed.jobs(store.records).discover
    assert (job.server, job.url, job.redirect_uri, job.write) == (
        "notes", URL, CALLBACK, found.discovery,
    )  # fmt: skip
    # A stale revision is a conflict that changes nothing.
    with pytest.raises(ControlError, match="revision"):
        managed.connect(store.records, OPERATOR, "notes", expected=0, callback=CALLBACK)
    refused = [e for e in store.records.events(name="notes") if e.outcome == "refused"]
    assert {e.actor.name for e in refused} == {"bob", "andy"}


@pytest.mark.parametrize(
    ("server", "match"),
    [
        (Server(auth="oauth"), "names no https URL"),
        (Server(url=URL, auth="oauth", provider="operators-provider"), "adopts a provider"),
        (Server(url=URL, auth="none"), "not an oauth server"),
    ],
)
def test_a_server_that_cannot_be_connected_is_refused(
    store: Store, server: Server, match: str
) -> None:
    store.records.add(OPERATOR, "server", "other", server)
    with pytest.raises(ControlError, match=match):
        managed.connect(store.records, OPERATOR, "other", expected=0, callback=CALLBACK)


def test_a_redirect_uri_that_is_not_the_workspaces_callback_is_refused(store: Store) -> None:
    for wrong in (
        "https://evil.example.test/steal",
        "http://ws.example.test/oauth/callback",
        CALLBACK + "?x=1",
    ):
        with pytest.raises(ControlError, match="callback"):
            managed.connect(store.records, ADMIN, "notes", expected=0, callback=wrong)


def test_an_attempt_asks_s256_resource_and_scopes_and_keeps_its_state_as_a_digest_alone(
    store: Store,
) -> None:
    store.registered()
    made, query = store.attempt()
    assert urlsplit(made.url or "").path == "/authorize"
    assert query["tenant"] == "t1"  # the endpoint's own query, kept
    assert query["response_type"] == "code"
    assert query["code_challenge_method"] == "S256"
    assert (query["client_id"], query["redirect_uri"], query["resource"], query["scope"]) == (
        "client-1", CALLBACK, URL, "notes:read",
    )  # fmt: skip
    state, challenge = query["state"], query["code_challenge"]
    assert len(state) >= 43
    (row,) = store.rows("managed_attempts")
    assert row["state_sha256"] == hashlib.sha256(state.encode()).hexdigest()
    assert state not in json.dumps([dict(r) for r in store.rows("managed_attempts")])
    assert state not in json.dumps([e.model_dump(mode="json") for e in store.records.events()])
    # The verifier, sealed to the registrar's key for this attempt alone, is the challenge's.
    sealed = sealing.Envelope.model_validate_json(row["verifier"])
    attempt = made.shown.connection.attempt
    assert attempt is not None
    bound = REGISTRATION.bound(store.key.deployment, "notes", attempt, "verifier", sealed.sealed_at)
    verifier = open_value(store.key, sealed, bound)
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    assert digest.decode() == challenge
    assert 43 <= len(verifier) <= 128
    # The answer shows the attempt's initiator, never its URL.
    shown = json.dumps(store.connection().model_dump(mode="json"))
    assert state not in shown
    assert "code_challenge" not in shown
    assert store.connection().attempt == {
        "by": "carol", "way": "app", "expires": row["expires"], "outcome": "open",
    }  # fmt: skip


def test_the_callback_is_taken_once_in_an_admins_session_for_its_own_open_attempt(
    store: Store,
) -> None:
    store.registered()
    made, query = store.attempt()
    state = query["state"]
    with pytest.raises(ControlError, match="admins"):
        managed.callback(store.records, MEMBER, state, code=CODE, iss=REGISTRATION.issuer)
    assert store.connection().connection.step == "signing_in"
    with pytest.raises(ControlError, match="no attempt"):
        managed.callback(store.records, ADMIN, "test-not-a-state", code=CODE)
    taken = managed.callback(store.records, OPERATOR, state, code=CODE, iss=REGISTRATION.issuer)
    assert taken.connection.step == "exchanging"
    # Used once.
    with pytest.raises(ControlError, match="taken"):
        managed.callback(store.records, ADMIN, state, code=CODE, iss=REGISTRATION.issuer)
    (row,) = store.rows("managed_attempts")
    sealed = sealing.Envelope.model_validate_json(row["code"])
    attempt = made.shown.connection.attempt
    assert attempt is not None
    bound = REGISTRATION.bound(store.key.deployment, "notes", attempt, "code", sealed.sealed_at)
    assert open_value(store.key, sealed, bound) == CODE
    assert CODE not in json.dumps([dict(r) for r in store.rows("managed_attempts")])
    assert json.loads(row["completed_by"])["name"] == "andy"
    events = [(e.operation, e.outcome, e.actor.name) for e in store.records.events(name="notes")]
    assert ("callback", "refused", "bob") in events
    assert ("callback", "done", "andy") in events


def test_a_superseded_or_expired_attempts_state_is_refused(store: Store) -> None:
    store.registered()
    _, first = store.attempt()
    made, second = store.attempt()
    with pytest.raises(ControlError, match="taken, or it ended"):
        managed.callback(store.records, ADMIN, first["state"], code=CODE, iss=REGISTRATION.issuer)
    (old,) = [r for r in store.rows("managed_attempts") if r["outcome"] == "failed"]
    assert old["verifier"] is None
    with store.control.write() as tx:
        # Its ten minutes passed (the expiry is the attempt's own, which no update moves).
        past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat(timespec="seconds")
        tx.sql.execute("DROP TRIGGER managed_attempts_forward")
        tx.sql.execute("UPDATE managed_attempts SET expires=? WHERE outcome='open'", (past,))
    with pytest.raises(ControlError, match="expired"):
        managed.callback(store.records, ADMIN, second["state"], code=CODE, iss=REGISTRATION.issuer)
    managed.jobs(store.records)  # the sweep ends it
    found = store.connection().connection
    assert (found.state, found.step, found.attempt) == ("awaiting_connection", None, None)
    assert "ten minutes" in (found.reason or "")
    assert made.shown.connection.attempt in {r["attempt"] for r in store.rows("managed_attempts")}


def test_the_callback_names_its_issuer_when_the_server_says_it_does(store: Store) -> None:
    """RFC 9207: an ``iss`` that is not the attempt's authorization server's is refused, and
    so is none when its metadata says it names itself."""
    store.registered()
    _, query = store.attempt()
    with pytest.raises(ControlError, match="RFC 9207"):
        managed.callback(store.records, ADMIN, query["state"], code=CODE, iss="https://evil.test")
    with pytest.raises(ControlError, match="RFC 9207"):
        managed.callback(store.records, ADMIN, query["state"], code=CODE)
    assert store.connection().connection.step == "signing_in"


def test_an_error_answer_ends_the_attempt_without_repeating_its_description(
    store: Store,
) -> None:
    store.registered()
    _, query = store.attempt()
    managed.callback(
        store.records, ADMIN, query["state"], error="access_denied", iss=REGISTRATION.issuer
    )
    found = store.connection().connection
    assert (found.state, found.step) == ("awaiting_connection", None)
    assert found.reason == "the authorization server answered access_denied"
    _, again = store.attempt()
    managed.callback(
        store.records, ADMIN, again["state"], error="<script>", iss=REGISTRATION.issuer
    )
    assert "<script>" not in (store.connection().connection.reason or "")


def test_the_exchange_job_carries_the_sealed_values_and_its_report_clears_them(
    store: Store,
) -> None:
    store.registered()
    made, query = store.attempt()
    managed.callback(store.records, ADMIN, query["state"], code=CODE, iss=REGISTRATION.issuer)
    (job,) = managed.jobs(store.records).exchange
    assert (job.provider, job.registration, job.scopes) == (
        "ss-mcp-notes", REGISTRATION, ("notes:read",),
    )  # fmt: skip
    # Recorded as the registrar's before it can write it, as an envelope's provider is.
    assert [r["provider"] for r in store.rows("managed_providers")] == ["ss-mcp-notes"]
    with pytest.raises(ControlError, match="not exchanging"):
        managed.report(
            store.records,
            "notes",
            Exchanged(attempt="f" * 32, outcome="connected", scopes=("notes:read",)),
        )
    attempt = made.shown.connection.attempt
    assert attempt is not None
    said = Exchanged(attempt=attempt, outcome="connected", scopes=("notes:read",), expires_at=1)
    found = managed.report(store.records, "notes", said).connection
    assert (found.state, found.scopes, found.expires_at) == ("connected", ("notes:read",), 1)
    (row,) = store.rows("managed_attempts")
    assert (row["outcome"], row["verifier"], row["code"]) == ("done", None, None)
    assert managed.jobs(store.records).exchange == ()
    # Served to the owners as a bearer token in Authorization, from ss-mcp-notes.
    store.records.add(OPERATOR, "project", "crypto", Project())
    store.records.add(OPERATOR, "assignment", "crypto/notes", Assignment())
    served = view(store.control, ["crypto"]).served
    assert served.servers["notes"].headers == {"Authorization": ACCESS_KEY}
    assert served.servers["notes"].scheme == "Bearer"
    assert served.projects == {"crypto": ("notes",)}


def test_a_failed_exchange_with_a_refused_client_registers_anew(store: Store) -> None:
    store.registered()
    made, query = store.attempt()
    managed.callback(store.records, ADMIN, query["state"], code=CODE, iss=REGISTRATION.issuer)
    attempt = made.shown.connection.attempt
    assert attempt is not None
    said = Exchanged(
        attempt=attempt, outcome="failed", reason="invalid_client", refused_client=True,
        revoked="not_named",
    )  # fmt: skip
    found = managed.report(store.records, "notes", said).connection
    assert (found.state, found.refused_client) == ("awaiting_connection", True)
    again = managed.connect(
        store.records, ADMIN, "notes", expected=store.connection().revision, callback=CALLBACK
    )
    assert again.url is None
    assert again.shown.connection.step == "discovering"


def test_a_registration_for_another_callback_is_made_again(store: Store) -> None:
    store.registered()
    made = managed.connect(
        store.records, ADMIN, "notes", expected=store.connection().revision,
        callback="http://127.0.0.1:8200/oauth/callback",
    )  # fmt: skip
    assert made.url is None
    assert made.shown.connection.step == "discovering"
    discovery = made.shown.connection.discovery
    assert discovery is not None
    # The registrar's answer for another redirect URI is refused.
    with pytest.raises(ControlError, match="another redirect URI"):
        managed.report(
            store.records,
            "notes",
            Discovered(write=discovery, outcome="registered", registration=REGISTRATION),
        )
    with pytest.raises(ControlError, match="not server notes's now"):
        managed.report(
            store.records,
            "notes",
            Discovered(write="0" * 32, outcome="failed", reason="stale"),
        )


def test_scope_needed_reconnects_with_the_union_of_scopes(store: Store) -> None:
    store.registered()
    store.exchanged()
    managed.trouble(store.control, "crypto", "notes", "insufficient_scope", ("notes:write",))
    found = store.connection().connection
    assert (found.state, found.wanted) == ("scope_needed", ("notes:write",))
    events = [e for e in store.records.events(name="notes") if e.operation == "insufficient_scope"]
    assert len(events) == 1
    assert events[0].detail["project"] == "crypto"
    # Said again, nothing new: no event.
    managed.trouble(store.control, "crypto", "notes", "insufficient_scope", ("notes:write",))
    managed.trouble(store.control, "crypto", "notes", "insufficient_scope", ("notes:read",))
    assert (
        len([e for e in store.records.events(name="notes") if e.operation == "insufficient_scope"])
        == 1
    )
    # Still served: the connection works for what it was granted.
    assert view(store.control, ["crypto"]).closed == {}
    made, query = store.attempt(scopes=("notes:admin",))
    assert query["scope"].split() == ["notes:read", "notes:write", "notes:admin"]
    assert made.shown.connection.state == "scope_needed"  # live while it reconnects
    reconnects = [e for e in store.records.events(name="notes") if e.operation == "reconnect"]
    assert reconnects
    with pytest.raises(ControlError, match="scope tokens"):
        store.attempt(scopes=('bad"scope',))


def test_a_401_asks_one_rotation_and_a_rotation_that_fails_is_reconnect_needed(
    store: Store,
) -> None:
    store.registered()
    store.exchanged()
    managed.trouble(store.control, "crypto", "notes", "unauthorized")
    managed.trouble(store.control, "crypto", "notes", "unauthorized")
    (watched,) = managed.jobs(store.records).watch
    assert watched.rotate
    assert (
        len([e for e in store.records.events(name="notes") if e.operation == "unauthorized"]) == 1
    )
    said = Refreshed(status="refreshed", rotated=True, reason="its rotation failed: boom")
    found = managed.report(store.records, "notes", said).connection
    assert (found.state, found.rotate) == ("reconnect_needed", False)


def test_a_parked_refresh_is_reconnect_needed_and_a_healthy_one_clears_it(store: Store) -> None:
    store.registered()
    store.exchanged()
    parked = Refreshed(
        status="reauthorization_required", recovery="reauthorize", failure="oauth_invalid_grant"
    )
    found = managed.report(store.records, "notes", parked).connection
    assert found.state == "reconnect_needed"
    (event,) = [e for e in store.records.events(name="notes") if e.operation == "refresh_failed"]
    assert event.detail["failure"] == "oauth_invalid_grant"
    revision = store.connection().revision
    managed.report(store.records, "notes", parked)  # said already: nothing
    assert store.connection().revision == revision
    healthy = managed.report(store.records, "notes", Refreshed(status="refreshed", expires_at=5))
    assert (healthy.connection.state, healthy.connection.expires_at) == ("connected", 5)
    # An expiry that moves, at every mint, changes no event.
    count = len(store.records.events(name="notes"))
    managed.report(store.records, "notes", Refreshed(status="refreshed", expires_at=6))
    assert len(store.records.events(name="notes")) == count
    assert store.connection().connection.expires_at == 6


def test_a_disconnect_holds_the_provider_until_its_refresh_is_deleted(store: Store) -> None:
    store.registered()
    store.exchanged()
    with store.control.read() as tx:
        assert uses(tx.sql, "notes")
    made = managed.disconnect(store.records, ADMIN, "notes", expected=store.connection().revision)
    assert (made.connection.state, made.connection.step) == ("awaiting_connection", "disconnecting")
    assert made.revocation == REGISTRATION.revocation_endpoint
    assert store.records.record("server", "notes").state == "awaiting_connection"
    jobs = managed.jobs(store.records)
    assert [job.provider for job in jobs.unrefresh] == ["ss-mcp-notes"]
    assert jobs.watch == ()
    assert pending(store.records).removed == ()
    managed.report(store.records, "notes", Unrefreshed())
    assert [gone.provider for gone in pending(store.records).removed] == ["ss-mcp-notes"]
    with pytest.raises(ControlError, match="not being disconnected"):
        managed.report(store.records, "notes", Unrefreshed())


def test_a_removed_servers_connection_is_disconnected(store: Store) -> None:
    store.registered()
    store.exchanged()
    record = store.records.record("server", "notes")
    store.records.remove(OPERATOR, "server", "notes", expected=record.revision)
    (job,) = managed.jobs(store.records).unrefresh
    assert job.provider == "ss-mcp-notes"
    assert store.connection is not None
    with pytest.raises(ControlError, match="no server"):
        managed.connection(store.records, "notes")


def test_an_oauth_servers_state_follows_its_connection(store: Store) -> None:
    assert store.records.record("server", "notes").state == "awaiting_connection"
    store.registered()
    assert store.records.record("server", "notes").state == "awaiting_connection"
    store.exchanged()
    assert store.records.record("server", "notes").state == "connected"


def test_the_store_refuses_an_attempts_state_twice_and_a_cleared_value_set_again(
    store: Store,
) -> None:
    """The triggers of version 103: an attempt and its state are taken once, and what was
    sealed is only ever cleared."""
    store.registered()
    store.attempt()
    (row,) = store.rows("managed_attempts")
    with store.control.write() as tx, pytest.raises(sqlite3.IntegrityError, match="once"):
        tx.sql.execute(
            "INSERT INTO managed_attempts(attempt, server, state_sha256, outcome, verifier, "
            "actor, created, expires, detail) VALUES(?,?,?,?,?,?,?,?,?)",
            ("b" * 32, "notes", row["state_sha256"], "failed", None, "{}", "x", "x", "{}"),
        )
    with store.control.write() as tx, pytest.raises(sqlite3.IntegrityError, match="forward"):
        tx.sql.execute(
            "UPDATE managed_attempts SET verifier='{}' WHERE attempt=?", (row["attempt"],)
        )
    with store.control.write() as tx, pytest.raises(sqlite3.IntegrityError, match="kept"):
        tx.sql.execute("DELETE FROM managed_attempts")
    with store.control.write() as tx, pytest.raises(sqlite3.IntegrityError, match="kept"):
        tx.sql.execute("DELETE FROM managed_connections")


def test_a_client_secret_is_kept_sealed_and_replaced_by_a_new_registration(
    store: Store,
) -> None:
    secret = REGISTRATION.model_copy(update={"auth_method": "client_secret_basic"})
    made = managed.connect(store.records, ADMIN, "notes", expected=0, callback=CALLBACK)
    discovery = made.shown.connection.discovery
    assert discovery is not None
    confidential = secret.model_copy(update={"secret": discovery})
    bound = confidential.bound(store.key.deployment, "notes", discovery, "client_secret", 1)
    sealed = seal_value(sealing.public(store.key), bound, "test-secret-client-0123")
    said = Discovered(
        write=discovery, outcome="registered", registration=confidential, secret=sealed
    )
    managed.report(store.records, "notes", said)
    (row,) = store.rows("managed_connections")
    assert sealing.Envelope.model_validate_json(row["secret"]) == sealed
    assert "test-secret-client" not in json.dumps(dict(row))
    _, query = store.attempt()
    managed.callback(store.records, ADMIN, query["state"], code=CODE, iss=REGISTRATION.issuer)
    (job,) = managed.jobs(store.records).exchange
    assert job.secret == sealed
