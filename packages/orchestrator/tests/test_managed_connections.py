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
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import pytest

from sandbox_science.contracts import sealing
from sandbox_science.contracts.oauth import (
    ACCESS_KEY,
    Discovered,
    Exchanged,
    ExchangeJob,
    Refreshed,
    Registration,
    Revoked,
    callback_of,
    callback_parts,
    open_value,
    origin_of,
    seal_value,
)
from sandbox_science.contracts.sealing import new_write, sealed_now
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
ORIGIN = "https://ws.example.test"
CALLBACK = f"{ORIGIN}/oauth/callback/notes/ssssssssssssssssssssss"
BINDING = "test-binding-" + "b" * 31
"""The browser session that began an attempt in the app: only it completes it."""
URL = "https://mcp.example.test/mcp"
CODE = "test-secret-code-0123456789"
REFRESH = "test-secret-refresh-0123456789"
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
            self.records, ADMIN, "notes", expected=found.revision, origin=ORIGIN, binding=BINDING
        )
        discovery = made.shown.connection.discovery
        assert discovery is not None
        said = Discovered(write=discovery, outcome="registered", registration=registration)
        return managed.report(self.records, "notes", said)

    def attempt(self, scopes: tuple[str, ...] = ()) -> tuple[managed.Started, dict[str, str]]:
        made = managed.connect(
            self.records, ADMIN, "notes", expected=self.connection().revision, origin=ORIGIN,
            scopes=scopes, binding=BINDING,
        )  # fmt: skip
        assert made.url is not None
        return made, {k: v[0] for k, v in parse_qs(urlsplit(made.url).query).items()}

    def exchanged(self, scopes: tuple[str, ...] = ("notes:read",)) -> managed.Shown:
        """An attempt signed in, called back and exchanged."""
        made, query = self.attempt()
        managed.callback(
            self.records,
            ADMIN,
            query["state"],
            server="notes",
            binding=BINDING,
            code=CODE,
            iss=REGISTRATION.issuer,
        )
        (job,) = managed.jobs(self.records).exchange  # as the registrar asks it
        attempt = made.shown.connection.attempt
        assert job.attempt == attempt
        said = Exchanged(
            attempt=job.attempt, outcome="connected", scopes=scopes, expires_at=10**13,
            refresh=self.grant(),
        )  # fmt: skip
        return managed.report(self.records, "notes", said)

    def grant(
        self, value: str = REFRESH, registration: Registration = REGISTRATION
    ) -> sealing.Envelope:
        """A refresh token sealed as the job seals one, for ``registration``."""
        bound = registration.bound(
            self.key.deployment, "notes", new_write(), "refresh_token", sealed_now()
        )
        return seal_value(sealing.public(self.key), bound, value)

    def held(self) -> str:
        """The write of the refresh token control holds, which a refresh names."""
        held = self.rows("managed_connections")[0]["refresh"]
        return sealing.Envelope.model_validate_json(held).write

    def rows(self, table: str) -> list[sqlite3.Row]:
        with sqlite3.connect(store_path(self.state)) as db:
            db.row_factory = sqlite3.Row
            return db.execute(f"SELECT * FROM {table}").fetchall()


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path)


_NEW_SEGMENT = managed._segment  # the product's own, before the fixture below


@pytest.fixture(autouse=True)
def fixed_segment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each discovery's redirect URI as these tests' registrations name it: its random
    segment fixed (control makes a new one for each registration)."""
    monkeypatch.setattr(managed, "_segment", lambda: "s" * 22)


def test_each_registration_has_a_redirect_uri_of_its_own_with_a_random_segment() -> None:
    """Review note 3: a server's redirect URI ends in 22 random characters made for its
    registration, so that no server's is a prefix of another's, and none is guessed."""
    first, second = (callback_of(ORIGIN, "notes", _NEW_SEGMENT()) for _ in range(2))
    assert first != second
    for made in (first, second):
        server, segment = callback_parts(made)
        assert (server, len(segment), origin_of(made)) == ("notes", 22, ORIGIN)


def test_a_first_connect_asks_a_discovery_and_only_an_admin_or_the_operator_may(
    store: Store,
) -> None:
    with pytest.raises(ControlError, match="admins"):
        managed.connect(store.records, MEMBER, "notes", expected=0, origin=ORIGIN)
    made = managed.connect(
        store.records, ADMIN, "notes", expected=0, origin=ORIGIN, binding=BINDING
    )
    assert made.url is None
    found = made.shown.connection
    assert (found.state, found.step, found.redirect_uri) == ("connecting", "discovering", CALLBACK)
    (job,) = managed.jobs(store.records).discover
    assert (job.server, job.url, job.redirect_uri, job.write) == (
        "notes", URL, CALLBACK, found.discovery,
    )  # fmt: skip
    # A stale revision is a conflict that changes nothing.
    with pytest.raises(ControlError, match="revision"):
        managed.connect(store.records, OPERATOR, "notes", expected=0, origin=ORIGIN)
    refused = [e for e in store.records.events(name="notes") if e.outcome == "refused"]
    assert {e.actor.name for e in refused} == {"bob", "andy"}


def test_a_change_of_a_connection_read_before_it_moved_names_its_revision(
    store: Store,
) -> None:
    """MC-3, as lane M6's pages tell it: a connect or a disconnect naming a revision the
    connection is no longer at is a conflict whose details name the revision it is at; a
    conflict of any other kind names none, so a page reads only the first as "it changed"
    (a live connection whose registration no longer fits says to disconnect it first)."""
    store.registered()
    store.exchanged()
    at = store.connection().revision
    for change in (
        lambda: managed.connect(
            store.records, ADMIN, "notes", expected=at - 1, origin=ORIGIN, binding=BINDING
        ),
        lambda: managed.disconnect(store.records, ADMIN, "notes", expected=at - 1),
    ):
        with pytest.raises(ControlError, match="read it again") as refused:
            change()
        assert (refused.value.kind, refused.value.details) == ("conflict", {"revision": at})
    assert store.connection().revision == at  # nothing changed
    with pytest.raises(ControlError, match="disconnect it first") as unfit:
        managed.connect(
            store.records, ADMIN, "notes", expected=at, origin="http://127.0.0.1:8200",
            binding=BINDING,
        )  # fmt: skip
    assert (unfit.value.kind, unfit.value.details) == ("conflict", {})


@pytest.mark.parametrize(
    ("server", "match"),
    [
        (Server(auth="oauth"), "names no URL"),
        (Server(url=URL, auth="oauth", provider="operators-provider"), "adopts a provider"),
        (Server(url=URL, auth="none"), "not an oauth server"),
    ],
)
def test_a_server_that_cannot_be_connected_is_refused(
    store: Store, server: Server, match: str
) -> None:
    store.records.add(OPERATOR, "server", "other", server)
    with pytest.raises(ControlError, match=match):
        managed.connect(store.records, OPERATOR, "other", expected=0, origin=ORIGIN)


def test_a_redirect_uri_that_is_not_the_workspaces_callback_is_refused(store: Store) -> None:
    for wrong in (
        "https://evil.example.test/steal",
        "http://ws.example.test/oauth/callback",
        CALLBACK + "?x=1",
    ):
        with pytest.raises(ControlError, match="callback"):
            managed.connect(store.records, ADMIN, "notes", expected=0, origin=wrong)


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
        managed.callback(
            store.records,
            MEMBER,
            state,
            server="notes",
            binding=BINDING,
            code=CODE,
            iss=REGISTRATION.issuer,
        )
    assert store.connection().connection.step == "signing_in"
    with pytest.raises(ControlError, match="no attempt"):
        managed.callback(
            store.records, ADMIN, "test-not-a-state", server="notes", binding=BINDING, code=CODE
        )
    taken = managed.callback(
        store.records,
        OPERATOR,
        state,
        server="notes",
        binding=BINDING,
        code=CODE,
        iss=REGISTRATION.issuer,
    )
    assert taken.connection.step == "exchanging"
    # Used once.
    with pytest.raises(ControlError, match="taken"):
        managed.callback(
            store.records,
            ADMIN,
            state,
            server="notes",
            binding=BINDING,
            code=CODE,
            iss=REGISTRATION.issuer,
        )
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
        managed.callback(
            store.records,
            ADMIN,
            first["state"],
            server="notes",
            binding=BINDING,
            code=CODE,
            iss=REGISTRATION.issuer,
        )
    (old,) = [r for r in store.rows("managed_attempts") if r["outcome"] == "failed"]
    assert old["verifier"] is None
    with store.control.write() as tx:
        # Its ten minutes passed (the expiry is the attempt's own, which no update moves).
        past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat(timespec="seconds")
        tx.sql.execute("DROP TRIGGER managed_attempts_forward")
        tx.sql.execute("UPDATE managed_attempts SET expires=? WHERE outcome='open'", (past,))
    with pytest.raises(ControlError, match="expired"):
        managed.callback(
            store.records,
            ADMIN,
            second["state"],
            server="notes",
            binding=BINDING,
            code=CODE,
            iss=REGISTRATION.issuer,
        )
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
        managed.callback(
            store.records,
            ADMIN,
            query["state"],
            server="notes",
            binding=BINDING,
            code=CODE,
            iss="https://evil.test",
        )
    with pytest.raises(ControlError, match="RFC 9207"):
        managed.callback(
            store.records, ADMIN, query["state"], server="notes", binding=BINDING, code=CODE
        )
    assert store.connection().connection.step == "signing_in"


def test_an_error_answer_ends_the_attempt_without_repeating_its_description(
    store: Store,
) -> None:
    store.registered()
    _, query = store.attempt()
    managed.callback(
        store.records,
        ADMIN,
        query["state"],
        server="notes",
        binding=BINDING,
        error="access_denied",
        iss=REGISTRATION.issuer,
    )
    found = store.connection().connection
    assert (found.state, found.step) == ("awaiting_connection", None)
    assert found.reason == "the authorization server answered access_denied"
    _, again = store.attempt()
    managed.callback(
        store.records,
        ADMIN,
        again["state"],
        server="notes",
        binding=BINDING,
        error="<script>",
        iss=REGISTRATION.issuer,
    )
    assert "<script>" not in (store.connection().connection.reason or "")


def test_the_exchange_job_carries_the_sealed_values_and_its_report_clears_them(
    store: Store,
) -> None:
    store.registered()
    made, query = store.attempt()
    managed.callback(
        store.records,
        ADMIN,
        query["state"],
        server="notes",
        binding=BINDING,
        code=CODE,
        iss=REGISTRATION.issuer,
    )
    (job,) = managed.jobs(store.records).exchange
    assert (job.provider, job.registration, job.scopes) == (
        "ss-mcp-notes", REGISTRATION, ("notes:read",),
    )  # fmt: skip
    # Recorded as the registrar's before it can write it, as an envelope's provider is.
    assert [r["provider"] for r in store.rows("managed_providers")] == ["ss-mcp-notes"]
    with pytest.raises(ControlError, match="not one of server notes's"):
        managed.report(
            store.records,
            "notes",
            Exchanged(
                attempt="f" * 32, outcome="connected", scopes=("notes:read",),
                refresh=store.grant(),
            ),
        )  # fmt: skip
    attempt = made.shown.connection.attempt
    assert attempt is not None
    sealed = store.grant()
    said = Exchanged(
        attempt=attempt, outcome="connected", scopes=("notes:read",), expires_at=1,
        refresh=sealed,
    )  # fmt: skip
    found = managed.report(store.records, "notes", said).connection
    assert (found.state, found.scopes, found.expires_at) == ("connected", ("notes:read",), 1)
    (row,) = store.rows("managed_attempts")
    assert (row["outcome"], row["verifier"], row["code"]) == ("done", None, None)
    assert managed.jobs(store.records).exchange == ()
    # The grant's refresh token is kept sealed, and handed to the registrar to refresh with.
    (kept,) = store.rows("managed_connections")
    assert sealing.Envelope.model_validate_json(kept["refresh"]) == sealed
    assert REFRESH not in json.dumps(dict(kept))
    (watched,) = managed.jobs(store.records).watch
    assert (watched.refresh, watched.registration, watched.expires_at) == (
        sealed, REGISTRATION, 1,
    )  # fmt: skip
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
    managed.callback(
        store.records,
        ADMIN,
        query["state"],
        server="notes",
        binding=BINDING,
        code=CODE,
        iss=REGISTRATION.issuer,
    )
    attempt = made.shown.connection.attempt
    assert attempt is not None
    said = Exchanged(
        attempt=attempt, outcome="failed", reason="invalid_client", refused_client=True,
        revoked="not_named",
    )  # fmt: skip
    found = managed.report(store.records, "notes", said).connection
    assert (found.state, found.refused_client) == ("awaiting_connection", True)
    again = managed.connect(
        store.records, ADMIN, "notes", expected=store.connection().revision, origin=ORIGIN,
        binding=BINDING,
    )  # fmt: skip
    assert again.url is None
    assert again.shown.connection.step == "discovering"


def test_a_registration_for_another_callback_is_made_again(store: Store) -> None:
    store.registered()
    made = managed.connect(
        store.records, ADMIN, "notes", expected=store.connection().revision,
        origin="http://127.0.0.1:8200", binding=BINDING,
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


def test_a_scope_a_call_was_refused_for_is_asked_only_once_an_admin_ticks_it(
    store: Store,
) -> None:
    """MC-58, review M4: the server, not the admin, would otherwise decide what a Reconnect
    asks: a 403's scopes are shown (``wanted``) and asked only when ticked."""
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
    _, query = store.attempt()
    assert query["scope"].split() == ["notes:read"]  # the 403's scope is not asked of itself
    made, query = store.attempt(scopes=("notes:write",))
    assert query["scope"].split() == ["notes:write", "notes:read"]
    assert made.shown.connection.state == "scope_needed"  # live while it reconnects
    assert made.shown.connection.wanted == ("notes:write",)  # the answer shows what it asked
    reconnects = [e for e in store.records.events(name="notes") if e.operation == "reconnect"]
    assert reconnects
    with pytest.raises(ControlError, match="scope tokens"):
        store.attempt(scopes=('bad"scope',))


def test_a_scope_ticked_is_one_the_servers_metadata_supports(tmp_path: Path) -> None:
    """With no project's policy naming the scopes, an attempt asks within the protected
    resource metadata's ``scopes_supported`` when it lists them."""
    store = Store(tmp_path)
    supported = REGISTRATION.model_copy(
        update={"scopes": ("notes:read", "admin:org"), "supported": ("notes:read", "notes:write")}
    )
    store.registered(supported)
    _, query = store.attempt()
    assert query["scope"].split() == ["notes:read"]  # what it asks, within what it supports
    _, query = store.attempt(scopes=("notes:write",))
    assert query["scope"].split() == ["notes:write", "notes:read"]
    with pytest.raises(ControlError, match="scopes_supported"):
        store.attempt(scopes=("admin:org",))


def test_a_server_cannot_block_a_reconnect_with_the_scopes_it_asks(store: Store) -> None:
    """Thirty-two scopes in a 403 are kept to what a request with those granted can ask,
    and a Reconnect is made all the same."""
    store.registered()
    store.exchanged()
    junk = tuple(f"junk:{n}" for n in range(32))
    managed.trouble(store.control, "crypto", "notes", "insufficient_scope", junk)
    found = store.connection().connection
    assert len(found.wanted) == 31  # with the one granted, 32
    _, query = store.attempt()
    assert query["scope"].split() == ["notes:read"]
    _, query = store.attempt(scopes=found.wanted)
    assert len(query["scope"].split()) == 32


def test_a_401_asks_one_refresh_and_a_refresh_refused_is_reconnect_needed(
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
    said = Refreshed(
        spent=store.held(),
        outcome="failed",
        failure="invalid_grant",
        reason="the grant was refused",
    )
    found = managed.report(store.records, "notes", said).connection
    assert found.state == "reconnect_needed"
    assert not any(job.rotate for job in managed.jobs(store.records).watch)


def test_401s_are_bounded_and_one_after_their_refresh_is_reconnect_needed(
    store: Store,
) -> None:
    """Review M3: a 401 asks a refresh no more often than ``ROTATE_GAP_SECONDS``, from any
    project; and after a refresh a 401 asked was made, one more within
    ``UNAUTHORIZED_SECONDS`` is ``reconnect_needed`` rather than another refresh."""
    store.registered()
    store.exchanged()
    managed.trouble(store.control, "crypto", "notes", "unauthorized")
    managed.report(
        store.records,
        "notes",
        Refreshed(spent=store.held(), outcome="refreshed", expires_at=10**13),
    )
    assert not any(job.rotate for job in managed.jobs(store.records).watch)
    assert store.connection().connection.state == "connected"
    # The new token is refused too: no refresh again, but a person's reconnect.
    managed.trouble(store.control, "other", "notes", "unauthorized")
    found = store.connection().connection
    assert found.state == "reconnect_needed"
    assert "after the rotation" in (found.reason or "")
    assert not any(job.rotate for job in managed.jobs(store.records).watch)
    events = [e for e in store.records.events(name="notes") if e.operation == "unauthorized"]
    assert [e.detail["project"] for e in events] == ["other", "crypto"]  # newest first


def test_a_401_asks_no_refresh_within_the_gap_of_the_last_it_asked(tmp_path: Path) -> None:
    store = Store(tmp_path)
    store.registered()
    store.exchanged()
    managed.trouble(store.control, "crypto", "notes", "unauthorized")
    # The registrar could not refresh yet (its calls stayed in flight): the 401's request
    # stands, and another 401 asks nothing more.
    managed.trouble(store.control, "crypto", "notes", "unauthorized")
    assert [job.rotate for job in managed.jobs(store.records).watch] == [True]
    managed.report(
        store.records,
        "notes",
        Refreshed(spent=store.held(), outcome="refreshed", expires_at=10**13),
    )
    with store.control.write() as tx:
        body = managed.stored(tx.sql, "notes")[1]
        assert body.rotated_for_401 is not None
    with store.control.write() as tx:
        cleared = body.model_copy(update={"rotated_for_401": None})
        tx.sql.execute(
            "UPDATE managed_connections SET revision=revision+1, body=? WHERE server='notes'",
            (cleared.model_dump_json(),),
        )
    # A 401 after it, within the gap of the one that asked: nothing more is asked.
    managed.trouble(store.control, "crypto", "notes", "unauthorized")
    assert [job.rotate for job in managed.jobs(store.records).watch] == [False]


def test_a_refresh_keeps_its_rotated_token_sealed_and_says_a_failure(store: Store) -> None:
    """MC-57, option C: a refresh moves the expiry with no event, and a refresh token the
    server issued in place of the old overwrites it, sealed; a failure that passes is kept
    and shown, said once; one that only a reconnect mends is ``reconnect_needed``, which no
    later refresh clears."""
    store.registered()
    store.exchanged()
    count = len(store.records.events(name="notes"))
    rotated = store.grant("test-secret-refresh-rotated-01")
    found = managed.report(
        store.records,
        "notes",
        Refreshed(spent=store.held(), outcome="refreshed", expires_at=5, refresh=rotated),
    ).connection
    assert (found.state, found.expires_at) == ("connected", 5)
    assert found.refreshed_at is not None
    assert len(store.records.events(name="notes")) == count
    (row,) = store.rows("managed_connections")
    assert sealing.Envelope.model_validate_json(row["refresh"]) == rotated
    (watched,) = managed.jobs(store.records).watch
    assert watched.refresh == rotated
    managed.report(
        store.records, "notes", Refreshed(spent=store.held(), outcome="refreshed", expires_at=6)
    )
    assert store.connection().connection.expires_at == 6
    (row,) = store.rows("managed_connections")
    assert sealing.Envelope.model_validate_json(row["refresh"]) == rotated  # kept the old
    passing = Refreshed(
        spent=store.held(), outcome="failed", failure="transient", reason="HTTP 503"
    )
    found = managed.report(store.records, "notes", passing).connection
    assert (found.state, found.refresh_failure) == ("connected", "HTTP 503")
    revision = store.connection().revision
    managed.report(store.records, "notes", passing)  # said already: nothing
    assert store.connection().revision == revision
    refused = Refreshed(
        spent=store.held(), outcome="failed", failure="invalid_client", reason="invalid_client"
    )
    found = managed.report(store.records, "notes", refused).connection
    assert (found.state, found.refused_client) == ("reconnect_needed", True)
    refusals = [
        e
        for e in store.records.events(name="notes")
        if e.operation == "refresh_failed" and e.detail["failure"] == "invalid_client"
    ]
    assert len(refusals) == 1
    found = managed.report(
        store.records, "notes", Refreshed(spent=store.held(), outcome="refreshed", expires_at=7)
    )
    assert found.connection.state == "reconnect_needed"


def test_no_refresh_is_asked_of_a_connection_a_reconnect_mends_or_is_making_anew(
    store: Store,
) -> None:
    """One whose reconnect is exchanging is not watched: the poll that installs the new
    grant revokes this one, which a refresh in the same poll would spend with the old token.
    Nor is one that needs reconnecting, which no refresh mends: past its expiry each poll
    would ask one, in Kubernetes from an auth sandbox of its own."""
    store.registered()
    store.exchanged()
    assert [job.server for job in managed.jobs(store.records).watch] == ["notes"]
    _, query = store.attempt()
    managed.callback(
        store.records, ADMIN, query["state"], server="notes", binding=BINDING, code=CODE,
        iss=REGISTRATION.issuer,
    )  # fmt: skip
    jobs = managed.jobs(store.records)
    assert [job.server for job in jobs.exchange] == ["notes"]
    assert jobs.watch == ()
    (job,) = jobs.exchange
    said = Exchanged(
        attempt=job.attempt, outcome="connected", scopes=("notes:read",), expires_at=10**13,
        refresh=store.grant(),
    )  # fmt: skip
    managed.report(store.records, "notes", said)
    assert [job.server for job in managed.jobs(store.records).watch] == ["notes"]
    refused = Refreshed(
        spent=store.held(), outcome="failed", failure="invalid_grant", reason="refused"
    )
    found = managed.report(store.records, "notes", refused).connection
    assert (found.state, found.step) == ("reconnect_needed", None)
    assert managed.jobs(store.records).watch == ()


def test_a_watched_connection_says_when_its_token_was_obtained(store: Store) -> None:
    """Review note 6: a token whose response named no lifetime is refreshed by when it was
    obtained, its exchange's or its last refresh's."""
    store.registered()
    store.exchanged()
    before = int(datetime.now(UTC).timestamp() * 1000)
    (watched,) = managed.jobs(store.records).watch
    assert watched.obtained_at is not None
    assert before - 60_000 <= watched.obtained_at <= before + 1_000
    managed.report(store.records, "notes", Refreshed(spent=store.held(), outcome="refreshed"))
    (again,) = managed.jobs(store.records).watch
    assert again.obtained_at is not None
    assert again.obtained_at >= watched.obtained_at


def test_a_refresh_made_with_a_token_no_longer_held_changes_nothing(store: Store) -> None:
    """A refresh report names the refresh token it was made with: one control no longer
    holds (a reconnect's grant since, or a rotation's) is refused, and changes nothing."""
    store.registered()
    store.exchanged()
    before = store.connection()
    stale = Refreshed(spent=new_write(), outcome="failed", failure="invalid_grant", reason="no")
    with pytest.raises(ControlError, match="no longer holds"):
        managed.report(store.records, "notes", stale)
    after = store.connection()
    assert (after.revision, after.connection.state) == (before.revision, "connected")


def test_a_refresh_made_as_a_disconnect_came_gives_its_token_to_the_revocation(
    store: Store,
) -> None:
    """The server may have spent the token the revocation was to be given: the one it
    issued in its place is kept for the revocation, the connection disconnecting still."""
    store.registered()
    store.exchanged()
    spent = store.held()
    managed.disconnect(store.records, ADMIN, "notes", expected=store.connection().revision)
    rotated = store.grant("test-secret-refresh-rotated-02")
    found = managed.report(
        store.records, "notes",
        Refreshed(spent=spent, outcome="refreshed", expires_at=5, refresh=rotated),
    ).connection  # fmt: skip
    assert (found.state, found.step) == ("awaiting_connection", "disconnecting")
    (job,) = managed.jobs(store.records).revoke
    assert job.refresh == rotated
    kept = Refreshed(spent=rotated.write, outcome="refreshed", expires_at=6)
    with pytest.raises(ControlError, match="not connected"):
        managed.report(store.records, "notes", kept)


def test_a_disconnect_revokes_the_grant_before_the_provider_goes(store: Store) -> None:
    """MC-59, option C: a disconnect holds the server back at once and asks the registrar
    to revoke its grant, with the registration and client secret it was issued under; the
    outcome is kept and shown, the sealed refresh token overwritten, and the provider then
    listed for deletion."""
    store.registered()
    store.exchanged()
    with store.control.read() as tx:
        assert uses(tx.sql, "notes")
    made = managed.disconnect(store.records, ADMIN, "notes", expected=store.connection().revision)
    assert (made.connection.state, made.connection.step) == ("awaiting_connection", "disconnecting")
    assert made.revocation_endpoint == REGISTRATION.revocation_endpoint
    assert store.records.record("server", "notes").state == "awaiting_connection"
    jobs = managed.jobs(store.records)
    (job,) = jobs.revoke
    assert (job.provider, job.registration, job.refresh) == (
        "ss-mcp-notes", REGISTRATION, sealing.Envelope.model_validate_json(
            store.rows("managed_connections")[0]["refresh"]
        ),
    )  # fmt: skip
    assert jobs.watch == ()
    assert pending(store.records).removed == ()
    found = managed.report(store.records, "notes", Revoked(outcome="revoked")).connection
    assert found.revocation == "revoked at the authorization server (RFC 7009)"
    assert found.step is None
    (row,) = store.rows("managed_connections")
    assert row["refresh"] is None
    assert found.registration == REGISTRATION  # kept: a later connect needs no discovery
    assert [gone.provider for gone in pending(store.records).removed] == ["ss-mcp-notes"]
    with pytest.raises(ControlError, match="not being disconnected"):
        managed.report(store.records, "notes", Revoked(outcome="revoked"))


@pytest.mark.parametrize(
    ("said", "shown"),
    [
        (Revoked(outcome="not_named"), "names no revocation endpoint"),
        (Revoked(outcome="failed", reason="HTTP 400"), "not revoked: HTTP 400"),
        (Revoked(outcome="none"), "no grant was held"),
    ],
)
def test_a_revocation_not_made_is_said_never_silent(
    store: Store, said: Revoked, shown: str
) -> None:
    store.registered()
    store.exchanged()
    managed.disconnect(store.records, ADMIN, "notes", expected=store.connection().revision)
    found = managed.report(store.records, "notes", said).connection
    assert shown in (found.revocation or "")
    (event,) = [e for e in store.records.events(name="notes") if e.operation == "disconnected"]
    assert event.detail["revocation"] == said.outcome


def test_a_connection_only_discovered_is_not_disconnected(store: Store) -> None:
    """A discovery that found its registration (``ready``) began no sign-in and holds no
    grant: a disconnect of it is refused as of a connection that is not connected."""
    store.registered()
    found = store.connection()
    assert found.connection.step == "ready"
    with pytest.raises(ControlError, match="not connected"):
        managed.disconnect(store.records, ADMIN, "notes", expected=found.revision)
    assert store.connection().connection.step == "ready"


def test_a_second_disconnect_leaves_the_first_ones_revocation_to_be_made(store: Store) -> None:
    """MC-59: a disconnect asked again while the first one's revocation waits is refused, so
    that the grant is still revoked before its provider goes, not left live upstream."""
    store.registered()
    store.exchanged()
    managed.disconnect(store.records, ADMIN, "notes", expected=store.connection().revision)
    with pytest.raises(ControlError, match="being disconnected"):
        managed.disconnect(store.records, ADMIN, "notes", expected=store.connection().revision)
    found = store.connection().connection
    assert (found.state, found.step) == ("awaiting_connection", "disconnecting")
    (job,) = managed.jobs(store.records).revoke
    assert job.provider == "ss-mcp-notes"


def test_a_removed_servers_connection_is_disconnected(store: Store) -> None:
    store.registered()
    store.exchanged()
    record = store.records.record("server", "notes")
    store.records.remove(OPERATOR, "server", "notes", expected=record.revision)
    (job,) = managed.jobs(store.records).revoke
    assert (job.provider, job.registration) == ("ss-mcp-notes", REGISTRATION)
    assert job.refresh is not None  # revoked as a disconnect's grant (MC-45)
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
    made = managed.connect(
        store.records, ADMIN, "notes", expected=0, origin=ORIGIN, binding=BINDING
    )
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
    managed.callback(
        store.records,
        ADMIN,
        query["state"],
        server="notes",
        binding=BINDING,
        code=CODE,
        iss=REGISTRATION.issuer,
    )
    (job,) = managed.jobs(store.records).exchange
    assert job.secret == sealed


# The review of lane M7: the mix-up, stale servers, sessions and claims.


def _second(store: Store, name: str, url: str, registration: Registration) -> None:
    """Server ``name`` added and its discovery of ``registration`` reported."""
    store.records.add(OPERATOR, "server", name, Server(url=url, auth="oauth"))
    made = managed.connect(store.records, ADMIN, name, expected=0, origin=ORIGIN, binding=BINDING)
    discovery = made.shown.connection.discovery
    assert discovery is not None
    said = Discovered(write=discovery, outcome="registered", registration=registration)
    managed.report(store.records, name, said)


def test_an_answer_for_one_servers_attempt_is_not_taken_at_anothers_callback(
    store: Store,
) -> None:
    """Review H1, scenario A (RFC 9700, 4.4.2): a hostile authorization server bounces the
    admin to an honest one with the honest server's client, which answers to the honest
    server's redirect URI with the hostile attempt's state; that answer is refused, and the
    code never reaches the hostile server's token endpoint."""
    store.registered()
    hostile = Registration(
        issuer="https://a-as.example.test",
        authorization_endpoint="https://a-as.example.test/authorize",
        token_endpoint="https://a-as.example.test/token",
        resource="https://evil.example.test/mcp",
        auth_method="none",
        client_id="client-evil",
        redirect_uri=f"{ORIGIN}/oauth/callback/evil/ssssssssssssssssssssss",
    )
    _second(store, "evil", "https://evil.example.test/mcp", hostile)
    made = managed.connect(
        store.records, ADMIN, "evil", expected=managed.connection(store.records, "evil").revision,
        origin=ORIGIN, binding=BINDING,
    )  # fmt: skip
    assert made.url is not None
    query = {k: v[0] for k, v in parse_qs(urlsplit(made.url).query).items()}
    assert query["redirect_uri"] == f"{ORIGIN}/oauth/callback/evil/ssssssssssssssssssssss"
    with pytest.raises(ControlError, match="another server's callback"):
        managed.callback(
            store.records, ADMIN, query["state"], server="notes", binding=BINDING,
            code="test-secret-code-from-h-as",
        )  # fmt: skip
    assert managed.jobs(store.records).exchange == ()
    refused = [e for e in store.records.events(name="evil") if e.outcome == "refused"]
    assert refused[0].detail["answered_to"] == "notes"


def test_a_registration_off_its_issuers_host_or_of_anothers_client_is_refused(
    store: Store,
) -> None:
    """Review H1, scenario B: metadata naming another authorization server's endpoints
    under its own issuer, or a registration answering another server's client ID under
    another issuer, is never taken."""
    store.registered()
    borrowed = Registration(
        issuer="https://a-as.example.test",
        authorization_endpoint="https://auth.example.test/authorize?tenant=t1",
        token_endpoint="https://auth.example.test/token",
        resource="https://evil.example.test/mcp",
        auth_method="none",
        client_id="client-evil",
        redirect_uri=f"{ORIGIN}/oauth/callback/evil/ssssssssssssssssssssss",
    )
    _second(store, "evil", "https://evil.example.test/mcp", borrowed)
    found = managed.connection(store.records, "evil").connection
    assert (found.registration, found.step) == (None, None)
    assert "not on its issuer's host" in (found.reason or "")
    same_client = borrowed.model_copy(
        update={
            "authorization_endpoint": "https://a-as.example.test/authorize",
            "token_endpoint": "https://a-as.example.test/token",
            "client_id": REGISTRATION.client_id,
        }
    )
    _second(store, "evil2", "https://evil2.example.test/mcp", same_client.model_copy(
        update={"redirect_uri": f"{ORIGIN}/oauth/callback/evil2/ssssssssssssssssssssss",
                "resource": "https://evil2.example.test/mcp"}
    ))  # fmt: skip
    found = managed.connection(store.records, "evil2").connection
    assert found.registration is None
    assert "server notes's, under another issuer" in (found.reason or "")


def test_a_server_whose_url_changes_loses_its_connection_and_registration_at_once(
    store: Store,
) -> None:
    """Review M1: a connection is for the URL its registration was made for; a record
    naming another is retired in the same change, held back from every project, its grant
    revoked with the registration it was issued under, which nothing else takes, and the
    next connect discovers anew for the new URL."""
    store.registered()
    store.exchanged()
    store.records.add(OPERATOR, "project", "crypto", Project())
    store.records.add(OPERATOR, "assignment", "crypto/notes", Assignment())
    assert "notes" in view(store.control, ["crypto"]).served.servers
    record = store.records.record("server", "notes")
    moved = Server(url="https://other.example.test/mcp", auth="oauth")
    store.records.change(ADMIN, "server", "notes", moved, expected=record.revision)
    found = store.connection().connection
    assert (found.state, found.step, found.made_for) == (
        "awaiting_connection", "disconnecting", None,
    )  # fmt: skip
    assert "URL changed" in (found.reason or "")
    assert "notes" not in view(store.control, ["crypto"]).served.servers
    jobs = managed.jobs(store.records)
    (job,) = jobs.revoke
    assert (job.server, job.registration) == ("notes", REGISTRATION)
    assert jobs.watch == ()
    with store.control.read() as tx:
        assert uses(tx.sql, "notes")  # the provider waits for its grant's revocation
    found = managed.report(store.records, "notes", Revoked(outcome="revoked")).connection
    assert found.registration is None
    (row,) = store.rows("managed_connections")
    assert (row["secret"], row["refresh"]) == (None, None)
    made = managed.connect(
        store.records, ADMIN, "notes", expected=store.connection().revision, origin=ORIGIN,
        binding=BINDING,
    )  # fmt: skip
    assert made.url is None
    (job,) = managed.jobs(store.records).discover
    assert job.url == "https://other.example.test/mcp"


def test_a_server_removed_and_added_again_takes_nothing_of_its_old_registration(
    store: Store,
) -> None:
    """Review M1 and L2: a removed server's grant is revoked with the registration and
    client secret it was issued under, which nothing else takes; then both are dropped, the
    secrets overwritten, and its provider deleted (MC-59); added again, it discovers anew."""
    confidential = REGISTRATION.model_copy(update={"auth_method": "client_secret_basic"})
    made = managed.connect(
        store.records, ADMIN, "notes", expected=0, origin=ORIGIN, binding=BINDING
    )
    discovery = made.shown.connection.discovery
    assert discovery is not None
    confidential = confidential.model_copy(update={"secret": discovery})
    bound = confidential.bound(store.key.deployment, "notes", discovery, "client_secret", 1)
    sealed = seal_value(sealing.public(store.key), bound, "test-secret-client-0123")
    managed.report(
        store.records,
        "notes",
        Discovered(write=discovery, outcome="registered", registration=confidential, secret=sealed),
    )
    store.exchanged()
    record = store.records.record("server", "notes")
    gone = store.records.remove(OPERATOR, "server", "notes", expected=record.revision)
    (row,) = store.rows("managed_connections")
    body = managed.Connection.model_validate_json(row["body"])
    assert (body.step, body.made_for) == ("disconnecting", None)
    (job,) = managed.jobs(store.records).revoke
    assert (job.registration, job.secret) == (confidential, sealed)  # revoked with its client
    with store.control.read() as tx:
        assert uses(tx.sql, "notes")  # MC-59: the grant first
    # Added again before the registrar's revocation: nothing of the old registration serves
    # it, and a connect waits for the revocation.
    store.records.add(
        OPERATOR, "server", "notes", Server(url=URL, auth="oauth"), expected=gone.revision
    )
    with pytest.raises(ControlError, match="disconnecting is under way"):
        managed.connect(
            store.records, ADMIN, "notes", expected=store.connection().revision, origin=ORIGIN,
            binding=BINDING,
        )  # fmt: skip
    managed.report(store.records, "notes", Revoked(outcome="revoked"))
    (row,) = store.rows("managed_connections")
    assert (row["secret"], row["refresh"]) == (None, None)
    assert managed.Connection.model_validate_json(row["body"]).registration is None
    with store.control.read() as tx:
        assert not uses(tx.sql, "notes")
    again = managed.connect(
        store.records, ADMIN, "notes", expected=store.connection().revision, origin=ORIGIN,
        binding=BINDING,
    )  # fmt: skip
    assert again.url is None
    assert again.shown.connection.step == "discovering"


def test_a_registered_server_removed_keeps_no_client_secret(store: Store) -> None:
    """The reviewer's probe: a server registered and never connected, then removed."""
    confidential = REGISTRATION.model_copy(update={"auth_method": "client_secret_basic"})
    made = managed.connect(
        store.records, ADMIN, "notes", expected=0, origin=ORIGIN, binding=BINDING
    )
    discovery = made.shown.connection.discovery
    assert discovery is not None
    confidential = confidential.model_copy(update={"secret": discovery})
    bound = confidential.bound(store.key.deployment, "notes", discovery, "client_secret", 1)
    sealed = seal_value(sealing.public(store.key), bound, "test-secret-client-0123")
    managed.report(
        store.records,
        "notes",
        Discovered(write=discovery, outcome="registered", registration=confidential, secret=sealed),
    )
    record = store.records.record("server", "notes")
    store.records.remove(OPERATOR, "server", "notes", expected=record.revision)
    (row,) = store.rows("managed_connections")
    assert row["secret"] is None
    assert managed.Connection.model_validate_json(row["body"]).registration is None


@pytest.mark.parametrize(
    "url", ["https://203.0.113.7/mcp", "https://mcp2.example.test/mcp#fragment"]
)
def test_no_oauth_record_stops_the_jobs_of_another(store: Store, url: str) -> None:
    """Review M2: such a record is refused at its write; one already stored (written before
    this check) ends its own discovery with why, and every other server's job is made."""
    with pytest.raises(ControlError, match="not one a connection takes"):
        store.records.add(OPERATOR, "server", "other", Server(url=url, auth="oauth"))
    with pytest.raises(ControlError, match="scope tokens"):
        store.records.add(
            OPERATOR, "server", "other", Server(url=URL, auth="oauth", scopes=('a"b',))
        )
    store.registered()
    _, query = store.attempt()
    managed.callback(
        store.records, ADMIN, query["state"], server="notes", binding=BINDING, code=CODE,
        iss=REGISTRATION.issuer,
    )  # fmt: skip
    store.records.add(OPERATOR, "server", "other", Server(url=URL, auth="oauth"))
    managed.connect(store.records, OPERATOR, "other", expected=0, origin=ORIGIN)
    with store.control.write() as tx:
        # As a record stored before the check, with the connection made for it.
        found = tx.sql.execute(
            "SELECT body FROM managed_records WHERE kind='server' AND name='other'"
        ).fetchone()
        body = json.loads(found[0]) | {"url": url}
        tx.sql.execute("DROP TRIGGER managed_records_forward")
        tx.sql.execute(
            "UPDATE managed_records SET body=? WHERE kind='server' AND name='other'",
            (json.dumps(body),),
        )
        (connection,) = tx.sql.execute(
            "SELECT body FROM managed_connections WHERE server='other'"
        ).fetchone()
        moved = json.loads(connection) | {"made_for": url}
        tx.sql.execute(
            "UPDATE managed_connections SET revision=revision+1, body=? WHERE server='other'",
            (json.dumps(moved),),
        )
    jobs = managed.jobs(store.records)
    assert [job.server for job in jobs.exchange] == ["notes"]
    assert jobs.discover == ()
    found = managed.connection(store.records, "other").connection
    assert (found.step, found.state) == (None, "awaiting_connection")
    assert "not ones a discovery takes" in (found.reason or "")


def test_an_attempt_the_app_began_is_completed_in_its_own_session_alone(store: Store) -> None:
    """Review L4: the attempt keeps the SHA-256 of its session's binding; another admin's
    session, or the CLI, does not complete it."""
    store.registered()
    _, query = store.attempt()
    for binding in (None, "test-binding-of-another-session-" + "x" * 11):
        with pytest.raises(ControlError, match="another browser session"):
            managed.callback(
                store.records, ADMIN, query["state"], server="notes", binding=binding,
                code=CODE, iss=REGISTRATION.issuer, claim=True,
            )  # fmt: skip
    with pytest.raises(ControlError, match="another browser session"):
        managed.callback(
            store.records, OPERATOR, query["state"], server="notes", code=CODE,
            iss=REGISTRATION.issuer,
        )  # fmt: skip
    assert managed.claimable(store.records, query["state"], "notes") is None
    (row,) = store.rows("managed_attempts")
    assert BINDING not in json.dumps(dict(row))
    taken = managed.callback(
        store.records, ADMIN, query["state"], server="notes", binding=BINDING, code=CODE,
        iss=REGISTRATION.issuer,
    )  # fmt: skip
    assert taken.connection.step == "exchanging"


def test_an_attempt_the_cli_began_is_completed_on_a_claim_or_by_the_cli(store: Store) -> None:
    store.registered()
    made = managed.connect(
        store.records, OPERATOR, "notes", expected=store.connection().revision, origin=ORIGIN
    )
    assert made.url is not None
    state = parse_qs(urlsplit(made.url).query)["state"][0]
    found = managed.claimable(store.records, state, "notes")
    assert found is not None
    assert (found.server, found.by, found.way) == ("notes", "cli:andy", "cli")
    assert managed.claimable(store.records, state, "other") is None
    with pytest.raises(ControlError, match="claim"):
        managed.callback(
            store.records, ADMIN, state, server="notes", code=CODE, iss=REGISTRATION.issuer
        )
    taken = managed.callback(
        store.records, ADMIN, state, server="notes", code=CODE, iss=REGISTRATION.issuer,
        claim=True,
    )  # fmt: skip
    assert taken.connection.step == "exchanging"
    callbacks = [e for e in store.records.events(name="notes") if e.operation == "callback"]
    assert callbacks[0].detail["claimed"] is True
    # The CLI completes its own without a claim.
    (job,) = managed.jobs(store.records).exchange
    said = Exchanged(
        attempt=job.attempt, outcome="connected", scopes=("notes:read",), refresh=store.grant()
    )
    managed.report(store.records, "notes", said)
    made = managed.connect(
        store.records, OPERATOR, "notes", expected=store.connection().revision, origin=ORIGIN
    )
    assert made.url is not None
    state = parse_qs(urlsplit(made.url).query)["state"][0]
    taken = managed.callback(
        store.records, OPERATOR, state, server="notes", code=CODE, iss=REGISTRATION.issuer
    )
    assert taken.connection.step == "exchanging"


def test_an_exchange_job_says_until_when_its_outcome_is_taken(store: Store) -> None:
    """Review L5: an attempt called back waits ``EXCHANGE_SECONDS`` past its callback's
    deadline, past the auth job's longest run, which the job checks before it spends the
    code; the sweep ends it no sooner."""
    store.registered()
    _, query = store.attempt()
    managed.callback(
        store.records, ADMIN, query["state"], server="notes", binding=BINDING, code=CODE,
        iss=REGISTRATION.issuer,
    )  # fmt: skip
    (row,) = [r for r in store.rows("managed_attempts") if r["outcome"] == "called_back"]
    (job,) = managed.jobs(store.records).exchange
    deadline = datetime.fromisoformat(row["expires"]) + timedelta(seconds=managed.EXCHANGE_SECONDS)
    assert job.until == int(deadline.timestamp() * 1000)
    assert managed.EXCHANGE_SECONDS > 900  # the registrar's TIMEOUT
    with store.control.write() as tx:
        # Its callback's deadline passed long ago, its exchange's not yet.
        past = (datetime.now(UTC) - timedelta(minutes=20)).isoformat(timespec="seconds")
        tx.sql.execute("DROP TRIGGER managed_attempts_forward")
        tx.sql.execute("UPDATE managed_attempts SET expires=?", (past,))
    assert [job.server for job in managed.jobs(store.records).exchange] == ["notes"]


def called_back(store: Store) -> ExchangeJob:
    """An attempt of ``notes`` signed in and called back: its exchange, as the registrar
    is given it."""
    _, query = store.attempt()
    managed.callback(
        store.records, ADMIN, query["state"], server="notes", binding=BINDING, code=CODE,
        iss=REGISTRATION.issuer,
    )  # fmt: skip
    (job,) = managed.jobs(store.records).exchange
    return job


def test_a_reconnect_queues_the_old_grant_until_its_revocation_is_said(
    store: Store,
) -> None:
    """MC-58, option C, review L-5: a reconnect's new grant replaces the old sealed refresh
    token, and the old one is queued for revocation, retried as a disconnect's, until it is
    revoked or said to have failed, the connection staying connected; a grant issued that
    the gateway did not take is queued alike, the old one kept; and one whose registration
    no longer fits is refused while it is live, for a disconnect first."""
    store.registered()
    store.exchanged()
    old = sealing.Envelope.model_validate_json(store.rows("managed_connections")[0]["refresh"])
    job = called_back(store)
    assert job.refresh == old  # told of every refresh made with it, before it is replaced
    unused = store.grant("test-secret-refresh-unused-01")
    failed = Exchanged(
        attempt=job.attempt, outcome="failed", reason="the gateway did not take the token",
        refresh=unused,
    )  # fmt: skip
    found = managed.report(store.records, "notes", failed)
    assert (found.connection.state, found.connection.revoking) == ("connected", 1)
    assert (
        sealing.Envelope.model_validate_json(store.rows("managed_connections")[0]["refresh"]) == old
    )
    (queued,) = managed.jobs(store.records).revoke
    assert (queued.retired, queued.refresh, queued.registration) == (True, unused, REGISTRATION)
    managed.report(store.records, "notes", Revoked(outcome="revoked", retired=unused.write))
    assert store.rows("managed_revocations") == []
    job = called_back(store)
    new = store.grant("test-secret-refresh-new-0123")
    said = Exchanged(attempt=job.attempt, outcome="connected", scopes=("notes:read",), refresh=new)
    found = managed.report(store.records, "notes", said)
    assert (found.connection.state, found.connection.revoking) == ("connected", 1)
    assert (
        sealing.Envelope.model_validate_json(store.rows("managed_connections")[0]["refresh"]) == new
    )
    (queued,) = managed.jobs(store.records).revoke
    assert (queued.retired, queued.refresh) == (True, old)
    # The registrar's report of it, told twice, settles it once.
    gone = Revoked(outcome="not_named", reason="names none", retired=old.write)
    found = managed.report(store.records, "notes", gone)
    assert found.connection.revoking == 0
    assert "the old grant was not revoked" in (found.connection.revocation or "")
    assert managed.report(store.records, "notes", gone).revision == found.revision
    assert managed.jobs(store.records).revoke == ()
    events = [e for e in store.records.events(name="notes") if e.operation == "revoked"]
    assert [e.detail["grant"] for e in events] == ["replaced", "unclaimed"]  # newest first
    with pytest.raises(ControlError, match="disconnect it first"):
        managed.connect(
            store.records, ADMIN, "notes", expected=store.connection().revision,
            origin="https://moved.example.test", binding=BINDING,
        )  # fmt: skip


@pytest.mark.parametrize("reconnect", [False, True])
def test_a_disconnect_during_an_exchange_revokes_the_grant_it_got(
    store: Store, reconnect: bool
) -> None:
    """Review M-1: a disconnect that comes while the exchange's job runs, after it asked to
    spend the code, ends the attempt; the job's report, its grant installed, is then no
    connection's, so its grant is queued and revoked beside the connection's own, and the
    disconnect says which grant came to what. Told twice, it is queued once."""
    store.registered()
    if reconnect:
        store.exchanged()
    held = store.rows("managed_connections")[0]["refresh"]
    job = called_back(store)
    managed.disconnect(store.records, ADMIN, "notes", expected=store.connection().revision)
    new = store.grant("test-secret-refresh-raced-01")
    said = Exchanged(attempt=job.attempt, outcome="connected", scopes=("notes:read",), refresh=new)
    found = managed.report(store.records, "notes", said).connection
    assert (found.state, found.step, found.revoking) == ("awaiting_connection", "disconnecting", 1)
    assert managed.report(store.records, "notes", said).connection.revoking == 1
    disconnect, unclaimed = managed.jobs(store.records).revoke
    assert (disconnect.retired, unclaimed.retired, unclaimed.refresh) == (False, True, new)
    assert disconnect.refresh == (sealing.Envelope.model_validate_json(held) if held else None)
    first = Revoked(outcome="revoked") if reconnect else Revoked(outcome="none")
    managed.report(store.records, "notes", first)
    found = managed.report(
        store.records, "notes", Revoked(outcome="revoked", retired=new.write)
    ).connection
    assert found.revoking == 0
    assert (found.revocation or "").endswith(
        "the grant an exchange got that the connection did not take was revoked at the "
        "authorization server (RFC 7009)"
    )
    assert ("revoked at the authorization server" if reconnect else "no grant was held") in (
        found.revocation or ""
    )
    assert store.rows("managed_revocations") == []


def test_a_late_exchange_is_queued_under_its_attempts_registration_or_refused(
    store: Store,
) -> None:
    """Third review, 5: an exchange's report that comes once its attempt ended has its
    grant queued under the registration the attempt was begun under; when that is no
    longer the connection's (the server changed, its registration dropped once revoked),
    the report is refused (409), for the registrar to revoke the grant with its own."""
    store.registered()
    job = called_back(store)
    managed.disconnect(store.records, ADMIN, "notes", expected=store.connection().revision)
    raced = store.grant("test-secret-refresh-raced-02")
    said = Exchanged(
        attempt=job.attempt, outcome="connected", scopes=("notes:read",), refresh=raced
    )
    managed.report(store.records, "notes", said)
    (queued,) = [found for found in managed.jobs(store.records).revoke if found.retired]
    assert (queued.refresh, queued.registration) == (raced, REGISTRATION)
    # Another attempt, its server then changed and its grant revoked: the registration goes.
    managed.report(store.records, "notes", Revoked(outcome="none"))
    managed.report(store.records, "notes", Revoked(outcome="revoked", retired=raced.write))
    job = called_back(store)
    revision = store.records.record("server", "notes").revision
    store.records.change(
        ADMIN, "server", "notes", Server(url="https://moved.example.test/mcp", auth="oauth"),
        expected=revision,
    )  # fmt: skip
    managed.report(store.records, "notes", Revoked(outcome="none"))
    assert store.connection().connection.registration is None
    late = Exchanged(
        attempt=job.attempt, outcome="connected", scopes=("notes:read",),
        refresh=store.grant("test-secret-refresh-late-03"),
    )  # fmt: skip
    with pytest.raises(ControlError, match="registrar's to revoke") as refused:
        managed.report(store.records, "notes", late)
    assert refused.value.kind == "conflict"
    assert store.rows("managed_revocations") == []


def test_a_grant_the_registrar_revoked_itself_is_said_with_the_connection(store: Store) -> None:
    """Third review, 6: a grant whose report control did not take, which the registrar
    revoked itself, is said beside the connection's revocations, with an event; it names
    the grant it was."""
    store.registered()
    store.exchanged()
    with pytest.raises(ValueError, match="named"):
        Revoked(outcome="revoked", orphan=True)
    said = Revoked(outcome="failed", reason="HTTP 400", retired=new_write(), orphan=True)
    found = managed.report(store.records, "notes", said).connection
    assert found.state == "connected"
    assert found.revocation == (
        "a grant whose report control could not take was not revoked (HTTP 400), so it stays "
        "valid there until its owner revokes it"
    )
    (event,) = [e for e in store.records.events(name="notes") if e.operation == "revoked"]
    assert (event.detail["grant"], event.detail["revocation"]) == ("orphan", "failed")


def test_a_queued_grant_that_breaks_a_check_is_refused_not_skipped(store: Store) -> None:
    """Third review's note: a queued grant is inserted once, a second of the same grant
    changing nothing, but a row that breaks one of the table's checks fails loudly."""
    store.registered()
    store.exchanged()
    grant = store.grant("test-secret-refresh-queued-04")
    with store.control.write() as tx:
        managed._queue(tx.sql, "notes", "unclaimed", REGISTRATION, grant)
        managed._queue(tx.sql, "notes", "unclaimed", REGISTRATION, grant)
    assert len(store.rows("managed_revocations")) == 1
    with store.control.write() as tx, pytest.raises(sqlite3.IntegrityError):
        managed._queue(
            tx.sql, "notes", cast(Any, "bogus"), REGISTRATION, store.grant("test-secret-x-05")
        )


def test_a_connection_shows_people_by_name_and_says_its_revocation(store: Store) -> None:
    """Review N4 and N5: no ``sub`` or admin flag in an answer; a disconnect says its grant
    is revoked at the authorization server's revocation endpoint, or, with none named, that
    it stays valid until its owner revokes it in the account's settings."""
    store.registered()
    store.exchanged()
    shown = json.dumps(store.connection().model_dump(mode="json"))
    assert "sub-carol" not in shown
    assert '"admin"' not in shown
    assert store.connection().connection.connected_by == "carol"
    made = managed.disconnect(store.records, ADMIN, "notes", expected=store.connection().revision)
    assert made.revocation_endpoint == REGISTRATION.revocation_endpoint
    (event,) = [e for e in store.records.events(name="notes") if e.operation == "disconnect"]
    upstream = str(event.detail["upstream"])
    assert "revoked at the authorization server (RFC 7009)" in upstream
    assert "account's own settings" in managed.upstream(None)
