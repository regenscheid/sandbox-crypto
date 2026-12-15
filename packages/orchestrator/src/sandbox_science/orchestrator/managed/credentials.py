# SPDX-License-Identifier: MIT
"""A managed server's credential (docs/specs/managed-connectors-and-skills.md, MC-9, MC-18
to MC-23, MC-45).

- **Entered.** The operator's ways take it never as a command-line argument, but from a
  file of ``KEY=VALUE`` lines that is the operator's own and private, or from named
  environment variables (``from_file``, ``from_environment``), and seal it in the
  operator's process to the registrar's public key before anything leaves it (``seal``);
  the browser seals it with WebCrypto (lane M6). Either gives ``set_sealed`` an envelope.
- **Stored.** ``set_sealed`` keeps the envelope apart from the credential's record
  (``managed_envelopes``, control store version 102), with its write ID, which is taken
  once; the record keeps its key names, its state ``pending``, its write ID, the sealing
  key's ID, the envelope's digest and who set it, never the envelope. Control cannot open
  it: the private key is the registrar's alone.
- **Applied.** Control gives the registrar the envelopes pending and the providers to
  delete (``pending``) and takes its outcome (``report``): the envelope is then cleared,
  and the state is ``applied``, with the provider and its revision, or ``failed``, with
  the registrar's reason, which names no value.
- **The key.** Control records the registrar's public key from its settings in its state
  directory at each start (``record_key``), where the CLI and the workspace read it
  (``sealing_key``), and refuses an envelope sealed to another.
"""

from __future__ import annotations

import os
import re
import sqlite3
import stat
import tempfile
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Final

from pydantic import ValidationError

from sandbox_science.contracts.sealing import (
    MAX_PENDING,
    Bound,
    CredentialReport,
    Envelope,
    ManagedCredentials,
    PendingCredential,
    RemovedProvider,
    SealingError,
    SealingKey,
    new_write,
    sealed_now,
)
from sandbox_science.orchestrator.control import ControlError
from sandbox_science.orchestrator.control.errors import (
    CONFLICT,
    INVALID_REQUEST,
    NOT_FOUND,
    POLICY_DENIED,
    UNAVAILABLE,
)
from sandbox_science.orchestrator.documents import DocumentStore

from .records import Actor, Credential, Record, Server
from .store import (
    UNREADABLE,
    ManagedRecords,
    clear_envelopes,
    event,
    kept_as,
    now,
    put,
    row,
    settle,
    tolerant,
)

MAX_BYTES: Final = 65536
MAX_WAITING: Final = 8
"""The ``waiting`` events one write gets at most: a reason that keeps changing, such as one
with a time in it, changes the record and makes an event no more often than this."""
_VARIABLE: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
_BLANK: Final = " \t"
_COMMENT: Final = re.compile(r"[ \t]+#")
KEY_FILE: Final = "sealing-key.json"
"""The registrar's public key, in control's state directory, as control last started."""
_KEY_BYTES: Final = 4096
STATIC: Final = ("headers", "bearer")
"""The modes whose credential is a value the registrar puts into a provider (MC-24)."""


def provider_of(name: str, server: Server) -> str:
    """The provider a server's credential goes into: its adopted one, or ``ss-mcp-<name>``."""
    return server.provider or f"ss-mcp-{name}"


def record_key(state_dir: Path, key: SealingKey | None) -> None:
    """Control's record of the registrar's public key, at each start, from its settings:
    none removes it, so that nothing is sealed to a key control no longer names."""
    path = state_dir / KEY_FILE
    if key is None:
        path.unlink(missing_ok=True)
        return
    state_dir.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".sealing-key-", dir=state_dir)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(key.model_dump_json() + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def sealing_key(state_dir: Path) -> SealingKey:
    """The registrar's public key as control last recorded it; refused when there is none."""
    try:
        with (state_dir / KEY_FILE).open("rb") as stream:
            raw = stream.read(_KEY_BYTES + 1)
        if len(raw) > _KEY_BYTES:
            raise ValueError("too large")
        return SealingKey.model_validate_json(raw)
    except FileNotFoundError:
        raise ControlError(
            UNAVAILABLE,
            "this deployment has no sealing key: control records the registrar's public key "
            "at its start, from its settings' sealing (the launcher's or the site's)",
        ) from None
    except (OSError, ValueError):  # a ValidationError is one
        raise ControlError(UNAVAILABLE, "the recorded sealing key cannot be read") from None


def state_dir(records: ManagedRecords) -> Path:
    return records.control.path.parent


def served_key(documents: DocumentStore) -> SealingKey:
    """The sealing key as the workspace gives it to the browser (MC-19)."""
    return sealing_key(documents.control.path.parent)


def set_by_app(
    documents: DocumentStore,
    actor: Actor,
    server: str,
    envelope: Envelope,
    *,
    expected: int,
    server_revision: int | None = None,
) -> Record:
    """An admin's sealed credential from the workspace (MC-18): ``set_sealed``."""
    return set_sealed(
        ManagedRecords(documents.control),
        actor,
        server,
        envelope,
        expected=expected,
        server_revision=server_revision,
    )


def seal(records: ManagedRecords, server: str, values: Mapping[str, str]) -> Envelope:
    """``values`` sealed in this process for a new write of ``server``'s credential, to the
    registrar's public key control recorded (MC-9, MC-19)."""
    found = records.record("server", server)
    if found.state == UNREADABLE or not isinstance(found.body, Server):
        raise ControlError(INVALID_REQUEST, f"server {server} cannot be read: repair it first")
    return seal_for(sealing_key(state_dir(records)), server, found.body, values)


def seal_for(key: SealingKey, name: str, server: Server, values: Mapping[str, str]) -> Envelope:
    """``values`` sealed to ``key`` for a new write of the credential of ``server``, named
    ``name``, as its record stands: its provider, its headers and its scheme."""
    from sandbox_science.contracts import sealing

    if server.auth not in STATIC:
        raise ControlError(INVALID_REQUEST, f"server {name} takes no static credential")
    bound = Bound(
        deployment=key.deployment,
        server=name,
        write=new_write(),
        sealed_at=sealed_now(),
        provider=provider_of(name, server),
        headers=server.headers,
        scheme=server.scheme,
    )
    try:
        return sealing.seal(key, bound, values)
    except SealingError as error:
        raise ControlError(INVALID_REQUEST, str(error)) from None
    except ImportError:
        raise ControlError(
            UNAVAILABLE,
            "sealing needs the cryptography package (sandbox-science-contracts[sealing]), "
            "which the launcher's environment has",
        ) from None


def set_sealed(
    records: ManagedRecords,
    actor: Actor,
    server: str,
    envelope: Envelope,
    *,
    expected: int,
    server_revision: int | None = None,
) -> Record:
    """Set ``server``'s credential to ``envelope``'s values (MC-18): a rotation when it has
    one (MC-23). The envelope is kept apart and its write ID taken once; the one pending
    before it, if any, is cleared. With ``server_revision``, the server's revision the
    envelope was sealed for, a server changed since is a conflict that sets nothing: its
    headers, scheme or provider may have moved, and the envelope would only fail at the
    registrar."""
    folder = state_dir(records)
    return records.write(
        actor,
        "set",
        "credential",
        server,
        lambda db: set_in(
            db, folder, actor, server, envelope, expected=expected, server_revision=server_revision
        ),
    )


def set_in(
    db: sqlite3.Connection,
    folder: Path,
    actor: Actor,
    server: str,
    envelope: Envelope,
    *,
    expected: int,
    adopt: bool = False,
    server_revision: int | None = None,
) -> Record:
    """``set_sealed``'s change in the open change ``db``, as a file's apply makes it too,
    which ``adopt`` takes an interactive credential with."""
    target = row(db, "server", server)
    if target is None or target.status == "removed" or not isinstance(target.body, Server):
        raise ControlError(NOT_FOUND, f"there is no server {server}")
    if server_revision is not None and target.revision != server_revision:
        # The revision it is at, as a stale credential's conflict names its own.
        raise ControlError(
            CONFLICT,
            f"server {server} is at revision {target.revision}, not {server_revision}, the one "
            "the credential was sealed for: seal it again",
            {"revision": target.revision},
        )
    if target.body.auth not in STATIC:
        raise ControlError(
            INVALID_REQUEST,
            f"server {server} is {target.body.auth}: only a headers or bearer server takes "
            "a static credential",
        )
    if actor.way == "app" and target.body.provider is not None:
        raise ControlError(
            POLICY_DENIED,
            f"server {server}'s provider {target.body.provider} is the operator's (adopted, "
            "MC-50): its credential is set with the CLI or a file",
        )
    key = sealing_key(folder)
    if envelope.key != key.id:
        raise ControlError(CONFLICT, f"it was sealed to another key than the registrar's, {key.id}")
    taken = db.execute(
        "SELECT 1 FROM managed_envelopes WHERE write_id=?", (envelope.write,)
    ).fetchone()
    if taken is not None:
        raise ControlError(CONFLICT, "its write ID was taken before: seal it again")
    with tolerant():
        before = row(db, "credential", server)
    # One that no longer reads is set over, as a change writes over it: it held nothing.
    sound = before is not None and before.state != UNREADABLE
    held = before.body if sound and before and isinstance(before.body, Credential) else None
    live = before is not None and before.status == "active" and held is not None
    # Its provider holds a value meanwhile: the registrar's last, if it went to the
    # provider the server has now, or the operator's, if it is in that provider.
    provider = provider_of(server, target.body)
    since = held.applied_at if live and held is not None and held.provider == provider else None
    inherited = (
        live
        and held is not None
        and (held.state == "external" or held.inherited)
        and held.provider in (None, provider)
    )
    body = Credential(
        keys=target.body.keys(),
        state="pending",
        write=envelope.write,
        sealed_to=key.id,
        digest=envelope.digest(),
        set_by=actor.shown,
        set_at=now(),
        applied_at=since,
        inherited=inherited,
        provider=held.provider if held is not None else None,
        revision=held.revision if live and held is not None else None,
    )
    note = {"write": envelope.write, "key": key.id}
    made = put(
        db, actor, "credential", server, body,
        expected=expected, operation="set", note=note, sealed=True, adopt=adopt,
    )  # fmt: skip
    clear_envelopes(db, server)
    db.execute(
        "INSERT INTO managed_envelopes VALUES(?,?,?,?,?,?)",
        (envelope.write, server, key.id, body.digest, envelope.model_dump_json(), now()),
    )
    return made


def pending(records: ManagedRecords) -> ManagedCredentials:
    """What the registrar has to do (``GET /managed/credentials``): each envelope pending
    of a server that takes it, with the server's provider and headers, and each provider
    of the registrar's that no server uses now (``removed``). Never a value: an envelope
    opens only with the registrar's key.

    The registrar writes only the provider an envelope is handed out for, so that is when
    control records ``ss-mcp-<server>`` as one that may hold a value (``managed_providers``),
    before the registrar can write it: a report lost, a withdrawal, a removal or a switch to
    an adopted provider then still lists it until the registrar reports it deleted."""
    if records.control.missing:
        return ManagedCredentials()
    # A truncation of the write-ahead log a reader kept from finishing, in any process.
    settle(records.control)
    waiting: list[PendingCredential] = []
    removed: list[RemovedProvider] = []
    with records.control.read() as tx, tolerant():
        for server, write, envelope in tx.sql.execute(
            "SELECT server, write_id, envelope FROM managed_envelopes "
            "WHERE envelope IS NOT NULL ORDER BY created, write_id"
        ).fetchall():
            target = row(tx.sql, "server", server)
            held = row(tx.sql, "credential", server)
            if (
                target is None
                or held is None
                or target.status == "removed"
                or held.status != "active"
                or UNREADABLE in (target.state, held.state)
                or not isinstance(target.body, Server)
                or not isinstance(held.body, Credential)
                or held.body.write != write
                or target.body.auth not in STATIC
            ):
                continue  # its credential is gone or set again: nothing opens it now
            try:
                sealed = Envelope.model_validate_json(envelope)
            except ValidationError:
                continue
            waiting.append(
                PendingCredential(
                    server=server,
                    write=write,
                    provider=provider_of(server, target.body),
                    headers=target.body.headers,
                    scheme=target.body.scheme,
                    envelope=sealed,
                )
            )
    waiting = waiting[:MAX_PENDING]
    if made := [job.server for job in waiting if job.provider == f"ss-mcp-{job.server}"]:
        with records.control.write() as tx:
            tx.sql.executemany(
                "INSERT OR IGNORE INTO managed_providers VALUES(?,?,?)",
                [(server, f"ss-mcp-{server}", now()) for server in made],
            )
    with records.control.read() as tx:
        for server, provider in tx.sql.execute(
            "SELECT server, provider FROM managed_providers ORDER BY server"
        ).fetchall():
            if not uses(tx.sql, str(server)):
                removed.append(RemovedProvider(server=str(server), provider=str(provider)))
    return ManagedCredentials(pending=tuple(waiting), removed=tuple(removed[:MAX_PENDING]))


def uses(db: sqlite3.Connection, server: str) -> bool:
    """Whether ``ss-mcp-<server>`` holds, or is about to hold, the value ``server`` takes
    now: whatever its record became, while an ``oauth`` connection holds it or its refresh
    configuration is still to delete (``connections.holds``); an
    active or disabled ``headers`` or ``bearer`` server that adopts no provider,
    with a credential not withdrawn that is pending, or whose last value the registrar
    applied there. One that holds an earlier value, which a later one replaced in an adopted
    provider before the server came back to its own, is used by none and deleted. A record
    that does not read is taken to use it: nothing is deleted on a doubt."""
    from . import connections  # which imports this module

    if connections.holds(db, server):
        # An oauth connection's token, or its refresh configuration still to delete, which
        # goes first (MC-59), whatever became of its server since.
        return True
    with tolerant():
        target = row(db, "server", server)
        held = row(db, "credential", server)
    if target is None or target.status == "removed":
        return False
    if UNREADABLE in (target.state, held.state if held is not None else None):
        return True
    if isinstance(target.body, Server) and target.body.auth == "oauth":
        return False
    if not isinstance(target.body, Server) or target.body.auth not in STATIC:
        return False
    if target.body.provider is not None or held is None or held.status != "active":
        return False
    body = held.body
    if not isinstance(body, Credential):
        return True
    own = f"ss-mcp-{server}"
    return body.state == "pending" or (body.applied_at is not None and body.provider == own)


def report(records: ManagedRecords, server: str, said: CredentialReport) -> Record:
    """The registrar's outcome for ``server`` (MC-20): a write ``applied`` or ``failed``,
    which clears its envelope; ``waiting``, why a write is not applied yet, which the
    record shows; or a provider of the registrar's that no server uses ``deleted``.
    Attributed to who set the credential, or who last removed or changed it, with the
    registrar named in the event, a refusal's too. A report of a write that is no longer
    the latest is refused, and changes nothing."""
    with records.control.read() as tx:
        found = tx.sql.execute(
            "SELECT actor FROM managed_events WHERE name=? AND outcome='done' "
            "AND ((kind='credential' AND operation=?) OR (? AND kind='server' "
            "AND operation IN ('change','remove','disconnect'))) ORDER BY event_id DESC LIMIT 1",
            (server, "remove" if said.state == "deleted" else "set", said.state == "deleted"),
        ).fetchone()
    try:
        who = Actor.model_validate_json(found[0]) if found is not None else None
    except ValidationError:
        who = None
    actor = who or Actor(way="cli", name="registrar")

    def reported(db: sqlite3.Connection) -> Record:
        with tolerant():
            current = row(db, "credential", server)
        note: dict[str, object] = {"by": "registrar", "provider": said.provider}
        if said.state == "deleted":
            held = db.execute(
                "SELECT provider FROM managed_providers WHERE server=?", (server,)
            ).fetchone()
            if held is None or held[0] != said.provider or uses(db, server):
                raise ControlError(
                    CONFLICT, f"{said.provider} is no provider of the registrar's to delete"
                )
            db.execute("DELETE FROM managed_providers WHERE server=?", (server,))
            # An oauth server's provider has no credential record: its server keeps the event.
            with tolerant():
                kept = current or row(db, "server", server)
            if kept is None:
                raise ControlError(NOT_FOUND, f"there is no server {server}")
            event(db, actor, "deleted", kept.kind, server, kept.revision, kept.revision, note)
            return kept
        if (
            current is None
            or current.state == UNREADABLE
            or not isinstance(current.body, Credential)
        ):
            raise ControlError(NOT_FOUND, f"there is no credential {server} that reads")
        body = current.body
        if current.status == "removed" or body.state != "pending" or body.write != said.write:
            raise ControlError(
                CONFLICT, f"write {said.write} is not {server}'s credential pending now"
            )
        target = row(db, "server", server)
        wanted = (
            provider_of(server, target.body) if target and isinstance(target.body, Server) else None
        )
        if said.provider != wanted:
            raise ControlError(CONFLICT, f"{said.provider} is not server {server}'s provider")
        if said.state == "waiting":
            if body.reason == (said.reason or None):
                return current  # said already
            (told,) = db.execute(
                "SELECT count(*) FROM managed_events WHERE kind='credential' AND name=? "
                "AND operation='waiting' AND outcome='done' AND json_extract(detail, '$.write')=?",
                (server, said.write),
            ).fetchone()
            if told >= MAX_WAITING:
                return current  # bounded: the record keeps the last reason it took
            made = _changed(body, reason=said.reason or None)
            return kept_as(db, actor, "waiting", current, made, {**note, "write": said.write})
        clear_envelopes(db, server)
        if said.state == "applied":
            made = _changed(
                body,
                state="applied",
                applied_at=now(),
                inherited=False,  # the registrar's value now, not the operator's
                provider=said.provider,
                revision=said.revision,
                reason=said.reason or None,  # such as an update that took though it failed
            )
        else:
            made = _changed(body, state="failed", reason=said.reason or None)
        return kept_as(db, actor, said.state, current, made, {**note, "write": said.write})

    return records.write(
        actor, said.state, "credential", server, reported, refusal={"by": "registrar"}
    )


def from_file(path: Path, keys: Collection[str]) -> dict[str, str]:
    """``keys``' values from the file, once it is shown to be a regular file of this
    user's that no one else may read, as the launcher reads the owner's provider file."""
    try:
        # Without waiting: a FIFO's open would block until a writer came.
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NOCTTY | os.O_NONBLOCK
        descriptor = os.open(path, flags)
    except OSError as error:
        raise ControlError(INVALID_REQUEST, f"cannot open {path}: {error.strerror}") from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ControlError(INVALID_REQUEST, f"{path} is not a regular file with one link")
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            mode = stat.S_IMODE(info.st_mode)
            raise ControlError(INVALID_REQUEST, f"{path} must be yours and mode 600, not {mode:o}")
        raw = os.read(descriptor, MAX_BYTES + 1)
    finally:
        os.close(descriptor)
    if len(raw) > MAX_BYTES:
        raise ControlError(INVALID_REQUEST, f"{path} is over {MAX_BYTES} bytes")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ControlError(INVALID_REQUEST, f"{path} is not UTF-8 text") from None
    found: dict[str, str] = {}
    for number, line in enumerate(text.split("\n"), 1):
        text = line.removesuffix("\r").strip()
        if not text or text.startswith("#"):
            continue
        key, equals, raw_value = text.removeprefix("export ").partition("=")
        key = key.strip()
        if not equals or _VARIABLE.fullmatch(key) is None:
            raise ControlError(INVALID_REQUEST, f"{path}, line {number}: not KEY=VALUE")
        value = _value(raw_value)
        if value is None:
            raise ControlError(
                INVALID_REQUEST, f"{path}, line {number}, {key}: its quotes do not match"
            )
        if key in keys:
            if key in found:
                raise ControlError(INVALID_REQUEST, f"{path}: {key} is set twice")
            found[key] = value
    return _complete(found, keys, str(path))


def from_environment(
    names: Mapping[str, str], keys: Collection[str], environ: Mapping[str, str] = os.environ
) -> dict[str, str]:
    """``keys``' values from the environment variables ``names`` gives each."""
    for key, variable in names.items():
        if _VARIABLE.fullmatch(variable) is None:
            # Never repeated: what was given may be the value itself, mistaken for a name.
            raise ControlError(
                INVALID_REQUEST, f"{key}: what --from-env names for it is not a variable's name"
            )
    return _complete(
        {key: environ.get(variable, "") for key, variable in names.items()}, keys, "the environment"
    )


def _value(raw: str) -> str | None:
    """A value as ``access_provider`` reads the owner's file: unquoted, or within matching
    quotes with only a comment after them, a ``#`` after spaces beginning an unquoted one's
    comment; None if its quotes are wrong."""
    value = raw.strip(_BLANK)
    if value[:1] in ("'", '"'):
        end = value.find(value[0], 1)
        after = value[end + 1 :].strip(_BLANK) if end > 0 else "unclosed"
        if after and not after.startswith("#"):
            return None
        return value[1:end].strip(_BLANK)
    return _COMMENT.split(value, maxsplit=1)[0].strip(_BLANK)


def _changed(body: Credential, **fields: object) -> Credential:
    return Credential.model_validate({**body.model_dump(), **fields})


def _complete(found: dict[str, str], keys: Collection[str], where: str) -> dict[str, str]:
    missing = sorted(key for key in keys if not found.get(key))
    if missing or set(found) != set(keys):
        raise ControlError(INVALID_REQUEST, f"{where} gives no {', '.join(missing) or 'such keys'}")
    if not all(value.isprintable() for value in found.values()):
        raise ControlError(INVALID_REQUEST, f"a value in {where} has a control character")
    return found
