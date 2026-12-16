# SPDX-License-Identifier: MIT
"""What the runtime manager keeps on its PVC (KRB-9), each file mode 600 in a mode-700
directory, replaced in one step and synced:

```
<state_dir>/
    sandbox.json                  the owned sandbox: name, ID, image, revision, placement,
                                  and ``outcome`` when the gateway rolled its create back
    runtimes.json                 every runtime sandbox name the manager has recorded, with
                                  its claim, volume and node once seen (``RuntimeHistory``)
    volume-journal.json           each runtime volume deletion: intent, then done or failed
    volumes.json                  the last look at the runtime's volumes (``VolumeReport``)
    infrastructure-recovery.json  the journal of automatic actions (``RecoveryState``)
    credentials.json              the in-flight credentials request, and whether an exec used it
    request.json, result.json     an operator request and its receipt
    provider-refresh.json         the operator's request to update the MCP provider at the Pod's
                                  next start, which its registering init container takes
    provider-refreshed.json       that update, done, until the manager has said so
    connectors/<project>/         each connector project's records, current sandbox, token
                                  request journal and recovery journal (``connectors``)
    request.claimed.json          the request the serving process has taken and is answering
    request.lock                  held by the one operator request waiting for its receipt
    serve.lock                    held by the one serving process
    status.json                   the serving process: its instance nonce, PID and view
    policy.yaml, runtime.json     the runtime sandbox's policy and settings
```

The runtime's token is never written here, nor a connector's: each is held in memory,
and in a private temporary file only while it is uploaded.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal, NamedTuple, Self, cast

from pydantic import AwareDatetime, Field, StringConstraints, ValidationError, model_validator

from sandbox_science.contracts import SYSTEM_CLOCK, Clock
from sandbox_science.contracts.model import Contract
from sandbox_science.launcher import replacement
from sandbox_science.launcher.access_provider import REFRESHED
from sandbox_science.launcher.config import LauncherError, error_text
from sandbox_science.launcher.runtime_owner import Owned
from sandbox_science.launcher.state import write_private

_RECORD_BYTES = 16 * 1024
PROVIDER_DIRECTORY = "provider"
"""The directory of the state directory that the manager Pod's registering init container
mounts, and nothing else of it (``kubernetes_bundle.PROVIDER_SUBPATH``)."""
PROVIDER_REFRESH = "provider-refresh.json"
"""In it, the operator's request to update the MCP provider (``request refresh-provider``),
which that init container takes at the Pod's next start."""
PROVIDER_REFRESHED = REFRESHED
"""In it, what that init container leaves once it updated the provider."""
ROLLED_BACK = "create_rolled_back"
"""``sandbox.json``'s ``outcome`` for a create the gateway rolled back."""
NoteKind = Literal[
    "gateway_unreachable",
    "control_unreachable",
    "action_failed",
    "blocked",
    "volumes",
    "replacing",
    "connector_waiting",
]
"""What a status note is about, so that it is cleared when that condition ends."""
MAX_RUNTIMES = 256
"""The runtime sandboxes ``runtimes.json`` keeps, the newest; an older one's volume is no
longer the manager's to delete."""
MAX_JOURNAL = 256
"""The entries ``volume-journal.json`` keeps, the newest."""
_LIST_BYTES = 1024 * 1024
ObjectName = Annotated[str, StringConstraints(min_length=1, max_length=253)]
"""A Kubernetes object's name, as a record keeps it."""
Why = Annotated[str, StringConstraints(max_length=512)]


class RolledBack(NamedTuple):
    """A create the gateway rolled back: what it said, and when the manager saw it."""

    reason: str | None
    at: datetime


def read_bounded(path: Path, limit: int = 4096) -> bytes | None:
    """The file's bytes, None when it is missing; refused past ``limit``."""
    try:
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
    except FileNotFoundError:
        return None
    if len(data) > limit:
        raise LauncherError(f"{path.name} exceeds its byte bound")
    return data


class Placement(Contract):
    """What the sandbox was created from; a replacement by recovery reuses the placement."""

    image: str = Field(min_length=1, max_length=512)
    revision: str = Field(pattern=r"^[0-9a-f]{40}$")
    driver_config: str = Field(min_length=2, max_length=8192)
    driver_config_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @classmethod
    def of(cls, image: str, revision: str, driver_config: str) -> Placement:
        digest = hashlib.sha256(driver_config.encode()).hexdigest()
        return cls(
            image=image,
            revision=revision,
            driver_config=driver_config,
            driver_config_sha256=digest,
        )


class ManagerOwnership:
    """``runtime_owner``'s record as ``sandbox.json``, with the placement beside today's
    ``{name, id}`` keys, so ``FileOwnership`` reads the same file."""

    def __init__(self, path: Path, history: RuntimeHistory | None = None) -> None:
        self.path = path
        self.creating: Placement | None = None
        """The placement a create in progress records with the new name."""
        self.history = history
        """Where each name written is recorded first, so the manager knows its runtimes'
        volumes after their records are gone (``volumes``)."""

    def _document(self) -> dict[str, object] | None:
        data = read_bounded(self.path, _RECORD_BYTES)
        if data is None:
            return None
        value: object = json.loads(data)
        if not isinstance(value, dict):
            raise LauncherError("sandbox.json is malformed")
        return cast(dict[str, object], value)

    def read(self) -> Owned | None:
        document = self._document()
        if document is None:
            return None
        name, identity = document.get("name"), document.get("id")
        if not isinstance(name, str) or not (identity is None or isinstance(identity, str)):
            raise LauncherError("sandbox.json is malformed")
        return Owned(name, identity)

    def placement(self) -> Placement | None:
        document = self._document()
        if document is None or "driver_config" not in document:
            return None
        try:
            return Placement.model_validate(
                {key: document.get(key) for key in Placement.model_fields}
            )
        except ValidationError:
            raise LauncherError("sandbox.json's placement is malformed") from None

    def write(self, owned: Owned) -> None:
        document = self._document()
        if document is not None and document.get("name") == owned.name:
            kept = {key: document[key] for key in Placement.model_fields if key in document}
        else:
            kept = self.creating.model_dump() if self.creating is not None else {}
        if self.history is not None:
            try:
                self.history.recorded(owned, self.read())
            except (LauncherError, ValueError) as exc:
                # Only the volume care decides with it, and it refuses to while it is unread.
                self.history.warn(f"warning: {error_text(exc)}; {owned.name} is not recorded in it")
        record = {"name": owned.name, "id": owned.id, **kept}
        write_private(self.path, json.dumps(record) + "\n")

    def mark_rolled_back(self, reason: str | None, at: datetime) -> None:
        """Record on the recorded sandbox that the gateway rolled its create back."""
        document = self._document()
        if document is None:
            raise LauncherError("no runtime sandbox is recorded to mark")
        marked = document | {"outcome": ROLLED_BACK, "reason": reason, "at": at.isoformat()}
        write_private(self.path, json.dumps(marked) + "\n")

    def rolled_back(self) -> RolledBack | None:
        """The rollback marked on the record, if any."""
        document = self._document()
        if document is None or document.get("outcome") != ROLLED_BACK:
            return None
        reason, at = document.get("reason"), document.get("at")
        try:
            when = datetime.fromisoformat(at) if isinstance(at, str) else None
        except ValueError:
            when = None
        if when is None or when.tzinfo is None or not (reason is None or isinstance(reason, str)):
            raise LauncherError("sandbox.json's rollback is malformed")
        return RolledBack(reason, when)

    def remove(self) -> None:
        self.path.unlink()

    def document(self) -> dict[str, object] | None:
        """The whole record, for status."""
        return self._document()


class CredentialsRecord(Contract):
    """The request ID journaled before control is called, so a crash replays it."""

    request: str = Field(pattern=r"^[0-9a-f]{32}$")
    started: bool = False
    """An exec started with this request's values: a restart asks anew, revoking any
    runtime that may still hold them."""


class Status(Contract):
    """The serving process, as ``request`` finds and ``request status`` shows it."""

    instance: str = Field(pattern=r"^instance-[0-9a-f]{32}$")
    pid: int = Field(gt=0)
    runtime: Literal["starting", "running", "stopped"]
    """``starting`` until the process's first reconcile has finished."""
    sandbox: str | None = Field(default=None, max_length=128)
    control_instance: str | None = Field(default=None, max_length=128)
    note: str | None = Field(default=None, max_length=512)
    """The current condition that needs attention, for the operator; None when there is
    none. It is cleared when the condition ends."""
    note_kind: NoteKind | None = None
    note_since: AwareDatetime | None = None
    """When the condition began; it stays while the condition lasts."""
    connectors: dict[str, Annotated[str, StringConstraints(max_length=512)]] = Field(
        default_factory=dict[str, str], max_length=32
    )
    """Each connector project's connector: running in its sandbox, not running, blocked and
    why, or none for a policy that leaves every server out."""

    @model_validator(mode="after")
    def _note(self) -> Self:
        if (self.note is None) != (self.note_kind is None) or (self.note is None) != (
            self.note_since is None
        ):
            raise ValueError("a status note has a kind and a since time, and only a note has")
        return self


class ManagerRequest(replacement.Request):
    """An operator's request to the serving manager, bound to its instance nonce."""

    action: Literal[
        "bootstrap", "replace", "stop", "forget", "refresh-provider", "replace-connector"
    ]
    delete: bool = False
    project: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
    """With ``replace-connector``, the connector project whose connector is replaced."""

    @model_validator(mode="after")
    def _manager(self) -> Self:
        if self.instance is None:
            raise ValueError("a runtime manager request names the manager's instance")
        if (self.action == "stop") != self.delete:
            raise ValueError("stop is teardown: it needs delete, which nothing else takes")
        if (self.action == "replace-connector") != (self.project is not None):
            raise ValueError("replace-connector names a project, which nothing else takes")
        return self


Result = replacement.Result


class RuntimeEntry(Contract):
    """One runtime sandbox the manager recorded: its name before its create, its ID once
    the gateway gave one, and its workspace claim, volume and node once a look at the
    cluster found them (``volumes``)."""

    name: str = Field(pattern=r"^ss-orch-[0-9a-f]{10}$")
    id: str | None = Field(default=None, min_length=1, max_length=256)
    recorded_at: AwareDatetime | None = None
    """None for the sandbox recorded before the manager kept this history."""
    claim: ObjectName | None = None
    volume: ObjectName | None = None
    node: ObjectName | None = None


class History(Contract):
    """``runtimes.json``."""

    since: AwareDatetime
    """When the manager began to keep it: a runtime volume created before then has no entry
    and is the manager's only by its claim (``volumes``)."""
    runtimes: tuple[RuntimeEntry, ...] = Field(default=(), max_length=MAX_RUNTIMES)


class RuntimeHistory:
    """Every runtime sandbox name the manager has recorded, oldest first, beside
    ``sandbox.json``, which holds only the current one."""

    def __init__(
        self, path: Path, clock: Clock = SYSTEM_CLOCK, warn: Callable[[str], None] = print
    ) -> None:
        self.path, self.clock, self.warn = path, clock, warn

    def read(self) -> History | None:
        try:
            data = read_bounded(self.path, _LIST_BYTES)
            return None if data is None else History.model_validate_json(data)
        except (LauncherError, ValueError) as exc:
            raise LauncherError(f"runtimes.json cannot be read: {error_text(exc, 300)}") from None

    def _save(self, history: History) -> None:
        write_private(self.path, history.model_dump_json() + "\n")

    def start(self, current: Owned | None) -> History:
        """The history, begun now with ``current``, the sandbox recorded before it, if
        there is none yet."""
        found = self.read()
        if found is not None:
            return found
        runtimes = () if current is None else (RuntimeEntry(name=current.name, id=current.id),)
        begun = History(since=self.clock.now(), runtimes=runtimes)
        self._save(begun)
        return begun

    def recorded(self, owned: Owned, previous: Owned | None) -> None:
        """Record ``owned`` as ``sandbox.json`` is about to: a new name at the end, a known
        one's ID. ``previous`` is the record it replaces."""
        history = self.start(previous)
        entries = list(history.runtimes)
        for index, entry in enumerate(entries):
            if entry.name == owned.name:
                if owned.id is None or entry.id == owned.id:
                    return
                entries[index] = entry.model_copy(update={"id": owned.id})
                break
        else:
            entries.append(RuntimeEntry(name=owned.name, id=owned.id, recorded_at=self.clock.now()))
        self._save(history.model_copy(update={"runtimes": tuple(entries[-MAX_RUNTIMES:])}))

    def observed(self, name: str, claim: str, volume: str, node: str | None) -> None:
        """Note a recorded runtime's claim, volume and node, once seen in the cluster."""
        history = self.read()
        if history is None:
            return
        entries = list(history.runtimes)
        for index, entry in enumerate(entries):
            if entry.name != name:
                continue
            seen = {"claim": claim, "volume": volume, "node": node or entry.node}
            if any(getattr(entry, key) != value for key, value in seen.items()):
                entries[index] = RuntimeEntry.model_validate(entry.model_dump() | seen)
                self._save(history.model_copy(update={"runtimes": tuple(entries)}))
            return


class VolumeEntry(Contract):
    """One step of a runtime volume's deletion, journaled as the operator's cleanup
    journals its own: the intent before the change, then done or failed."""

    at: AwareDatetime
    by: str = Field(min_length=1, max_length=256)
    phase: Literal["intent", "done", "failed"]
    volume: ObjectName
    claim: ObjectName | None = None
    claim_uid: ObjectName | None = None
    sandbox: str | None = Field(default=None, pattern=r"^ss-orch-[0-9a-f]{10}$")
    size: str = Field(default="", max_length=64)
    why: Why = ""
    without_checkpoint: bool = True
    """A runtime volume needs none: it holds only replaceable scratch and configuration."""


class Journal(Contract):
    """``volume-journal.json``."""

    entries: tuple[VolumeEntry, ...] = Field(default=(), max_length=MAX_JOURNAL)


class VolumeJournal:
    """The newest ``MAX_JOURNAL`` steps of runtime volume deletions, each written in one
    synced step before the next effect, so that an intent survives a crash before its
    end and the next look settles it (``volumes.settle``)."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def entries(self) -> tuple[VolumeEntry, ...]:
        data = read_bounded(self.path, _LIST_BYTES)
        return () if data is None else Journal.model_validate_json(data).entries

    def add(self, entry: VolumeEntry) -> None:
        kept = (*self.entries(), entry)[-MAX_JOURNAL:]
        write_private(self.path, Journal(entries=kept).model_dump_json() + "\n")

    def open(self) -> list[VolumeEntry]:
        """The intents that no done or failed has followed."""
        pending: dict[str, VolumeEntry] = {}
        for entry in self.entries():
            if entry.phase == "intent":
                pending[entry.volume] = entry
            else:
                pending.pop(entry.volume, None)
        return list(pending.values())


class VolumeLine(Contract):
    """A runtime volume in a report, and why it went or stays."""

    volume: ObjectName
    claim: ObjectName | None = None
    size: str = Field(default="", max_length=64)
    created: AwareDatetime | None = None
    node: ObjectName | None = None
    why: Why


class NodeRoom(Contract):
    """Room for runtime volumes on a node the runtime may run on."""

    node: ObjectName
    fits: int | None = Field(default=None, ge=0)
    """How many more runtime volumes Longhorn can place there; None when it is not known."""
    schedulable: int | None = Field(default=None, ge=0)
    """The bytes Longhorn can still schedule there."""
    previous: int = Field(default=0, ge=0)
    """The previous runtime volumes on it."""


class VolumeReport(Contract):
    """``volumes.json``: the manager's last look at its runtime's volumes, which ``request
    status`` shows."""

    at: AwareDatetime
    connector_claims: tuple[ObjectName, ...] = Field(default=(), max_length=MAX_RUNTIMES)
    """Workspace claims of connector sandboxes the look found: an error each, since a
    connector mounts its anchor claim and gets none of OpenShell's own."""
    current: ObjectName | None = None
    """The current runtime's volume."""
    retained: str | None = Field(default=None, pattern=r"^ss-orch-[0-9a-f]{10}$")
    """The runtime sandbox after whose create a look deleted the old runtime volumes: until
    it is the current one, every look deletes."""
    size: int | None = Field(default=None, ge=0)
    """A runtime volume's bytes, which room is counted in."""
    deleted: tuple[VolumeLine, ...] = Field(default=(), max_length=MAX_RUNTIMES)
    kept: tuple[VolumeLine, ...] = Field(default=(), max_length=MAX_RUNTIMES)
    pending: tuple[VolumeLine, ...] = Field(default=(), max_length=MAX_RUNTIMES)
    """Older runtime volumes this look would have deleted, but did not: it was not one
    that deletes, it was blocked or a deletion failed."""
    rooms: tuple[NodeRoom, ...] = Field(default=(), max_length=MAX_RUNTIMES)
    room: Why | None = None
    """Why room is not known on some node, when it is not."""
    blocked: Why | None = None
    """Why this look deleted nothing it would have."""
    waiting: Why | None = None
    """The previous runtime sandboxes whose claims still exist (their deletion under way, or
    stuck): until they are gone the retention is not over, and the next look decides."""
    error: Why | None = None
    """What failed, when the look itself failed."""
    confirmed: AwareDatetime | None = None
    """When a look that deletes last found the admission policy in force (``guarded``);
    None once one did not. A look that does not check it keeps the last one's."""
