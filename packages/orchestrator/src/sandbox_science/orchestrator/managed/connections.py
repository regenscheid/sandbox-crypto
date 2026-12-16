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
  ``insufficient_scope`` (``trouble``), with the scopes asked; ``reconnect_needed`` once a
  refresh's grant or client was refused, its provider is gone, or the server refused the
  token a 401's refresh made. The grant's refresh token is kept sealed to the registrar's
  key (``refresh``, the owner's decision of 2026-12-15, MC-57's option C), with which the
  registrar refreshes the access token at quiet moments (neither a connection that needs
  reconnecting nor one whose reconnect is exchanging) and revokes the grant; a refresh
  names the token it spent, and one made with a token no longer held changes nothing.
  While live, the server is served (``managed.connectors``), and past the access token's
  expiry its calls are refused by control (``View.closed``). Nothing reconnects on its own
  (D66): Reconnect is a new attempt, and the old grant is revoked once the new one is
  installed.
- **Disconnect** (``disconnect``): the registrar revokes the grant (RFC 7009) and then the
  provider is deleted, once no connector sandbox attaches it (MC-45); what came of the
  revocation is kept and shown (``revocation``), never silent: done, refused, or not made
  since the authorization server names no revocation endpoint.

Every change is an event of the server (MC-60), never a token, code, verifier, state or
client secret: the attempt begun (who, which way), the callback (the session's user, the
outcome), the discovery and the exchange (issuer, client ID, scopes, expiry), each refresh
that failed, each revocation, each scope request, 401, reconnect and disconnect.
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
    MAX_JOBS,
    ConnectionReport,
    Discovered,
    DiscoveryJob,
    Exchanged,
    ExchangeJob,
    Host,
    ManagedConnections,
    Millis,
    Reason,
    Refreshed,
    Registration,
    Revoke,
    Revoked,
    Scopes,
    Watched,
    callback_of,
    callback_parts,
    https_url,
    origin_of,
    seal_value,
    server_of,
)
from sandbox_science.contracts.sealing import Envelope, SealingError, WriteId, new_write, sealed_now
from sandbox_science.orchestrator.control import ControlError, ControlStore
from sandbox_science.orchestrator.control.errors import (
    CONFLICT,
    INVALID_REQUEST,
    NOT_FOUND,
    POLICY_DENIED,
    UNAVAILABLE,
)
from sandbox_science.orchestrator.documents import DocumentStore

from .approvals import OBSERVER
from .credentials import sealing_key, state_dir
from .records import Actor, Record, Server
from .store import LIVE, UNREADABLE, ManagedRecords, event, now, row, securely, tolerant

_log = logging.getLogger(__name__)

CALLBACK_FILE: Final = "oauth-callback.json"
"""The workspace's origin, which it records in control's state directory at its start, for
the CLI's attempts: the origin its sessions are on, each server's redirect URI on it."""
EXCHANGE_SECONDS: Final = 1800
"""How long after its callback's deadline an attempt waits for the registrar's exchange:
past the auth job's longest run (``oauth_registrar.TIMEOUT``, 900 s), which the job checks
is left before it spends the code (``ExchangeJob.until``), so that no attempt expires while
its code is being spent."""
UNAUTHORIZED_SECONDS: Final = 600
"""After a refresh a 401 asked, a 401 within this long makes the connection
``reconnect_needed`` rather than asking another refresh (MC-58)."""
ROTATE_GAP_SECONDS: Final = 300
"""A 401 asks a refresh no more often than this, whichever project's connector met it."""
_REFUSED: Final = frozenset({"invalid_grant", "invalid_client", "provider_missing"})
"""Refresh failures only a reconnect mends."""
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
    """The access token's expiry, as its token response gave it (MC-57)."""
    connected_by: Actor | None = None
    connected_at: Annotated[str, StringConstraints(max_length=64)] | None = None
    refreshed_at: Annotated[str, StringConstraints(max_length=64)] | None = None
    """When the registrar last refreshed the access token."""
    refresh_failure: Reason | None = None
    """Why the last refresh failed, while the next is tried (a failure that passes); one
    only a reconnect mends makes the connection ``reconnect_needed``."""
    revocation: Reason | None = None
    """What came of the last revocation of a grant (a disconnect's, a reconnect's of the old
    grant, a removed server's), said; never silent (MC-59)."""
    rotate: bool = False
    """A call was answered 401 since the last refresh: the registrar refreshes once."""
    rotate_asked: Annotated[str, StringConstraints(max_length=64)] | None = None
    """When a 401 last asked a refresh."""
    rotated_for_401: Annotated[str, StringConstraints(max_length=64)] | None = None
    """When a refresh a 401 asked was last made."""
    made_for: Annotated[str, StringConstraints(max_length=2048)] | None = None
    """The server URL its discovery, registration and connection are for: a record whose
    URL is another is no longer this connection's server (``retired``)."""

    @property
    def live(self) -> bool:
        return self.state in LIVE


class ConnectionShown(Contract):
    """A connection as an answer shows it: who began what, and who connected it, by name
    alone (``Actor.shown``)."""

    state: State
    step: Step | None = None
    reason: Reason | None = None
    host: Host | None = None
    discovery: WriteId | None = None
    redirect_uri: str | None = None
    by: str | None = None
    registration: Registration | None = None
    attempt: WriteId | None = None
    """The open attempt's ID; never its state, which completes it."""
    refused_client: bool = False
    scopes: Scopes = ()
    wanted: Scopes = ()
    """Scopes a call was refused for, not granted: Reconnect asks them only when an admin
    ticks them (MC-58)."""
    expires_at: Millis | None = None
    connected_by: str | None = None
    connected_at: str | None = None
    refreshed_at: str | None = None
    refresh_failure: str | None = None
    revocation: str | None = None
    revoking: int = 0
    """Grants the connection no longer holds that are still being revoked (a reconnect's
    old one, or one an exchange got that it could not take), each until it is revoked or
    its revocation is said to have failed."""
    made_for: str | None = None


def _public(body: Connection, revoking: int = 0) -> ConnectionShown:
    return ConnectionShown(
        state=body.state, step=body.step, reason=body.reason, host=body.host,
        discovery=body.discovery, redirect_uri=body.redirect_uri,
        by=body.by.shown if body.by else None, registration=body.registration,
        attempt=body.attempt, refused_client=body.refused_client,
        scopes=body.scopes, wanted=body.wanted, expires_at=body.expires_at,
        connected_by=body.connected_by.shown if body.connected_by else None,
        connected_at=body.connected_at, refreshed_at=body.refreshed_at,
        refresh_failure=body.refresh_failure, revocation=body.revocation, revoking=revoking,
        made_for=body.made_for,
    )  # fmt: skip


class Shown(Contract):
    """A connection as the routes and the CLI answer it: never a secret or a URL with a
    state in it."""

    server: str
    revision: int
    changed: str
    connection: ConnectionShown
    attempt: Mapping[str, object] | None = None
    """The open attempt: who began it, which way, and until when its callback is taken."""
    revocation_endpoint: str | None = None
    """The authorization server's RFC 7009 endpoint as its metadata states it, at which the
    registrar revokes the grant at a disconnect (MC-59); none, and a disconnect cannot."""


@dataclass(frozen=True)
class Started:
    """What a connect made: the connection, and for an attempt its authorization URL, which
    holds the state and is answered to its initiator alone."""

    shown: Shown
    url: str | None = None
    expires: str | None = None


def record_callback(state: Path, origin: str) -> None:
    """The workspace's origin, recorded in control's state directory at the workspace's
    start for the CLI's attempts, each server's redirect URI ``<origin>/oauth/callback/
    <server>/<segment>``; an origin that is not one a redirect URI may be on (an http://
    one off loopback) removes it."""
    path = state / CALLBACK_FILE
    origin = origin.rstrip("/")
    try:
        callback_of(origin, "server", _ANY_SEGMENT)
    except ValueError:
        path.unlink(missing_ok=True)
        return
    temporary = path.with_name(f".{CALLBACK_FILE}.{secrets.token_hex(4)}")
    temporary.write_text(json.dumps({"origin": origin}) + "\n", encoding="utf-8")
    temporary.replace(path)


def recorded_callback(state: Path) -> str:
    """The origin the workspace recorded; refused when it recorded none."""
    try:
        found = json.loads((state / CALLBACK_FILE).read_bytes()[:4096])
        origin = str(found["origin"])
        callback_of(origin, "server", _ANY_SEGMENT)
    except (OSError, ValueError, KeyError, TypeError):
        raise ControlError(
            UNAVAILABLE,
            "the workspace has recorded no callback: it records its origin at its start, "
            "over https, or plain http on loopback only",
        ) from None
    return origin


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
    (revoking,) = db.execute(
        "SELECT count(*) FROM managed_revocations WHERE server=?", (server,)
    ).fetchone()
    return Shown(
        server=server, revision=revision, changed=changed,
        connection=_public(body, int(revoking)), attempt=attempt,
        revocation_endpoint=revocation,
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
    live, or an exchange under way, or a disconnect whose grant the registrar has not
    revoked yet (MC-59: the grant first, then the provider). A connection that does not read
    is taken to hold it: nothing is deleted on a doubt."""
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
    origin: str,
    scopes: Collection[str] = (),
    binding: str | None = None,
) -> Started:
    """Connect ``server``, or reconnect it while it is live (MC-54, MC-58): a discovery when
    its registration is not for its redirect URI on the workspace at ``origin``, or for its
    record's URL, or was refused; else an attempt, asking the scopes ``_asked`` gives with
    those an admin ticks (``scopes``). An attempt begun in the app is bound to the browser
    session that began it (``binding``, kept as its SHA-256): only that session completes it.
    One the CLI begins is completed by an admin's explicit claim, or by the CLI itself."""
    _uri(origin, server)  # an origin no redirect URI may be on is refused at once
    folder = state_dir(records)
    made: list[Started] = []

    def connecting(db: sqlite3.Connection) -> Shown:
        record = _oauth(row(db, "server", server), server, active=True)
        revision, body, _ = stored(db, server)
        if revision != expected:
            raise _moved(server, revision, expected)
        if body.step in ("exchanging", "disconnecting"):
            raise ControlError(CONFLICT, f"server {server}'s {body.step} is under way: wait for it")
        assert record.url is not None  # noqa: S101 - _oauth refuses a record with none
        asked = _asked(record, body, scopes)
        operation = "reconnect" if body.live else "connect"
        registration = body.registration
        if (
            registration is None
            or not _fits(registration.redirect_uri, origin, server)
            or body.refused_client
            or body.made_for != record.url
        ):
            if body.live:
                # Its grant is revoked with the client it was issued to, and so only while
                # that registration stands: a disconnect first, then a connect.
                raise ControlError(
                    CONFLICT, f"server {server}'s registration no longer fits its callback, or "
                    "its client was refused: disconnect it first, which revokes its grant, "
                    "then connect it again",
                )  # fmt: skip
            _ended(db, body, "a new discovery began")
            if (
                body.step not in ("discovering", "awaiting_auth_hosts")
                or not _fits(body.redirect_uri, origin, server)
                or body.made_for != record.url
            ):
                # A registration's own redirect URI, its random segment new.
                body = body.model_copy(
                    update={"discovery": new_write(), "redirect_uri": _uri(origin, server),
                            "host": None, "step": "discovering", "made_for": record.url},
                )  # fmt: skip
            body = body.model_copy(update={"by": actor, "reason": None, "attempt": None})
            body = _flowing(body)
            note = {"step": "discovering", "redirect_uri": body.redirect_uri,
                    "scopes": list(asked)}  # fmt: skip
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
        uri = registration.redirect_uri
        detail = {
            "scopes": list(asked),
            "issuer": registration.issuer,
            "client_id": registration.client_id,
            "redirect_uri": uri,
        }
        kept = {
            **detail, "binding": _digest(binding) if binding is not None else None,
            "registration": registration.model_dump(mode="json"),
        }  # fmt: skip
        db.execute(
            "INSERT INTO managed_attempts(attempt, server, state_sha256, outcome, verifier, "
            "actor, created, expires, detail) VALUES(?,?,?,?,?,?,?,?,?)",
            (attempt, server, _digest(state), "open", sealed.model_dump_json(),
             actor.model_dump_json(), now(), expires, json.dumps(kept, sort_keys=True)),
        )  # fmt: skip
        body = _flowing(
            body.model_copy(
                update={"step": "signing_in", "attempt": attempt, "by": actor, "reason": None}
            )
        )
        note = {"attempt": attempt, "step": "signing_in", "bound": binding is not None, **detail}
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
    server: str,
    code: str | None = None,
    iss: str | None = None,
    error: str | None = None,
    binding: str | None = None,
    claim: bool = False,
    segment: str | None = None,
) -> Shown:
    """The authorization server's answer, as the admin's browser carried it back to
    ``server``'s redirect URI (MC-54), whose random ``segment``, when the page or the
    address pasted gives it, must be the attempt's registration's: taken only in an admin's
    session
    (``ManagedRecords.write`` refuses anyone else), once, for ``server``'s open attempt
    within its ten minutes (an answer for another server's attempt is refused: RFC 9700,
    4.4.2), whose issuer matches; one begun in the app only in the browser session that
    began it (``binding``), one the CLI began only on an admin's explicit ``claim`` or from
    the CLI itself; the code sealed at once to the registrar's key. An ``error`` ends the
    attempt."""
    if not 0 < len(state) <= _STATE_BYTES or not state.isascii() or not state.isprintable():
        raise ControlError(INVALID_REQUEST, "that is not an attempt's state")
    digest = _digest(state)
    with records.control.read() as tx:
        found = tx.sql.execute(
            "SELECT server FROM managed_attempts WHERE state_sha256=?", (digest,)
        ).fetchone()
    if found is None or str(found[0]) != server:
        why = (
            "no attempt has this state: begin the connection again"
            if found is None
            else "this answer came back to another server's callback than its attempt's: "
            "an authorization server answered for a client that is not this server's"
        )

        def unknown(_: sqlite3.Connection) -> None:
            raise ControlError(NOT_FOUND if found is None else CONFLICT, why)

        # Kept as a refusal of the server whose attempt it names, when it names one.
        named = str(found[0]) if found is not None else None
        records.write(
            actor, "callback", "server" if named else None, named or "oauth-callback", unknown,
            refusal={"answered_to": server},
        )  # fmt: skip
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
        if segment is not None and callback_parts(registration.redirect_uri) != (server, segment):
            raise ControlError(
                CONFLICT,
                "this answer came back to another callback than the attempt's registration "
                "names: an authorization server sent it elsewhere than it was asked",
            )
        bound = made.get("binding")
        if bound is not None:
            if binding is None or not secrets.compare_digest(_digest(binding), str(bound)):
                raise ControlError(
                    POLICY_DENIED,
                    "this attempt was begun in another browser session: only the session "
                    "that began it completes it",
                )
        elif not claim and actor.way != "cli":
            raise ControlError(
                CONFLICT,
                "this attempt was begun by the operator's CLI: confirm that you are completing "
                "it (claim) to take it",
            )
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
        sealed_for = registration.bound(key.deployment, server, attempt, "code", sealed_now())
        try:
            sealed = seal_value(key, sealed_for, code)
        except (SealingError, ImportError) as exc:
            raise ControlError(UNAVAILABLE, f"the code cannot be sealed: {exc}") from None
        db.execute(
            "UPDATE managed_attempts SET outcome='called_back', code=?, completed_by=? "
            "WHERE attempt=?",
            (sealed.model_dump_json(), actor.model_dump_json(), attempt),
        )
        body = body.model_copy(update={"step": "exchanging"})
        note = {"attempt": attempt, "claimed": bound is None}
        return _put(db, actor, "callback", server, revision, body, note)

    return records.write(actor, "callback", "server", server, called)


class Claimable(Contract):
    """An open attempt the CLI began, as its callback page asks an admin to confirm it:
    which server, who began it, and until when."""

    server: str
    by: str
    way: str
    expires: str


def claimable(records: ManagedRecords, state: str, server: str) -> Claimable | None:
    """``server``'s open attempt of ``state`` when the CLI began it, which an admin's
    session takes only on an explicit claim; None for any other."""
    if not 0 < len(state) <= _STATE_BYTES or not state.isascii() or not state.isprintable():
        return None
    with records.control.read() as tx:
        found = tx.sql.execute(
            "SELECT server, outcome, actor, expires, detail FROM managed_attempts "
            "WHERE state_sha256=?",
            (_digest(state),),
        ).fetchone()
    if found is None or str(found[0]) != server or found[1] != "open":
        return None
    if json.loads(found[4]).get("binding") is not None:
        return None
    by = Actor.model_validate_json(found[2])
    return Claimable(server=server, by=by.shown, way=by.way, expires=str(found[3]))


def disconnect(records: ManagedRecords, actor: Actor, server: str, *, expected: int) -> Shown:
    """Disconnect ``server`` (MC-59): its attempt ended, its connection
    ``awaiting_connection`` at once, so that no project is given it, and the registrar asked
    to revoke its grant (``disconnecting``), then the provider deleted once no connector
    sandbox attaches it."""

    def disconnecting(db: sqlite3.Connection) -> Shown:
        _oauth(row(db, "server", server), server, active=False)
        revision, body, _ = stored(db, server)
        if revision != expected:
            raise _moved(server, revision, expected)
        if not body.live and body.step in (None, "ready"):
            # A discovery that found its registration begins no sign-in: nothing to end.
            raise ControlError(CONFLICT, f"server {server} is not connected")
        if body.step == "disconnecting":
            # A second disconnect would end the pending revocation, leaving the grant live at
            # the authorization server while its provider went (MC-59).
            raise ControlError(
                CONFLICT, f"server {server} is being disconnected: its grant's revocation waits"
            )
        _ended(db, body, "disconnected")
        held = body.live or body.step == "exchanging"
        body = body.model_copy(
            update={"state": "awaiting_connection", "step": "disconnecting" if held else None,
                    "attempt": None, "by": actor, "reason": None, "rotate": False,
                    "wanted": (), "expires_at": None, "refresh_failure": None,
                    "revocation": None},
        )  # fmt: skip
        revocation = body.registration.revocation_endpoint if body.registration else None
        note = {"upstream": upstream(revocation), "revocation_endpoint": revocation}
        return _put(db, actor, "disconnect", server, revision, body, note)

    return records.write(actor, "disconnect", "server", server, disconnecting)


NOT_NAMED: Final = (
    "not revoked: the authorization server names no revocation endpoint, so the grant stays "
    "valid there until its owner revokes it, in the account's own settings for connected apps"
)
"""What a disconnect says when it cannot revoke the grant (MC-59)."""


def upstream(endpoint: str | None) -> str:
    """What a disconnect says of its grant when it is asked (MC-59)."""
    if endpoint is None:
        return NOT_NAMED
    return (
        "its grant is revoked at the authorization server (RFC 7009) once its calls drain; "
        "the connection shows what came of it"
    )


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
    binding: str,
    scopes: Collection[str] = (),
) -> Started:
    """An admin's Connect or Reconnect from the app, to the server's redirect URI on the
    origin the workspace recorded at its start, bound to the browser session ``binding``
    names."""
    records = ManagedRecords(documents.control)
    origin = recorded_callback(state_dir(records))
    return connect(
        records, actor, server, expected=expected, origin=origin, scopes=scopes, binding=binding
    )


def disconnect_by_app(
    documents: DocumentStore, actor: Actor, server: str, *, expected: int
) -> Shown:
    return disconnect(ManagedRecords(documents.control), actor, server, expected=expected)


def callback_by_app(
    documents: DocumentStore,
    actor: Actor,
    state: str,
    *,
    server: str,
    code: str | None = None,
    iss: str | None = None,
    error: str | None = None,
    binding: str | None = None,
    claim: bool = False,
    segment: str | None = None,
) -> Shown:
    records = ManagedRecords(documents.control)
    return callback(
        records, actor, state, server=server, code=code, iss=iss, error=error,
        binding=binding, claim=claim, segment=segment,
    )  # fmt: skip


def claimable_by_app(documents: DocumentStore, state: str, server: str) -> Claimable | None:
    return claimable(ManagedRecords(documents.control), state, server)


# The registrar's side.


def jobs(records: ManagedRecords) -> ManagedConnections:
    """What the registrar has to do (``GET /managed/connections``), once what has expired
    or gone stale is ended: never a value but sealed. Each server's job is made apart: one
    that cannot be made (a record whose URL no job takes) ends its discovery with why, and
    the others are made all the same. An exchange's provider is recorded as one of the
    registrar's that may hold a value (``managed_providers``) before it is handed out, as an
    envelope's is (``credentials.pending``)."""
    if records.control.missing:
        return ManagedConnections()
    _sweep(records)
    discover: list[DiscoveryJob] = []
    exchange: list[ExchangeJob] = []
    revoke: list[Revoke] = []
    watch: list[Watched] = []
    broken: dict[str, str] = {}
    with records.control.read() as tx, tolerant():
        for server, body, secret, refresh in tx.sql.execute(
            "SELECT server, body, secret, refresh FROM managed_connections ORDER BY server"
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
            made_for = found.made_for
            current = made_for is not None and record is not None and record.url == made_for
            sealed = _envelope(secret)
            grant = _envelope(refresh)
            if found.step == "disconnecting":
                revoke.append(
                    Revoke(
                        server=server, provider=provider, registration=found.registration,
                        refresh=grant if found.registration is not None else None,
                        secret=sealed if found.registration is not None else None,
                    )
                )  # fmt: skip
            elif found.step in ("discovering", "awaiting_auth_hosts") and record is not None:
                if current and made_for and found.discovery and found.redirect_uri:
                    try:
                        discover.append(
                            DiscoveryJob(
                                server=server, write=found.discovery, url=made_for,
                                redirect_uri=found.redirect_uri, scopes=record.scopes,
                            )
                        )  # fmt: skip
                    except ValidationError:
                        broken[server] = (
                            "its record's URL or scopes are not ones a discovery takes: an "
                            "https URL on a host name, and OAuth scope tokens"
                        )
            elif found.step == "exchanging" and current and found.registration is not None:
                job = _exchange(tx.sql, server, provider, found, sealed, grant)
                if job is not None:
                    exchange.append(job)
            if (
                # Not one that needs reconnecting, which no refresh mends, nor one whose
                # reconnect is exchanging, which installs a new grant and revokes this one.
                found.state in ("connected", "scope_needed")
                and current
                and found.step not in ("disconnecting", "exchanging")
                and found.registration is not None
                and grant is not None
            ):
                watch.append(
                    Watched(
                        server=server, provider=provider, rotate=found.rotate,
                        registration=found.registration, refresh=grant, secret=sealed,
                        expires_at=found.expires_at,
                        obtained_at=_millis(found.refreshed_at or found.connected_at),
                    )
                )  # fmt: skip
        for server, registration, refresh, secret in tx.sql.execute(
            "SELECT server, registration, refresh, secret FROM managed_revocations "
            "ORDER BY since, grant_id"
        ).fetchall():
            queued = _envelope(refresh)
            try:
                issued = Registration.model_validate_json(registration)
            except ValidationError:
                continue  # one that does not read revokes nothing
            if queued is not None:
                revoke.append(
                    Revoke(
                        server=server, provider=f"ss-mcp-{server}", registration=issued,
                        refresh=queued, secret=_envelope(secret), retired=True,
                    )
                )  # fmt: skip
    if exchange:
        with records.control.write() as tx:
            tx.sql.executemany(
                "INSERT OR IGNORE INTO managed_providers VALUES(?,?,?)",
                [(job.server, job.provider, now()) for job in exchange],
            )
    for server, why in broken.items():
        _stopped(records, server, why)
    return ManagedConnections(
        discover=tuple(discover[:MAX_JOBS]), exchange=tuple(exchange[:MAX_JOBS]),
        revoke=tuple(revoke[:MAX_JOBS]), watch=tuple(watch[:MAX_JOBS]),
    )  # fmt: skip


def _millis(at: str | None) -> int | None:
    """A stored time in milliseconds, or None."""
    if at is None:
        return None
    try:
        return int(datetime.fromisoformat(at).timestamp() * 1000)
    except ValueError:
        return None


def _envelope(stored: str | None) -> Envelope | None:
    """A sealed value as the store keeps it, or None: one that does not read opens nothing."""
    if stored is None:
        return None
    try:
        return Envelope.model_validate_json(stored)
    except ValidationError:
        return None


def _stopped(records: ManagedRecords, server: str, why: str) -> None:
    """End ``server``'s discovery, which no job can be made for, with why: said once."""
    with records.control.write() as tx:
        revision, body, _ = stored(tx.sql, server)
        if body.step not in ("discovering", "awaiting_auth_hosts"):
            return
        body = _flowing(body.model_copy(update={"step": None, "host": None, "reason": why}))
        actor = body.by or OBSERVER
        _put(tx.sql, actor, "discovered", server, revision, body, {"by": "control", "reason": why})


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
                 "revoked": "disconnected"}[said.kind]  # fmt: skip
    if isinstance(said, Revoked) and said.retired is not None:
        operation = "revoked"

    def reported(db: sqlite3.Connection) -> Shown:
        revision, body, _ = stored(db, server)
        if isinstance(said, Discovered):
            return _discovered(db, actor, server, revision, body, said)
        if isinstance(said, Exchanged):
            return _exchanged(db, actor, server, revision, body, said)
        if isinstance(said, Refreshed):
            return _refreshed(db, actor, server, revision, body, said)
        return _revoked(db, actor, server, revision, body, said)

    return records.write(actor, operation, "server", server, reported, refusal={"by": "registrar"})


def trouble(
    control: ControlStore,
    project: str,
    server: str,
    kind: Literal["insufficient_scope", "unauthorized"],
    scopes: Collection[str] = (),
) -> None:
    """What a connector's call met at a live connection's server (MC-58), as control's
    hub relays it, recorded as control's (``OBSERVER``), only when it changes the
    connection:

    - ``insufficient_scope``: ``scope_needed``, with the scopes the server asked that are not
      granted (``wanted``), which a Reconnect asks only when an admin ticks them; at most as
      many as keep a request that asks them with those granted within 32;
    - a 401: the registrar asked to rotate once, no more often than ``ROTATE_GAP_SECONDS``
      whichever project's connector met it; a 401 within ``UNAUTHORIZED_SECONDS`` after
      such a rotation was made is ``reconnect_needed``, as the server refuses the new token
      too."""
    moment = datetime.now(UTC)
    with control.write() as tx:
        db = tx.sql
        revision, body, _ = stored(db, server)
        if not body.live:
            return
        note: dict[str, object] = {"by": "connector", "project": project}
        if kind == "unauthorized":
            if body.state == "reconnect_needed":
                return
            if _within(body.rotated_for_401, moment, UNAUTHORIZED_SECONDS):
                why = (
                    "the server refused its token again after the rotation a 401 asked: an "
                    "admin connects it again (Reconnect)"
                )
                changed = body.model_copy(
                    update={"state": "reconnect_needed", "reason": why, "rotate": False}
                )
                note |= {"after_rotation": True}
            elif body.rotate or _within(body.rotate_asked, moment, ROTATE_GAP_SECONDS):
                return
            else:
                changed = body.model_copy(update={"rotate": True, "rotate_asked": _at(moment)})
        else:
            room = max(0, 32 - len(body.scopes))
            asked = tuple(s for s in scopes if s not in body.scopes and s not in body.wanted)
            wanted = tuple(dict.fromkeys((*body.wanted, *asked)))[:room]
            if not wanted:
                return
            state = "reconnect_needed" if body.state == "reconnect_needed" else "scope_needed"
            if wanted == body.wanted and state == body.state:
                return
            changed = body.model_copy(update={"wanted": wanted, "state": state})
            note |= {"scopes": [s for s in wanted if s not in body.wanted]}
        _put(db, OBSERVER, kind, server, revision, changed, note)


def _within(moment: str | None, now: datetime, seconds: float) -> bool:
    """Whether ``moment``, an ISO time, is less than ``seconds`` before ``now``."""
    if moment is None:
        return False
    try:
        return now - datetime.fromisoformat(moment) < timedelta(seconds=seconds)
    except ValueError:
        return False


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
    if (why := registration.pinned()) is not None or (why := _taken(db, server, registration)):
        # Never one server's client or endpoints under another's issuer (RFC 9700, 4.4).
        body = _flowing(body.model_copy(update={"step": None, "reason": why}))
        return _put(db, actor, "discovered", server, revision, body, {**note, "refused": why})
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


def _taken(db: sqlite3.Connection, server: str, registration: Registration) -> str | None:
    """Why ``registration`` is not ``server``'s to take: another server's registration has
    its client ID, or one of its endpoints, under another issuer."""
    mine = {
        registration.authorization_endpoint,
        registration.token_endpoint,
        *([registration.revocation_endpoint] if registration.revocation_endpoint else ()),
    }
    for other, body in db.execute(
        "SELECT server, body FROM managed_connections WHERE server!=?", (server,)
    ).fetchall():
        try:
            theirs = Connection.model_validate_json(body).registration
        except ValidationError:
            continue
        if theirs is None or theirs.issuer == registration.issuer:
            continue
        if theirs.client_id == registration.client_id:
            return f"its client ID is server {other}'s, under another issuer"
        named = {theirs.authorization_endpoint, theirs.token_endpoint, theirs.revocation_endpoint}
        if mine & named:
            return f"its endpoints are server {other}'s, under another issuer"
    return None


def _exchanged(
    db: sqlite3.Connection, actor: Actor, server: str, revision: int, body: Connection,
    said: Exchanged,
) -> Shown:  # fmt: skip
    found = db.execute(
        "SELECT outcome, detail FROM managed_attempts WHERE attempt=? AND server=?",
        (said.attempt, server),
    ).fetchone()
    if found is None:
        raise ControlError(CONFLICT, f"attempt {said.attempt} is not one of server {server}'s")
    if said.refresh is not None and _known(db, server, said.refresh.write):
        return shown(db, server)  # told before: taken, or queued
    if found[0] != "called_back" or body.attempt != said.attempt:
        # Its attempt ended while the job ran (a disconnect, the server's change): a grant
        # it got is no connection's, so it is revoked, as the disconnect's own is, with the
        # registration the job had it issued under, the attempt's.
        if said.refresh is None:
            return shown(db, server)
        issued = _attempted(found[1])
        if issued is None or issued != body.registration:
            # Its registration, and the client secret that goes with it, are gone: the
            # registrar revokes it with its own (``Revoked.orphan``).
            raise ControlError(
                CONFLICT, f"attempt {said.attempt}'s registration is no longer the "
                "connection's: its grant is the registrar's to revoke",
            )  # fmt: skip
        _queue(db, server, "unclaimed", issued, said.refresh)
        note = {"by": "registrar", "attempt": said.attempt, "outcome": "unclaimed"}
        return _put(db, actor, "exchanged", server, revision, body, note)
    registration = body.registration
    note: dict[str, object] = {
        "by": "registrar",
        "attempt": said.attempt,
        "outcome": said.outcome,
        "issuer": registration.issuer if registration else None,
        "client_id": registration.client_id if registration else None,
    }
    if said.outcome == "failed":
        if said.refresh is not None and registration is not None:
            # Issued, not installed: revoked from the queue, tried again as a disconnect's.
            _queue(db, server, "unclaimed", registration, said.refresh)
        _finish(db, said.attempt, "failed", None, {"reason": said.reason})
        update: dict[str, object] = {
            "step": None,
            "attempt": None,
            "reason": said.reason or None,
            "refused_client": said.refused_client,
        }
        body = _flowing(body.model_copy(update=update))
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
                "connected_at": now(), "refreshed_at": None, "refresh_failure": None,
                "rotate": False, "rotate_asked": None, "rotated_for_401": None},
    )  # fmt: skip
    (held,) = db.execute(
        "SELECT refresh FROM managed_connections WHERE server=?", (server,)
    ).fetchone()
    old = _envelope(held)
    if old is not None and registration is not None:
        # A reconnect's old grant, revoked from the queue once the new one is in, and tried
        # again as a disconnect's is until it is revoked or said to have failed.
        _queue(db, server, "replaced", registration, old)
    note |= {
        "scopes": list(said.scopes), "expires_at": said.expires_at,
        "old_grant": "queued" if old is not None else None,
    }  # fmt: skip
    assert said.refresh is not None  # noqa: S101 - a connected exchange holds it
    sealed = (said.refresh.model_dump_json(),)
    return _put(db, actor, "exchanged", server, revision, body, note, refresh=sealed)


def _attempted(detail: str) -> Registration | None:
    """The registration an attempt was begun under, as its detail keeps it."""
    try:
        found = json.loads(detail).get("registration")
        return Registration.model_validate(found) if found is not None else None
    except (ValueError, AttributeError):
        return None


def _known(db: sqlite3.Connection, server: str, write: str) -> bool:
    """Whether the grant whose sealed refresh token is ``write`` is the connection's, or
    queued for revocation: a report that names it was taken before."""
    (held,) = db.execute(
        "SELECT refresh FROM managed_connections WHERE server=?", (server,)
    ).fetchone() or (None,)
    current = _envelope(held)
    if current is not None and current.write == write:
        return True
    queued = db.execute(
        "SELECT 1 FROM managed_revocations WHERE grant_id=? AND server=?", (write, server)
    ).fetchone()
    return queued is not None


def _queue(
    db: sqlite3.Connection,
    server: str,
    why: Literal["replaced", "unclaimed"],
    registration: Registration,
    grant: Envelope,
) -> None:
    """Queue a grant the connection does not hold for revocation, with the registration it
    was issued under and the client secret that goes with it (``jobs``, ``_revoked``)."""
    (secret,) = db.execute(
        "SELECT secret FROM managed_connections WHERE server=?", (server,)
    ).fetchone() or (None,)
    db.execute(
        "INSERT INTO managed_revocations(grant_id, server, why, registration, refresh, "
        "secret, since) VALUES(?,?,?,?,?,?,?) ON CONFLICT(grant_id) DO NOTHING",
        (grant.write, server, why, registration.model_dump_json(), grant.model_dump_json(),
         secret, now()),
    )  # fmt: skip


def _said_retired(why: str, said: Revoked) -> str:
    """What came of revoking a grant the connection no longer held, said."""
    grant = {
        "replaced": "the old grant",
        "unclaimed": "the grant an exchange got that the connection did not take",
        "orphan": "a grant whose report control could not take",
    }[why]
    why_not = said.reason or "the authorization server refused it"
    return {
        "revoked": f"{grant} was revoked at the authorization server (RFC 7009)",
        "not_named": f"{grant} was not revoked: the authorization server names no revocation "
        "endpoint, so it stays valid there until its owner revokes it",
        "failed": f"{grant} was not revoked ({why_not}), so it stays valid there until its "
        "owner revokes it",
        "none": f"{grant} held nothing to revoke",
    }[said.outcome]


def _revoked(
    db: sqlite3.Connection, actor: Actor, server: str, revision: int, body: Connection,
    said: Revoked,
) -> Shown:  # fmt: skip
    """A revocation done, or not (MC-59): what came of it kept and shown. A queued grant's
    (``retired``) is said beside the connection's last, its row overwritten and deleted. A
    disconnect's overwrites the sealed refresh token either way, and drops a retired
    connection's registration with its client secret, as nothing revokes with it any more.
    One told twice changes nothing."""
    if said.retired is not None:
        found = (
            ("orphan",) if said.orphan
            else db.execute(
                "SELECT why FROM managed_revocations WHERE grant_id=? AND server=?",
                (said.retired, server),
            ).fetchone()
        )  # fmt: skip
        if found is None:
            return shown(db, server)  # settled before
        if not said.orphan:
            securely(
                db, server, "DELETE FROM managed_revocations WHERE grant_id=?", (said.retired,)
            )
        said_now = _said_retired(found[0], said)
        kept = body.revocation if not body.live and body.revocation else None
        changed = body.model_copy(
            update={"revocation": f"{kept}; {said_now}" if kept else said_now}
        )
        note = {"by": "registrar", "grant": found[0], "revocation": said.outcome,
                "reason": said.reason}  # fmt: skip
        return _put(db, actor, "revoked", server, revision, changed, note)
    if body.step != "disconnecting":
        raise ControlError(CONFLICT, f"server {server} is not being disconnected")
    text = {
        "revoked": "revoked at the authorization server (RFC 7009)",
        "not_named": NOT_NAMED,
        "failed": f"not revoked: {said.reason or 'the authorization server refused it'}; the "
        "grant stays valid there until its owner revokes it, in the account's own settings",
        "none": "no grant was held, so none was revoked",
    }[said.outcome]
    # A queued grant's revocation settled since the disconnect began is said after it.
    told = f"{text}; {body.revocation}" if body.revocation else text
    update: dict[str, object] = {"step": None, "revocation": told}
    retired = body.made_for is None or _stale(db, server, body) is not None
    if retired:
        update |= _UNREGISTERED
    changed = body.model_copy(update=update)
    note = {"by": "registrar", "revocation": said.outcome, "reason": said.reason}
    return _put(
        db, actor, "disconnected", server, revision, changed, note,
        secret=(None,) if retired else None, refresh=(None,),
    )  # fmt: skip


def _refreshed(
    db: sqlite3.Connection, actor: Actor, server: str, revision: int, body: Connection,
    said: Refreshed,
) -> Shown:  # fmt: skip
    """The registrar's refresh (MC-57): the new expiry, and the refresh token it was issued
    in place of the old, sealed, overwriting the old; a failure that passes kept and shown
    while the next is tried; one only a reconnect mends (the grant or the client refused, the
    provider gone) makes it ``reconnect_needed``. One made with a refresh token the
    connection no longer holds changes nothing; one made as a disconnect came keeps the
    token issued in place of the one it spent, which the revocation is then given."""
    (holding,) = db.execute(
        "SELECT refresh FROM managed_connections WHERE server=?", (server,)
    ).fetchone()
    held = _envelope(holding)
    if said.refresh is not None and _known(db, server, said.refresh.write):
        return shown(db, server)  # told before: the token it issued is held already
    if held is None or held.write != said.spent:
        raise ControlError(
            CONFLICT, f"server {server}'s refresh was made with a token it no longer holds"
        )
    grant = (said.refresh.model_dump_json(),) if said.refresh is not None else None
    if not body.live:
        if body.step == "disconnecting" and grant is not None:
            # The server may have spent the token the revocation was to be given.
            securely(
                db, server,
                "UPDATE managed_connections SET revision=revision+1, refresh=?, changed=? "
                "WHERE server=?",
                (grant[0], now(), server),
            )  # fmt: skip
            return shown(db, server)
        raise ControlError(CONFLICT, f"server {server} is not connected")
    if said.outcome == "refreshed":
        update: dict[str, object] = {
            "expires_at": said.expires_at, "refreshed_at": now(), "refresh_failure": None,
            "rotate": False,
        }  # fmt: skip
        if said.scopes is not None:
            update["scopes"] = said.scopes
        if body.rotate:
            update["rotated_for_401"] = _at(datetime.now(UTC))
        changed = body.model_copy(update=update)
        if body.state == changed.state and body.refresh_failure is None:
            # Every refresh moves the expiry: no event, as no state changes.
            if grant is not None:
                securely(
                    db, server,
                    "UPDATE managed_connections SET revision=revision+1, body=?, refresh=?, "
                    "changed=? WHERE server=?",
                    (changed.model_dump_json(), grant[0], now(), server),
                )  # fmt: skip
            else:
                db.execute(
                    "UPDATE managed_connections SET revision=revision+1, body=?, changed=? "
                    "WHERE server=?",
                    (changed.model_dump_json(), now(), server),
                )
            return shown(db, server)
        note = {"by": "registrar", "outcome": "refreshed", "expires_at": said.expires_at}
        return _put(db, actor, "refresh", server, revision, changed, note, refresh=grant)
    why = said.reason or f"the refresh failed ({said.failure})"
    if said.failure in _REFUSED:
        changed = body.model_copy(
            update={"state": "reconnect_needed", "reason": f"{why}: connect it again",
                    "refresh_failure": why, "rotate": False,
                    "refused_client": said.failure == "invalid_client"},
        )  # fmt: skip
    else:
        changed = body.model_copy(update={"refresh_failure": why})
    if changed == body and grant is None:
        return shown(db, server)  # said already
    note = {"by": "registrar", "outcome": "failed", "failure": said.failure, "reason": why}
    return _put(db, actor, "refresh_failed", server, revision, changed, note, refresh=grant)


# Helpers.


def _exchange(
    db: sqlite3.Connection,
    server: str,
    provider: str,
    found: Connection,
    secret: Envelope | None,
    grant: Envelope | None,
) -> ExchangeJob | None:
    registration = found.registration
    attempt = db.execute(
        "SELECT attempt, verifier, code, detail, expires FROM managed_attempts WHERE server=? "
        "AND outcome='called_back'",
        (server,),
    ).fetchone()
    if attempt is None or registration is None or attempt[0] != found.attempt:
        return None
    try:
        until = datetime.fromisoformat(attempt[4]) + timedelta(seconds=EXCHANGE_SECONDS)
        return ExchangeJob(
            server=server,
            provider=provider,
            attempt=attempt[0],
            registration=registration,
            scopes=tuple(json.loads(attempt[3]).get("scopes", ())),
            verifier=Envelope.model_validate_json(attempt[1]),
            code=Envelope.model_validate_json(attempt[2]),
            secret=secret,
            until=int(until.timestamp() * 1000),
            refresh=grant if found.live else None,
        )
    except (ValidationError, TypeError, ValueError):
        return None  # nothing opens it: it expires


def _sweep(records: ManagedRecords) -> None:
    """End what expired: an attempt whose callback did not come within ten minutes, or
    whose exchange did not come within ``EXCHANGE_SECONDS`` more; and retire the
    connection of a server that was removed, is no ``oauth`` server now, or whose URL is not
    the one it was made for (``retired`` does at the record's change; this catches one
    made otherwise)."""
    moment = datetime.now(UTC)
    with records.control.read() as tx, tolerant():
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
        stale: list[str] = []
        for server, body in tx.sql.execute(
            "SELECT server, body FROM managed_connections"
        ).fetchall():
            try:
                found = Connection.model_validate_json(body)
            except ValidationError:
                continue
            if _retirable(found) and _stale(tx.sql, server, found) is not None:
                stale.append(str(server))
    if not due and not stale:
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
        for server in stale:
            retired(tx.sql, OBSERVER, server)


def retired(db: sqlite3.Connection, actor: Actor, server: str) -> None:
    """Retire ``server``'s connection, in the open change ``db``, when its server was
    removed, is no ``oauth`` server now, or names another URL than the one its registration
    and grant were made for (MC-45, MC-53): its attempt ended, ``awaiting_connection`` at
    once, so that no project is given it; a grant revoked first, as a disconnect's
    (``disconnecting``, MC-59), with the registration it was issued under, which nothing
    else takes; and its registration then dropped, its sealed client secret and refresh
    token overwritten (``securely``), so that a server changed, or removed and added again,
    discovers anew; its provider goes after. The store's change of a server record calls it
    (``store.put``, ``store.remove``)."""
    try:
        revision, body, _ = stored(db, server)
    except ControlError:
        return  # one that does not read: nothing is changed on a doubt
    if not revision or not _retirable(body):
        return
    why = _stale(db, server, body)
    if why is None:
        return
    _ended(db, body, why)
    held = body.live or body.step in ("exchanging", "disconnecting")
    update: dict[str, object] = {
        "state": "awaiting_connection", "attempt": None, "reason": why, "rotate": False,
        "wanted": (), "expires_at": None, "refresh_failure": None, "revocation": None,
        "step": "disconnecting" if held else None,
    }  # fmt: skip
    # A grant the gateway may hold is revoked first, with the client it was issued to: its
    # registration is kept for that alone, made for no URL now, so that nothing else takes
    # it (``connect``), and dropped once the revocation is reported (``_revoked``).
    update |= {"made_for": None} if held else _UNREGISTERED
    changed = body.model_copy(update=update)
    note = {"by": "control", "reason": why}
    _put(db, actor, "disconnect", server, revision, changed, note,
         secret=None if held else (None,), refresh=None if held else (None,))  # fmt: skip


_UNREGISTERED: Final[dict[str, object]] = {
    "registration": None, "made_for": None, "discovery": None, "redirect_uri": None,
    "host": None, "refused_client": False,
}  # fmt: skip
"""A connection's fields that name its registration, dropped with it."""


def _retirable(body: Connection) -> bool:
    """Whether a connection holds anything a stale server must not keep: a grant, a flow
    under way but a disconnect, which goes on, or a registration taken for its URL (one
    kept for a revocation under way is made for none)."""
    return (
        body.live
        or body.step not in (None, "disconnecting")
        or (body.registration is not None and body.made_for is not None)
    )


def _stale(db: sqlite3.Connection, server: str, body: Connection) -> str | None:
    """Why ``body`` is no longer ``server``'s connection, or None."""
    with tolerant():
        target = row(db, "server", server)
    if target is None or target.status == "removed":
        return "its server was removed"
    if target.state == UNREADABLE:
        return None
    if not isinstance(target.body, Server) or target.body.auth != "oauth":
        return "its server is no oauth server now"
    if body.made_for is not None and target.body.url != body.made_for:
        return "its server's URL changed since it was registered: connect it again"
    return None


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
    refresh: tuple[str | None] | None = None,
) -> Shown:
    """Write the connection at its next revision, with the server's event (MC-60); with
    ``secret``, its registration's sealed client secret replaced, and with ``refresh``, its
    grant's sealed refresh token, what either held overwritten in the file
    (``securely``)."""
    if revision and (secret is not None or refresh is not None):
        columns = [("secret", secret), ("refresh", refresh)]
        changed = [(name, value[0]) for name, value in columns if value is not None]
        assigned = ", ".join(f"{name}=?" for name, _ in changed)
        securely(
            db,
            server,
            # The columns are this function's own names, never a value.
            f"UPDATE managed_connections SET revision=?, body=?, {assigned}, changed=? "  # noqa: S608
            "WHERE server=?",
            (revision + 1, body.model_dump_json(), *(v for _, v in changed), now(), server),
        )
    elif revision:
        db.execute(
            "UPDATE managed_connections SET revision=?, body=?, changed=? WHERE server=?",
            (revision + 1, body.model_dump_json(), now(), server),
        )
    else:
        db.execute(
            "INSERT INTO managed_connections(server, revision, body, secret, refresh, changed) "
            "VALUES(?,1,?,?,?,?)",
            (server, body.model_dump_json(), secret[0] if secret else None,
             refresh[0] if refresh else None, now()),
        )  # fmt: skip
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


def _moved(server: str, revision: int, expected: int) -> ControlError:
    """The refusal of a change that names a revision of the connection it is no longer at
    (MC-3): its ``details`` name the revision it is at, as a record's conflict does, so that
    a page tells a connection changed since it read it from any other conflict, such as
    one whose registration no longer fits (lane M6's ``stale``)."""
    return ControlError(
        CONFLICT,
        f"server {server}'s connection is at revision {revision}, not {expected}: read it again",
        {"revision": revision},
    )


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
    if (why := oauth_record(body)) is not None:
        raise ControlError(INVALID_REQUEST, f"server {server} cannot be connected: {why}")
    if body.provider is not None:
        raise ControlError(
            INVALID_REQUEST, f"server {server} adopts a provider: an oauth server's is "
            "ss-mcp-<name>, the registrar's",
        )  # fmt: skip
    return body


def oauth_record(server: Server) -> str | None:
    """Why an ``oauth`` server's record is not one a connection may be made for, or None:
    its URL an https URL on a host name, with no user or fragment (``https_url``), and its
    scopes OAuth scope tokens (MC-53, MC-54)."""
    if server.url is None:
        return "its record names no URL"
    try:
        https_url(server.url)
    except ValueError as exc:
        return f"its URL is not one a connection takes ({exc})"
    if any(_SCOPE.fullmatch(scope) is None for scope in server.scopes):
        return "its scopes are not all OAuth scope tokens (RFC 6749, 3.3)"
    return None


def _asked(server: Server, body: Connection, ticked: Collection[str]) -> tuple[str, ...]:
    """The scopes an attempt asks (MC-54, MC-58): those an admin ticks (``ticked``) and the
    record's own, first; then, while live, those granted; and, when the record lists none,
    those the server asks. A scope a call was refused for is asked only when an admin ticks
    it, never of itself; and when the server's metadata lists its ``scopes_supported``, a
    scope ticked, or one the server asks, is one of them. At most 32: ticked and listed ones
    past 32 are refused, and the others are left out past it. Each project's policy that
    names its scopes bounds what it is given of the connection (``direct_mcp``)."""
    if bad := [scope for scope in ticked if _SCOPE.fullmatch(scope) is None]:
        raise ControlError(INVALID_REQUEST, f"{len(bad)} scope(s) are not OAuth scope tokens")
    registration = body.registration
    supported = registration.supported if registration is not None else None
    if supported is not None and (outside := [s for s in ticked if s not in supported]):
        raise ControlError(
            INVALID_REQUEST,
            f"{', '.join(outside[:4])}{' …' if len(outside) > 4 else ''}: not among the scopes "
            "the server's metadata supports (scopes_supported)",
        )
    chosen = tuple(dict.fromkeys((*ticked, *server.scopes)))
    if len(chosen) > 32:
        raise ControlError(INVALID_REQUEST, "an attempt asks at most 32 scopes")
    granted = body.scopes if body.live else ()
    offered = () if server.scopes else (registration.scopes if registration else ())
    offered = tuple(s for s in offered if supported is None or s in supported)
    return tuple(dict.fromkeys((*chosen, *granted, *offered)))[:32]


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


def _uri(origin: str, server: str) -> str:
    """A new redirect URI of ``server`` on the workspace at ``origin``: its own random
    segment, made for one registration."""
    try:
        return callback_of(origin, server, _segment())
    except ValueError as exc:
        raise ControlError(INVALID_REQUEST, f"not the workspace's callback: {exc}") from None


def _segment() -> str:
    """A redirect URI's random segment: 16 random bytes, 22 characters."""
    return _random(16)


def _fits(uri: str | None, origin: str, server: str) -> bool:
    """Whether ``uri`` is a redirect URI of ``server`` on the workspace at ``origin``."""
    if uri is None:
        return False
    try:
        return origin_of(uri) == origin.rstrip("/") and server_of(uri) == server
    except ValueError:
        return False


_ANY_SEGMENT: Final = "A" * 22
"""A segment, to check an origin a redirect URI may be on."""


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
