# SPDX-License-Identifier: MIT
"""A managed ``oauth`` server's connection (docs/specs/managed-connectors-and-skills.md,
MC-51 to MC-60): one for the whole deployment, made by an admin's sign-in, shared by
every project given the server through its one provider, ``ss-mcp-<server>``.

- **Connect** (``connect``, an admin's from the app or the operator's from the CLI): the
  first asks a discovery and registration of the registrar (``discovering``); once its
  registration stands for the workspace's callback, each makes an **attempt**: a random
  ``state``, kept as its SHA-256 alone; a PKCE verifier, sealed in this process to the
  registrar's key (``contracts.oauth``), and its S256 challenge; the scopes asked; and
  ``resource``. The authorization URL, with the state in it, is answered to whoever began
  the attempt and is kept nowhere. A new attempt ends the open one.
- **Callback** (``callback``): taken only in an admin's session, for an open attempt within
  its ten minutes, once; ``iss`` must be the issuer when it is sent and when the
  authorization server says it sends it (RFC 9207). The code is sealed at once to the
  registrar's key, and the registrar exchanges it (``jobs``, ``report``): the verifier and
  code are then cleared, as SQLite's ``secure_delete`` overwrites them.
- **Live** (``LIVE``): ``connected``; ``scope_needed`` once a call was answered 403
  ``insufficient_scope`` (``trouble``), with the scopes asked; ``reconnect_needed`` once
  the gateway's refresh is parked (``reauthorize``, ``fix_configuration``) or a rotation
  a 401 asked failed. While live, the server is served (``managed.connectors``), and past
  the access token's expiry its calls are refused by control (``View.closed``). Nothing
  reconnects on its own (D66): Reconnect is a new attempt, asking the union of scopes.
- **Disconnect** (``disconnect``): the gateway's refresh configuration is deleted by the
  registrar, then the provider, once no connector sandbox attaches it (MC-45). No token is
  ours to revoke: the gateway holds the refresh token (MC-56, option A), so the grant is
  revoked at the authorization server by its owner, which the disconnect says, naming its
  revocation endpoint when the metadata names one.

Every change is an event of the server (MC-60), never a token, code, verifier, state or
client secret: the attempt begun (who, which way), the callback (the session's user, the
outcome), the discovery and the exchange (issuer, client ID, scopes, expiry), each refresh
failure the registrar reads, each scope request, 401, reconnect and disconnect.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import secrets
import sqlite3
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Final, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import StringConstraints, ValidationError

from sandbox_science.contracts.model import Contract
from sandbox_science.contracts.oauth import (
    ATTEMPT_SECONDS,
    ConnectionReport,
    Discovered,
    DiscoveryJob,
    Exchanged,
    ExchangeJob,
    Host,
    ManagedConnections,
    Millis,
    Reason,
    Recovery,
    Refreshed,
    Registration,
    Scopes,
    Token,
    Unrefresh,
    Watched,
    redirect_uri,
    seal_value,
)
from sandbox_science.contracts.sealing import Envelope, SealingError, WriteId, new_write, sealed_now
from sandbox_science.orchestrator.control import ControlError, ControlStore
from sandbox_science.orchestrator.control.errors import (
    CONFLICT,
    INVALID_REQUEST,
    NOT_FOUND,
    UNAVAILABLE,
)
from sandbox_science.orchestrator.documents import DocumentStore

from .approvals import OBSERVER
from .credentials import sealing_key, state_dir
from .records import Actor, Record, Server
from .store import LIVE, UNREADABLE, ManagedRecords, event, now, row, securely, tolerant

_log = logging.getLogger(__name__)

CALLBACK_FILE: Final = "oauth-callback.json"
"""The workspace's redirect URI, which it records in control's state directory at its
start, for the CLI's attempts: the origin its sessions are on."""
PARKED: Final = frozenset({"reauthorize", "fix_configuration"})
"""The gateway's recovery actions that park a refresh until a new grant (MC-58)."""
EXCHANGE_SECONDS: Final = ATTEMPT_SECONDS
"""How long after its callback an attempt waits for the registrar's exchange."""
_STATE_BYTES: Final = 512
_CODE: Final = 8192
_WORD: Final = re.compile(r"[a-z0-9_]{1,64}")
"""An OAuth error code as an event may keep it."""
_SCOPE: Final = re.compile(r"[\x21\x23-\x5B\x5D-\x7E]{1,128}")
"""An OAuth scope token (RFC 6749, 3.3)."""

type State = Literal[
    "awaiting_connection", "connecting", "connected", "scope_needed", "reconnect_needed"
]
type Step = Literal[
    "discovering", "awaiting_auth_hosts", "ready", "signing_in", "exchanging", "disconnecting"
]


class RefreshSeen(Contract):
    """The gateway's refresh status as the registrar last read it."""

    status: Token | None = None
    recovery: Recovery | None = None
    failure: Token | None = None


class Connection(Contract):
    """An ``oauth`` server's connection: never a token, a code, a verifier, a state or a
    client secret (MC-1, MC-56)."""

    state: State = "awaiting_connection"
    step: Step | None = None
    """What is under way: a discovery (or its wait for the auth hosts), a registration
    ready for an attempt, an attempt's sign-in, its exchange, or a disconnect."""
    reason: Reason | None = None
    """Why the last step failed or waits; never a value."""
    host: Host | None = None
    """The host a discovery waits for the helper policy to list (``awaiting_auth_hosts``)."""
    discovery: WriteId | None = None
    redirect_uri: Annotated[str, StringConstraints(max_length=2048)] | None = None
    """The redirect URI the discovery asked registers."""
    by: Actor | None = None
    """Who began what is under way, or last disconnected it."""
    registration: Registration | None = None
    refused_client: bool = False
    """The last exchange's client was refused (``invalid_client``): the next connect
    registers anew."""
    attempt: WriteId | None = None
    scopes: Scopes = ()
    """The scopes granted."""
    wanted: Scopes = ()
    """Scopes a call was refused for (``insufficient_scope``), not granted yet."""
    expires_at: Millis | None = None
    """The access token's expiry, as the gateway reports it."""
    connected_by: Actor | None = None
    connected_at: Annotated[str, StringConstraints(max_length=64)] | None = None
    refresh: RefreshSeen | None = None
    rotate: bool = False
    """A call was answered 401 since the last rotation: the registrar rotates once."""

    @property
    def live(self) -> bool:
        return self.state in LIVE


class Shown(Contract):
    """A connection as the routes and the CLI answer it: never a secret or a URL with a
    state in it."""

    server: str
    revision: int
    changed: str
    connection: Connection
    attempt: Mapping[str, object] | None = None
    """The open attempt: who began it, which way, and until when its callback is taken."""
    revocation: str | None = None
    """Where the grant is revoked upstream (the metadata's revocation endpoint), if named."""


@dataclass(frozen=True)
class Started:
    """What a connect made: the connection, and for an attempt its authorization URL, which
    holds the state and is answered to its initiator alone."""

    shown: Shown
    url: str | None = None
    expires: str | None = None


def record_callback(state: Path, origin: str) -> None:
    """The workspace's redirect URI, ``<origin>/oauth/callback``, recorded in control's
    state directory at the workspace's start for the CLI's attempts; an origin that is not
    one a redirect URI may be (an http:// one off loopback) removes it."""
    path = state / CALLBACK_FILE
    try:
        uri = redirect_uri(f"{origin.rstrip('/')}/oauth/callback")
    except ValueError:
        path.unlink(missing_ok=True)
        return
    temporary = path.with_name(f".{CALLBACK_FILE}.{secrets.token_hex(4)}")
    temporary.write_text(json.dumps({"redirect_uri": uri}) + "\n", encoding="utf-8")
    temporary.replace(path)


def recorded_callback(state: Path) -> str:
    """The redirect URI the workspace recorded; refused when it recorded none."""
    try:
        found = json.loads((state / CALLBACK_FILE).read_bytes()[:4096])
        return redirect_uri(str(found["redirect_uri"]))
    except (OSError, ValueError, KeyError, TypeError):
        raise ControlError(
            UNAVAILABLE,
            "the workspace has recorded no callback: it records its origin's "
            "/oauth/callback at its start, over https, or plain http on loopback only",
        ) from None


# Reads.


def stored(db: sqlite3.Connection, server: str) -> tuple[int, Connection, str]:
    """The server's connection, its revision and when it changed; revision 0 for none."""
    found = db.execute(
        "SELECT revision, body, changed FROM managed_connections WHERE server=?", (server,)
    ).fetchone()
    if found is None:
        return 0, Connection(), ""
    try:
        return int(found[0]), Connection.model_validate_json(found[1]), str(found[2])
    except ValidationError:
        raise ControlError(
            INVALID_REQUEST, f"server {server}'s connection cannot be read"
        ) from None


def shown(db: sqlite3.Connection, server: str) -> Shown:
    revision, body, changed = stored(db, server)
    attempt = None
    if body.attempt is not None:
        found = db.execute(
            "SELECT outcome, actor, expires FROM managed_attempts WHERE attempt=?", (body.attempt,)
        ).fetchone()
        if found is not None and found[0] in ("open", "called_back"):
            by = Actor.model_validate_json(found[1])
            attempt = {"by": by.shown, "way": by.way, "expires": found[2], "outcome": found[0]}
    revocation = body.registration.revocation_endpoint if body.registration else None
    return Shown(
        server=server, revision=revision, changed=changed, connection=body, attempt=attempt,
        revocation=revocation,
    )  # fmt: skip


def connection(records: ManagedRecords, server: str) -> Shown:
    """A server's connection: one that is not an ``oauth`` server's is refused."""
    with records.control.read() as tx, tolerant():
        _oauth(row(tx.sql, "server", server), server, active=False)
        return shown(tx.sql, server)


def connections(records: ManagedRecords) -> list[Shown]:
    """Every ``oauth`` server's connection that is not removed."""
    if records.control.missing:
        return []
    with records.control.read() as tx, tolerant():
        names = [
            name
            for (name,) in tx.sql.execute(
                "SELECT name FROM managed_records WHERE kind='server' AND status!='removed' "
                "AND json_extract(body, '$.auth')='oauth' ORDER BY name"
            ).fetchall()
        ]
        return [shown(tx.sql, name) for name in names]


def live(db: sqlite3.Connection) -> dict[str, Connection]:
    """Each connection whose provider holds a token its connectors use."""
    found: dict[str, Connection] = {}
    for server, body in db.execute("SELECT server, body FROM managed_connections").fetchall():
        try:
            parsed = Connection.model_validate_json(body)
        except ValidationError:
            continue  # one that does not read serves nothing
        if parsed.live:
            found[str(server)] = parsed
    return found


def holds(db: sqlite3.Connection, server: str) -> bool:
    """Whether ``ss-mcp-<server>`` holds, or is about to hold, what its connection uses:
    live, or an exchange under way, or a disconnect whose refresh configuration the
    registrar has not deleted yet (MC-59: the refresh configuration first, then the
    provider). A connection that does not read is taken to hold it: nothing is deleted on a
    doubt."""
    try:
        _, body, _ = stored(db, server)
    except ControlError:
        return True
    return body.live or body.step in ("exchanging", "disconnecting")


# Changes.


def connect(
    records: ManagedRecords,
    actor: Actor,
    server: str,
    *,
    expected: int,
    callback: str,
    scopes: Collection[str] = (),
) -> Started:
    """Connect ``server``, or reconnect it while it is live, asking the union of what was
    granted, what a call was refused for and ``scopes`` (MC-54, MC-58): a discovery when
    its registration is not for ``callback`` (or was refused), else an attempt."""
    uri = _uri(callback)
    folder = state_dir(records)
    made: list[Started] = []

    def connecting(db: sqlite3.Connection) -> Shown:
        record = _oauth(row(db, "server", server), server, active=True)
        revision, body, _ = stored(db, server)
        if revision != expected:
            raise ControlError(
                CONFLICT, f"server {server}'s connection is at revision {revision}, not "
                f"{expected}: read it again",
            )  # fmt: skip
        if body.step in ("exchanging", "disconnecting"):
            raise ControlError(CONFLICT, f"server {server}'s {body.step} is under way: wait for it")
        asked = _asked(record, body, scopes)
        operation = "reconnect" if body.live else "connect"
        registration = body.registration
        if registration is None or registration.redirect_uri != uri or body.refused_client:
            _ended(db, body, "a new discovery began")
            if body.step not in ("discovering", "awaiting_auth_hosts") or body.redirect_uri != uri:
                body = body.model_copy(
                    update={"discovery": new_write(), "redirect_uri": uri, "host": None,
                            "step": "discovering"},
                )  # fmt: skip
            body = body.model_copy(update={"by": actor, "reason": None, "attempt": None})
            body = _flowing(body)
            note = {"step": "discovering", "redirect_uri": uri, "scopes": list(asked)}
            done = _put(db, actor, operation, server, revision, body, note)
            made.append(Started(done))
            return done
        key = sealing_key(folder)
        attempt, state, verifier = new_write(), _random(32), _random(64)
        bound = registration.bound(key.deployment, server, attempt, "verifier", sealed_now())
        try:
            sealed = seal_value(key, bound, verifier)
        except (SealingError, ImportError) as exc:
            raise ControlError(UNAVAILABLE, f"the verifier cannot be sealed: {exc}") from None
        _ended(db, body, "a new attempt began")
        expires = _at(datetime.now(UTC) + timedelta(seconds=ATTEMPT_SECONDS))
        detail = {
            "scopes": list(asked),
            "issuer": registration.issuer,
            "client_id": registration.client_id,
            "redirect_uri": uri,
        }
        db.execute(
            "INSERT INTO managed_attempts(attempt, server, state_sha256, outcome, verifier, "
            "actor, created, expires, detail) VALUES(?,?,?,?,?,?,?,?,?)",
            (attempt, server, _digest(state), "open", sealed.model_dump_json(),
             actor.model_dump_json(), now(), expires, json.dumps(detail, sort_keys=True)),
        )  # fmt: skip
        body = _flowing(
            body.model_copy(
                update={"step": "signing_in", "attempt": attempt, "by": actor, "reason": None}
            )
        )
        note = {"attempt": attempt, "step": "signing_in", **detail}
        done = _put(db, actor, operation, server, revision, body, note)
        url = _authorization_url(registration, uri, asked, state, _challenge(verifier))
        made.append(Started(done, url, expires))
        return done

    records.write(actor, "connect", "server", server, connecting)
    return made[-1]


def callback(
    records: ManagedRecords,
    actor: Actor,
    state: str,
    *,
    code: str | None = None,
    iss: str | None = None,
    error: str | None = None,
) -> Shown:
    """The authorization server's answer, as the admin's browser carried it (MC-54): taken
    only in an admin's session (``ManagedRecords.write`` refuses anyone else), once, for an
    open attempt within its ten minutes, whose issuer matches; the code sealed at once to
    the registrar's key. An ``error`` ends the attempt."""
    if not 0 < len(state) <= _STATE_BYTES or not state.isascii() or not state.isprintable():
        raise ControlError(INVALID_REQUEST, "that is not an attempt's state")
    digest = _digest(state)
    with records.control.read() as tx:
        found = tx.sql.execute(
            "SELECT server FROM managed_attempts WHERE state_sha256=?", (digest,)
        ).fetchone()
    if found is None:

        def unknown(_: sqlite3.Connection) -> None:
            raise ControlError(NOT_FOUND, "no attempt has this state: begin the connection again")

        records.write(actor, "callback", None, "oauth-callback", unknown)
    server = str(found[0]) if found is not None else ""
    folder = state_dir(records)

    def called(db: sqlite3.Connection) -> Shown:
        attempt, outcome, expires, detail = db.execute(
            "SELECT attempt, outcome, expires, detail FROM managed_attempts WHERE state_sha256=?",
            (digest,),
        ).fetchone()
        revision, body, _ = stored(db, server)
        if outcome != "open" or body.attempt != attempt:
            raise ControlError(CONFLICT, "this attempt's callback was taken, or it ended")
        if datetime.fromisoformat(expires) < datetime.now(UTC):
            raise ControlError(CONFLICT, "this attempt expired: connect again")
        registration = body.registration
        made = json.loads(detail)
        if registration is None or registration.issuer != made.get("issuer"):
            raise ControlError(CONFLICT, "the server's registration changed since this attempt")
        if iss is not None and iss != registration.issuer:
            raise ControlError(
                CONFLICT,
                "the answer names another authorization server than the attempt's (RFC 9207)",
            )
        if iss is None and registration.iss_required:
            raise ControlError(
                CONFLICT,
                "the authorization server says it names itself in its answer, and this "
                "answer names none (RFC 9207)",
            )
        if error is not None:
            said = error if _WORD.fullmatch(error) else "an error it did not name in OAuth's words"
            reason = f"the authorization server answered {said}"
            _finish(db, attempt, "failed", actor, {"error": said})
            body = _flowing(
                body.model_copy(update={"step": None, "attempt": None, "reason": reason})
            )
            return _put(
                db, actor, "callback", server, revision, body, {"attempt": attempt, "error": said}
            )
        if (
            code is None
            or not 0 < len(code) <= _CODE
            or not code.isascii()
            or not code.isprintable()
        ):
            raise ControlError(INVALID_REQUEST, "the answer carries no authorization code")
        key = sealing_key(folder)
        bound = registration.bound(key.deployment, server, attempt, "code", sealed_now())
        try:
            sealed = seal_value(key, bound, code)
        except (SealingError, ImportError) as exc:
            raise ControlError(UNAVAILABLE, f"the code cannot be sealed: {exc}") from None
        db.execute(
            "UPDATE managed_attempts SET outcome='called_back', code=?, completed_by=? "
            "WHERE attempt=?",
            (sealed.model_dump_json(), actor.model_dump_json(), attempt),
        )
        body = body.model_copy(update={"step": "exchanging"})
        return _put(db, actor, "callback", server, revision, body, {"attempt": attempt})

    return records.write(actor, "callback", "server", server, called)


def disconnect(records: ManagedRecords, actor: Actor, server: str, *, expected: int) -> Shown:
    """Disconnect ``server`` (MC-59): its attempt ended, its connection
    ``awaiting_connection`` at once, so that no project is given it, and the registrar asked
    to delete the gateway's refresh configuration, then the provider once no connector
    sandbox attaches it."""

    def disconnecting(db: sqlite3.Connection) -> Shown:
        _oauth(row(db, "server", server), server, active=False)
        revision, body, _ = stored(db, server)
        if revision != expected:
            raise ControlError(
                CONFLICT, f"server {server}'s connection is at revision {revision}, not "
                f"{expected}: read it again",
            )  # fmt: skip
        if not body.live and body.step is None:
            raise ControlError(CONFLICT, f"server {server} is not connected")
        _ended(db, body, "disconnected")
        held = body.live or body.step == "exchanging"
        body = body.model_copy(
            update={"state": "awaiting_connection", "step": "disconnecting" if held else None,
                    "attempt": None, "by": actor, "reason": None, "rotate": False,
                    "wanted": (), "expires_at": None, "refresh": None},
        )  # fmt: skip
        revocation = body.registration.revocation_endpoint if body.registration else None
        note = {"revocation": revocation, "upstream": "the grant is revoked by its owner"}
        return _put(db, actor, "disconnect", server, revision, body, note)

    return records.write(actor, "disconnect", "server", server, disconnecting)


# The workspace's: its routes reach the store through these alone (B-17, E-12).


def record_app_callback(documents: DocumentStore, origin: str) -> None:
    """``record_callback`` for the workspace serving ``origin``, in its store's state."""
    record_callback(state_dir(ManagedRecords(documents.control)), origin)


def connections_by_app(documents: DocumentStore) -> list[Shown]:
    return connections(ManagedRecords(documents.control))


def connection_by_app(documents: DocumentStore, server: str) -> Shown:
    return connection(ManagedRecords(documents.control), server)


def connect_by_app(
    documents: DocumentStore,
    actor: Actor,
    server: str,
    *,
    expected: int,
    scopes: Collection[str] = (),
) -> Started:
    """An admin's Connect or Reconnect from the app, to the redirect URI the workspace
    recorded at its start."""
    records = ManagedRecords(documents.control)
    uri = recorded_callback(state_dir(records))
    return connect(records, actor, server, expected=expected, callback=uri, scopes=scopes)


def disconnect_by_app(
    documents: DocumentStore, actor: Actor, server: str, *, expected: int
) -> Shown:
    return disconnect(ManagedRecords(documents.control), actor, server, expected=expected)


def callback_by_app(
    documents: DocumentStore,
    actor: Actor,
    state: str,
    *,
    code: str | None = None,
    iss: str | None = None,
    error: str | None = None,
) -> Shown:
    records = ManagedRecords(documents.control)
    return callback(records, actor, state, code=code, iss=iss, error=error)


# The registrar's side.


def jobs(records: ManagedRecords) -> ManagedConnections:
    """What the registrar has to do (``GET /managed/connections``), once what has expired
    is ended: never a value but sealed. An exchange's provider is recorded as one of the
    registrar's that may hold a value (``managed_providers``) before it is handed out, as
    an envelope's is (``credentials.pending``)."""
    if records.control.missing:
        return ManagedConnections()
    _sweep(records)
    discover: list[DiscoveryJob] = []
    exchange: list[ExchangeJob] = []
    unrefresh: list[Unrefresh] = []
    watch: list[Watched] = []
    with records.control.read() as tx, tolerant():
        for server, body, secret in tx.sql.execute(
            "SELECT server, body, secret FROM managed_connections ORDER BY server"
        ).fetchall():
            try:
                found = Connection.model_validate_json(body)
            except ValidationError:
                continue
            target = row(tx.sql, "server", server)
            provider = f"ss-mcp-{server}"
            record = (
                target.body
                if target is not None
                and target.status != "removed"
                and target.state != UNREADABLE
                and isinstance(target.body, Server)
                and target.body.auth == "oauth"
                else None
            )
            active = record is not None
            if found.step == "disconnecting":
                unrefresh.append(Unrefresh(server=server, provider=provider))
            elif found.step in ("discovering", "awaiting_auth_hosts") and record is not None:
                if record.url is not None and found.discovery and found.redirect_uri:
                    discover.append(
                        DiscoveryJob(
                            server=server, write=found.discovery, url=record.url,
                            redirect_uri=found.redirect_uri, scopes=record.scopes,
                        )
                    )  # fmt: skip
            elif found.step == "exchanging" and active and found.registration is not None:
                job = _exchange(tx.sql, server, provider, found, secret)
                if job is not None:
                    exchange.append(job)
            if found.live and active and found.step != "disconnecting":
                watch.append(Watched(server=server, provider=provider, rotate=found.rotate))
    if exchange:
        with records.control.write() as tx:
            tx.sql.executemany(
                "INSERT OR IGNORE INTO managed_providers VALUES(?,?,?)",
                [(job.server, job.provider, now()) for job in exchange],
            )
    return ManagedConnections(
        discover=tuple(discover[:64]), exchange=tuple(exchange[:64]),
        unrefresh=tuple(unrefresh[:64]), watch=tuple(watch[:64]),
    )  # fmt: skip


def report(records: ManagedRecords, server: str, said: ConnectionReport) -> Shown:
    """The registrar's outcome for ``server`` (MC-53 to MC-59), attributed to who began
    what it reports on, the registrar named in the event. A report of something no longer
    under way is refused, and changes nothing."""
    with records.control.read() as tx:
        _, body, _ = stored(tx.sql, server)
        actor = body.by
        if isinstance(said, Exchanged):
            found = tx.sql.execute(
                "SELECT completed_by FROM managed_attempts WHERE attempt=? AND server=?",
                (said.attempt, server),
            ).fetchone()
            if found is not None and found[0] is not None:
                actor = Actor.model_validate_json(found[0])
        elif isinstance(said, Refreshed):
            actor = body.connected_by or actor
    actor = actor or Actor(way="cli", name="registrar")
    operation = {"discovered": "discovered", "exchanged": "exchanged", "refresh": "refresh",
                 "unrefreshed": "disconnected"}[said.kind]  # fmt: skip

    def reported(db: sqlite3.Connection) -> Shown:
        revision, body, _ = stored(db, server)
        if isinstance(said, Discovered):
            return _discovered(db, actor, server, revision, body, said)
        if isinstance(said, Exchanged):
            return _exchanged(db, actor, server, revision, body, said)
        if isinstance(said, Refreshed):
            return _refreshed(db, actor, server, revision, body, said)
        if body.step != "disconnecting":
            raise ControlError(CONFLICT, f"server {server} is not being disconnected")
        body = body.model_copy(update={"step": None})
        return _put(db, actor, operation, server, revision, body, {"by": "registrar"})

    return records.write(actor, operation, "server", server, reported, refusal={"by": "registrar"})


def trouble(
    control: ControlStore,
    project: str,
    server: str,
    kind: Literal["insufficient_scope", "unauthorized"],
    scopes: Collection[str] = (),
) -> None:
    """What a connector's call met at a live connection's server (MC-58), as control's
    hub relays it: ``insufficient_scope``, which makes it ``scope_needed`` with the scopes
    the server asked, or a 401, which asks the registrar to rotate once. Recorded as
    control's (``OBSERVER``), only when it changes the connection: a server cannot grow
    the events past one a scope it names, at most 32."""
    with control.write() as tx:
        db = tx.sql
        revision, body, _ = stored(db, server)
        if not body.live:
            return
        if kind == "unauthorized":
            if body.rotate:
                return
            changed = body.model_copy(update={"rotate": True})
            note: dict[str, object] = {"by": "connector", "project": project}
        else:
            asked = tuple(s for s in scopes if s not in body.scopes)
            wanted = tuple(dict.fromkeys((*body.wanted, *asked)))[:32]
            state = "reconnect_needed" if body.state == "reconnect_needed" else "scope_needed"
            if wanted == body.wanted and state == body.state:
                return
            changed = body.model_copy(update={"wanted": wanted, "state": state})
            note = {"by": "connector", "project": project, "scopes": list(asked)}
        _put(db, OBSERVER, kind, server, revision, changed, note)


# What a report changes.


def _discovered(
    db: sqlite3.Connection, actor: Actor, server: str, revision: int, body: Connection,
    said: Discovered,
) -> Shown:  # fmt: skip
    if body.discovery != said.write or body.step not in ("discovering", "awaiting_auth_hosts"):
        raise ControlError(CONFLICT, f"discovery {said.write} is not server {server}'s now")
    note: dict[str, object] = {"by": "registrar", "outcome": said.outcome}
    if said.outcome == "awaiting_auth_hosts":
        if body.step == "awaiting_auth_hosts" and body.host == said.host:
            return shown(db, server)  # said already
        body = body.model_copy(update={"step": "awaiting_auth_hosts", "host": said.host,
                                       "reason": said.reason or None})  # fmt: skip
        return _put(db, actor, "discovered", server, revision, body, {**note, "host": said.host})
    if said.outcome == "failed" or said.registration is None:
        body = _flowing(body.model_copy(update={"step": None, "reason": said.reason or None}))
        return _put(
            db, actor, "discovered", server, revision, body, {**note, "reason": said.reason}
        )
    registration = said.registration
    if registration.redirect_uri != body.redirect_uri:
        raise ControlError(CONFLICT, "the registration is for another redirect URI")
    secret = said.secret.model_dump_json() if said.secret is not None else None
    body = body.model_copy(
        update={"registration": registration, "step": "ready", "host": None, "reason": None,
                "refused_client": False},
    )  # fmt: skip
    note |= {
        "issuer": registration.issuer,
        "client_id": registration.client_id,
        "auth_method": registration.auth_method,
        "scopes": list(registration.scopes),
        "revocation": registration.revocation_endpoint,
    }
    return _put(db, actor, "discovered", server, revision, body, note, secret=(secret,))


def _exchanged(
    db: sqlite3.Connection, actor: Actor, server: str, revision: int, body: Connection,
    said: Exchanged,
) -> Shown:  # fmt: skip
    found = db.execute(
        "SELECT outcome FROM managed_attempts WHERE attempt=? AND server=?", (said.attempt, server)
    ).fetchone()
    if found is None or found[0] != "called_back" or body.attempt != said.attempt:
        raise ControlError(CONFLICT, f"attempt {said.attempt} is not exchanging now")
    registration = body.registration
    note: dict[str, object] = {
        "by": "registrar",
        "attempt": said.attempt,
        "outcome": said.outcome,
        "issuer": registration.issuer if registration else None,
        "client_id": registration.client_id if registration else None,
    }
    if said.outcome == "failed":
        _finish(db, said.attempt, "failed", None, {"reason": said.reason})
        body = _flowing(
            body.model_copy(
                update={
                    "step": None,
                    "attempt": None,
                    "reason": said.reason or None,
                    "refused_client": said.refused_client,
                },
            )
        )
        note |= {"reason": said.reason, "revoked": said.revoked}
        return _put(db, actor, "exchanged", server, revision, body, note)
    _finish(db, said.attempt, "done", None, {"scopes": list(said.scopes)})
    wanted = tuple(scope for scope in body.wanted if scope not in said.scopes)
    by = db.execute(
        "SELECT completed_by FROM managed_attempts WHERE attempt=?", (said.attempt,)
    ).fetchone()
    completed = Actor.model_validate_json(by[0]) if by and by[0] else actor
    body = body.model_copy(
        update={"state": "scope_needed" if wanted else "connected", "step": None,
                "attempt": None, "reason": None, "scopes": said.scopes, "wanted": wanted,
                "expires_at": said.expires_at, "connected_by": completed,
                "connected_at": now(), "refresh": None, "rotate": False},
    )  # fmt: skip
    note |= {"scopes": list(said.scopes), "expires_at": said.expires_at}
    return _put(db, actor, "exchanged", server, revision, body, note)


def _refreshed(
    db: sqlite3.Connection, actor: Actor, server: str, revision: int, body: Connection,
    said: Refreshed,
) -> Shown:  # fmt: skip
    if not body.live:
        raise ControlError(CONFLICT, f"server {server} is not connected")
    seen = RefreshSeen(status=said.status, recovery=said.recovery, failure=said.failure)
    failed_rotation = said.rotated and body.rotate and bool(said.recovery or said.reason)
    if said.recovery in PARKED or failed_rotation:
        state = "reconnect_needed"
    else:
        state = "scope_needed" if body.wanted else "connected"
    update: dict[str, object] = {"refresh": seen, "state": state}
    if said.expires_at is not None:
        update["expires_at"] = said.expires_at
    if said.rotated:
        update["rotate"] = False
    if state == "reconnect_needed":
        why = said.reason or f"the gateway's refresh needs {said.recovery} ({said.failure or '-'})"
        update["reason"] = why
    elif body.state == "reconnect_needed":
        update["reason"] = None
    changed = body.model_copy(update=update)
    if changed == body:
        return shown(db, server)
    failing = said.recovery is not None and seen != body.refresh
    if state == body.state and not failing:
        # The expiry moved, a rotation was made or a sound status first read: no event, as
        # every mint moves the expiry.
        db.execute(
            "UPDATE managed_connections SET revision=revision+1, body=?, changed=? WHERE server=?",
            (changed.model_dump_json(), now(), server),
        )
        return shown(db, server)
    operation = (
        "refresh_failed" if said.recovery is not None or state == "reconnect_needed" else "refresh"
    )
    note = {"by": "registrar", "status": said.status, "recovery": said.recovery,
            "failure": said.failure, "state": state, "rotated": said.rotated}  # fmt: skip
    return _put(db, actor, operation, server, revision, changed, note)


# Helpers.


def _exchange(
    db: sqlite3.Connection, server: str, provider: str, found: Connection, secret: str | None
) -> ExchangeJob | None:
    registration = found.registration
    attempt = db.execute(
        "SELECT attempt, verifier, code, detail FROM managed_attempts WHERE server=? "
        "AND outcome='called_back'",
        (server,),
    ).fetchone()
    if attempt is None or registration is None or attempt[0] != found.attempt:
        return None
    try:
        return ExchangeJob(
            server=server,
            provider=provider,
            attempt=attempt[0],
            registration=registration,
            scopes=tuple(json.loads(attempt[3]).get("scopes", ())),
            verifier=Envelope.model_validate_json(attempt[1]),
            code=Envelope.model_validate_json(attempt[2]),
            secret=Envelope.model_validate_json(secret) if secret is not None else None,
        )
    except (ValidationError, TypeError, ValueError):
        return None  # nothing opens it: it expires


def _sweep(records: ManagedRecords) -> None:
    """End what expired: an attempt whose callback did not come within ten minutes, or
    whose exchange did not come within ten more; and the flow of a server that was removed,
    whose refresh configuration is then deleted as a disconnect's (MC-45)."""
    moment = datetime.now(UTC)
    with records.control.read() as tx:
        due = [
            (attempt, server, outcome)
            for attempt, server, outcome, expires in tx.sql.execute(
                "SELECT attempt, server, outcome, expires FROM managed_attempts "
                "WHERE outcome IN ('open', 'called_back')"
            ).fetchall()
            if datetime.fromisoformat(expires)
            + (timedelta(seconds=EXCHANGE_SECONDS) if outcome == "called_back" else timedelta())
            < moment
        ]
        orphans = [
            server
            for (server,) in tx.sql.execute(
                "SELECT c.server FROM managed_connections c LEFT JOIN managed_records r "
                "ON r.kind='server' AND r.name=c.server WHERE (r.name IS NULL "
                "OR r.status='removed' OR json_extract(r.body, '$.auth')!='oauth') "
                "AND (json_extract(c.body, '$.state') IN ('connected', 'scope_needed', "
                "'reconnect_needed') OR (json_extract(c.body, '$.step') IS NOT NULL "
                "AND json_extract(c.body, '$.step')!='disconnecting'))"
            ).fetchall()
        ]
    if not due and not orphans:
        return
    with records.control.write() as tx:
        for attempt, server, outcome in due:
            why = (
                "its callback did not come within ten minutes"
                if outcome == "open"
                else "the registrar did not exchange its code in time"
            )
            revision, body, _ = stored(tx.sql, server)
            _finish(tx.sql, attempt, "failed", None, {"reason": why})
            if body.attempt == attempt:
                body = _flowing(
                    body.model_copy(update={"step": None, "attempt": None, "reason": why})
                )
                _put(tx.sql, body.by or OBSERVER, "expired", server, revision, body,
                     {"attempt": attempt, "reason": why, "by": "control"})  # fmt: skip
        for server in orphans:
            revision, body, _ = stored(tx.sql, server)
            _ended(tx.sql, body, "its server was removed")
            held = body.live or body.step == "exchanging"
            body = body.model_copy(
                update={"state": "awaiting_connection", "attempt": None,
                        "step": "disconnecting" if held else None,
                        "reason": "its server was removed or is no oauth server now"},
            )  # fmt: skip
            _put(tx.sql, body.by or OBSERVER, "disconnect", server, revision, body,
                 {"by": "control", "reason": "its server was removed"})  # fmt: skip


def _put(
    db: sqlite3.Connection,
    actor: Actor,
    operation: str,
    server: str,
    revision: int,
    body: Connection,
    note: Mapping[str, object],
    *,
    secret: tuple[str | None] | None = None,
) -> Shown:
    """Write the connection at its next revision, with the server's event (MC-60); with
    ``secret``, its registration's sealed client secret replaced, what it held overwritten
    in the file (``securely``)."""
    if revision and secret is not None:
        securely(
            db,
            server,
            "UPDATE managed_connections SET revision=?, body=?, secret=?, changed=? WHERE server=?",
            (revision + 1, body.model_dump_json(), secret[0], now(), server),
        )
    elif revision:
        db.execute(
            "UPDATE managed_connections SET revision=?, body=?, changed=? WHERE server=?",
            (revision + 1, body.model_dump_json(), now(), server),
        )
    else:
        db.execute(
            "INSERT INTO managed_connections(server, revision, body, secret, changed) "
            "VALUES(?,1,?,?,?)",
            (server, body.model_dump_json(), secret[0] if secret else None, now()),
        )
    with tolerant():
        record = row(db, "server", server)
    at = record.revision if record is not None else 0
    detail = {**note, "connection": revision + 1, "state": body.state, "step": body.step}
    event(db, actor, operation, "server", server, at, at, detail)
    return shown(db, server)


def _finish(
    db: sqlite3.Connection,
    attempt: str,
    outcome: Literal["done", "failed"],
    actor: Actor | None,
    detail: dict[str, object],
) -> None:
    """End ``attempt``, its verifier and code overwritten in the file (``securely``)."""
    found = db.execute(
        "SELECT server, detail FROM managed_attempts WHERE attempt=?", (attempt,)
    ).fetchone()
    if found is None:
        return
    merged = {**json.loads(found[1]), **detail}
    completed = actor.model_dump_json() if actor is not None else None
    securely(
        db,
        str(found[0]),
        "UPDATE managed_attempts SET outcome=?, verifier=NULL, code=NULL, "
        "completed_by=coalesce(completed_by, ?), detail=? WHERE attempt=? "
        "AND outcome IN ('open', 'called_back')",
        (outcome, completed, json.dumps(merged, sort_keys=True), attempt),
    )


def _ended(db: sqlite3.Connection, body: Connection, why: str) -> None:
    """End the connection's open attempt, if any: a new one, a discovery or a disconnect
    supersedes it."""
    if body.attempt is not None:
        _finish(db, body.attempt, "failed", None, {"reason": why})


def _flowing(body: Connection) -> Connection:
    """``body`` with its state as its flow makes it: a live connection keeps its own while
    a reconnect is under way; otherwise ``connecting`` while something is, else
    ``awaiting_connection``."""
    if body.live:
        return body
    return body.model_copy(
        update={"state": "connecting" if body.step is not None else "awaiting_connection"}
    )


def _oauth(record: Record | None, server: str, *, active: bool) -> Server:
    """Refuse a server that is not an ``oauth`` server's readable record, active when
    ``active``, with its URL and its own provider."""
    if record is None or record.status == "removed" or record.state == UNREADABLE:
        raise ControlError(NOT_FOUND, f"there is no server {server}")
    body = record.body
    if not isinstance(body, Server) or body.auth != "oauth":
        raise ControlError(INVALID_REQUEST, f"server {server} is not an oauth server")
    if not active:
        return body
    if record.status != "active":
        raise ControlError(CONFLICT, f"server {server} is disabled: restore it first")
    if body.url is None or not body.url.startswith("https://"):
        raise ControlError(
            INVALID_REQUEST, f"server {server} names no https URL: its record needs one to "
            "be connected",
        )  # fmt: skip
    if body.provider is not None:
        raise ControlError(
            INVALID_REQUEST, f"server {server} adopts a provider: an oauth server's is "
            "ss-mcp-<name>, the registrar's",
        )  # fmt: skip
    return body


def _asked(server: Server, body: Connection, extra: Collection[str]) -> tuple[str, ...]:
    """The scopes an attempt asks: the record's own, or else the server's (MC-54); while
    live, with those granted and those a call was refused for (MC-58). Each must be an
    OAuth scope token."""
    base = server.scopes or (body.registration.scopes if body.registration else ())
    held = (*body.scopes, *body.wanted) if body.live else ()
    asked = tuple(dict.fromkeys((*base, *held, *extra)))
    if bad := [scope for scope in asked if _SCOPE.fullmatch(scope) is None]:
        raise ControlError(INVALID_REQUEST, f"{len(bad)} scope(s) are not OAuth scope tokens")
    if len(asked) > 32:
        raise ControlError(INVALID_REQUEST, "an attempt asks at most 32 scopes")
    return asked


def _authorization_url(
    registration: Registration, uri: str, scopes: tuple[str, ...], state: str, challenge: str
) -> str:
    """The authorization request (RFC 6749 4.1.1, RFC 7636, RFC 8707), its parameters after
    any the endpoint has, none of which may be one of these."""
    parts = urlsplit(registration.authorization_endpoint)
    given = parse_qsl(parts.query, keep_blank_values=True)
    asked = {
        "response_type": "code",
        "client_id": registration.client_id,
        "redirect_uri": uri,
        **({"scope": " ".join(scopes)} if scopes else {}),
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": registration.resource,
    }
    if any(name in asked for name, _ in given):
        raise ControlError(
            INVALID_REQUEST, "the authorization endpoint's own query names a request parameter"
        )
    return urlunsplit(parts._replace(query=urlencode([*given, *asked.items()])))


def _uri(callback: str) -> str:
    try:
        return redirect_uri(callback)
    except ValueError as exc:
        raise ControlError(INVALID_REQUEST, f"not the workspace's callback: {exc}") from None


def _random(size: int) -> str:
    """``size`` random bytes as base64url without padding: the state and the verifier
    (RFC 7636: 43 to 128 characters of its unreserved set)."""
    return base64.urlsafe_b64encode(secrets.token_bytes(size)).rstrip(b"=").decode("ascii")


def _challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _digest(state: str) -> str:
    return hashlib.sha256(state.encode("utf-8")).hexdigest()


def _at(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")
