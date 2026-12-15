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
)
from sandbox_science.orchestrator.control import ControlError
from sandbox_science.orchestrator.control.errors import (
    CONFLICT,
    INVALID_REQUEST,
    NOT_FOUND,
    UNAVAILABLE,
)
from sandbox_science.orchestrator.documents import DocumentStore

from .records import Actor, Credential, Record, Server
from .store import (
    UNREADABLE,
    ManagedRecords,
    clear_envelopes,
    kept_as,
    now,
    put,
    row,
    tolerant,
)

MAX_BYTES: Final = 65536
_VARIABLE: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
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
    documents: DocumentStore, actor: Actor, server: str, envelope: Envelope, *, expected: int
) -> Record:
    """An admin's sealed credential from the workspace (MC-18): ``set_sealed``."""
    return set_sealed(ManagedRecords(documents.control), actor, server, envelope, expected=expected)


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
    records: ManagedRecords, actor: Actor, server: str, envelope: Envelope, *, expected: int
) -> Record:
    """Set ``server``'s credential to ``envelope``'s values (MC-18): a rotation when it has
    one (MC-23). The envelope is kept apart and its write ID taken once; the one pending
    before it, if any, is cleared."""
    folder = state_dir(records)
    return records.write(
        actor,
        "set",
        "credential",
        server,
        lambda db: set_in(db, folder, actor, server, envelope, expected=expected),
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
) -> Record:
    """``set_sealed``'s change in the open change ``db``, as a file's apply makes it too,
    which ``adopt`` takes an interactive credential with."""
    target = row(db, "server", server)
    if target is None or target.status == "removed" or not isinstance(target.body, Server):
        raise ControlError(NOT_FOUND, f"there is no server {server}")
    if target.body.auth not in STATIC:
        raise ControlError(
            INVALID_REQUEST,
            f"server {server} is {target.body.auth}: only a headers or bearer server takes "
            "a static credential",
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
    since = None
    if live and held is not None and held.holds_value:
        # Its provider holds a value meanwhile: the registrar's, or the operator's.
        since = held.applied_at or now()
    body = Credential(
        keys=target.body.keys(),
        state="pending",
        write=envelope.write,
        sealed_to=key.id,
        digest=envelope.digest(),
        set_by=actor.shown,
        set_at=now(),
        applied_at=since,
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
    of the registrar's whose credential is gone. Never a value: an envelope opens only with
    the registrar's key."""
    if records.control.missing:
        return ManagedCredentials()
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
        for found in tx.sql.execute(
            "SELECT name, json_extract(body, '$.provider') FROM managed_records "
            "WHERE kind='credential' AND status='removed' "
            "AND json_extract(body, '$.provider') IS NOT NULL ORDER BY name"
        ).fetchall():
            name, provider = str(found[0]), str(found[1])
            # Only a provider the registrar made: an adopted one is the operator's to delete.
            if provider == f"ss-mcp-{name}":
                removed.append(RemovedProvider(server=name, provider=provider))
    return ManagedCredentials(
        pending=tuple(waiting[:MAX_PENDING]), removed=tuple(removed[:MAX_PENDING])
    )


def report(records: ManagedRecords, server: str, said: CredentialReport) -> Record:
    """The registrar's outcome for ``server`` (MC-20): a write ``applied`` or ``failed``,
    which clears its envelope, or a removed credential's provider ``deleted``. Attributed to
    who set the credential, or who removed it, with the registrar named in the event. A
    report of a write that is no longer the latest is refused, and changes nothing."""
    with records.control.read() as tx:
        operation = "remove" if said.state == "deleted" else "set"
        found = tx.sql.execute(
            "SELECT actor FROM managed_events WHERE kind='credential' AND name=? "
            "AND operation=? AND outcome='done' ORDER BY event_id DESC LIMIT 1",
            (server, operation),
        ).fetchone()
    try:
        who = Actor.model_validate_json(found[0]) if found is not None else None
    except ValidationError:
        who = None
    actor = who or Actor(way="cli", name="registrar")

    def reported(db: sqlite3.Connection) -> Record:
        with tolerant():
            current = row(db, "credential", server)
        if (
            current is None
            or current.state == UNREADABLE
            or not isinstance(current.body, Credential)
        ):
            raise ControlError(NOT_FOUND, f"there is no credential {server} that reads")
        body = current.body
        note: dict[str, object] = {"by": "registrar", "provider": said.provider}
        if said.state == "deleted":
            if current.status != "removed" or body.provider != said.provider:
                raise ControlError(CONFLICT, f"{said.provider} is no removed credential's provider")
            gone = _changed(body, provider=None, revision=None)
            return kept_as(db, actor, "deleted", current, gone, note)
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
        clear_envelopes(db, server)
        if said.state == "applied":
            made = _changed(
                body,
                state="applied",
                applied_at=now(),
                provider=said.provider,
                revision=said.revision,
                reason=None,
            )
        else:
            made = _changed(body, state="failed", reason=said.reason or None)
        return kept_as(db, actor, said.state, current, made, {**note, "write": said.write})

    return records.write(actor, said.state, "credential", server, reported)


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
        key, equals, value = text.removeprefix("export ").partition("=")
        key, value = key.strip(), value.strip()
        if not equals or _VARIABLE.fullmatch(key) is None:
            raise ControlError(INVALID_REQUEST, f"{path}, line {number}: not KEY=VALUE")
        if len(value) > 1 and value[0] in "'\"" and value[-1] == value[0]:
            value = value[1:-1]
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
            raise ControlError(INVALID_REQUEST, f"{key}: {variable!r} is not a variable's name")
    return _complete(
        {key: environ.get(variable, "") for key, variable in names.items()}, keys, "the environment"
    )


def _changed(body: Credential, **fields: object) -> Credential:
    return Credential.model_validate({**body.model_dump(), **fields})


def _complete(found: dict[str, str], keys: Collection[str], where: str) -> dict[str, str]:
    missing = sorted(key for key in keys if not found.get(key))
    if missing or set(found) != set(keys):
        raise ControlError(INVALID_REQUEST, f"{where} gives no {', '.join(missing) or 'such keys'}")
    if not all(value.isprintable() for value in found.values()):
        raise ControlError(INVALID_REQUEST, f"a value in {where} has a control character")
    return found
