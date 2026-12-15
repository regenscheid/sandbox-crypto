# SPDX-License-Identifier: MIT
"""The managed connectors and skills in the workspace (docs/specs/managed-connectors-and-
skills.md, MC-42, MC-46 to MC-48): the deployment's servers, credentials, connector
projects, assignments and skill sources, their fetches, pins and events, for the Settings
page "Connectors & skills" and the projects' Connectors and Skills pages.

Reads are every user's: members see the pages read-only, credential metadata included
(MC-42). ``GET /api/v0/managed`` answers them all at once: each server with its
credential and its assignments, each assignment in its state as control's status gives it
on connector sandboxes (its reason and what approves it, MC-15, MC-16), the deployment's
projects with whether each is a connector project, and each source with its latest
fetches, its fetched revisions and the projects that pin it. ``GET …/events`` pages the
events, newest first, each with whether undo reverses it (MC-44), and ``GET
…/sources/{source}/revisions/{revision}`` one fetched revision's import report.

Every write is an admin's (``require_managed_admin``, D104 as amended for MC-42), refused
403 to anyone else before anything is read or written; without an admin group, it is the
operator's login link's alone, refused to every user Authentik admits, who would all be
admins then. Each is made through the same operations as the CLI's (``ManagedRecords``,
``fetches``, ``pins``), in the workspace's writer, with an ``Actor`` of the way ``app``
that names the session's user, their Authentik ``sub`` and whether they are an admin:
never anything the request's body says. Each names the revision it read (``expected``,
MC-3), so that a stale one is a conflict that changes nothing, and a record a file owns is
refused until it is detached (MC-8); the store checks both, and writes each change, and
each refusal of an admin's, as an event (MC-43). An undo is the store's too, which
refuses the app what the routes refuse it (an adopted provider, the servers behind a
portal, an archive) and a removal that went with another's; one that makes a connector
project or an assignment again needs the project to be one of the deployment's, as the
routes do. A credential's withdrawal needs an admin group, as its setting does
(``managed_credentials``). The guard takes a write only from the server's own origin,
with the session's cookie (app.py).

No answer holds a credential's value or envelope (MC-22): a server's credential shows its
key names, its state, who set it and when, and when it was applied. A body that does not
read is refused naming the fields that do not, never with what they held, nor with a
dictionary's key, which is input too.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import PurePath
from typing import Annotated, Final, Literal, cast
from urllib.parse import urlsplit

from aiohttp import web
from pydantic import BaseModel, Field, JsonValue, StringConstraints, ValidationError

from sandbox_science.contracts import Contract, ErrorKind
from sandbox_science.orchestrator.documents import DocumentError, DocumentStore
from sandbox_science.orchestrator.managed import (
    INTERACTIVE,
    Actor,
    Assignment,
    Event,
    ManagedRecords,
    Project,
    Record,
    Server,
    Source,
    fetches,
    pins,
)
from sandbox_science.orchestrator.managed.credentials import served_key
from sandbox_science.orchestrator.managed.owner import source_host
from sandbox_science.orchestrator.managed.records import KINDS, NAMES, Credential
from sandbox_science.orchestrator.managed.store import UNREADABLE, has_undo, undo_refusal
from sandbox_science.orchestrator.projects import ProjectError, ProjectStore
from sandbox_science.orchestrator.skills import Imported, SkillStore
from sandbox_science.orchestrator.skills.sources import shown_origin

from .context import CONTEXT, json_body
from .identity import ADMIN_GROUP, identity, operator, require_managed_admin
from .managed_credentials import require_credential_admin
from .mcp_metadata import ProjectStatus, StatusRead
from .mcp_services import CONFIGURATION, Configuration
from .requests import document_store, json_response
from .skills import SkillImportView

BASE: Final = "/api/v0/managed"
MAX_BODY: Final = 16 * 1024
"""A managed write's body: a server's or a source's fields, or a revision."""
FETCHES: Final = 5
"""A source's latest fetches the overview shows."""
REVISIONS: Final = 20
"""A source's latest fetched revisions the overview shows, for a pin."""
EVENTS: Final = 50
MAX_EVENTS: Final = 200
NOT_REVOKED: Final = (
    "This is not a revocation (MC-23): a connector sandbox already running may keep the old "
    "value for the connections it opens; revoke it upstream if it must stop working."
)
_SERVER: Final = re.compile(NAMES["server"])
_PROJECT: Final = re.compile(NAMES["project"])
_SOURCE: Final = re.compile(NAMES["source"])
_NUMBER: Final = re.compile(r"[1-9][0-9]{0,17}")
_WAYS: Final = ("app", "cli", "file", "migration", "owner")
_RECORD_FIELDS: Final = frozenset(Server.model_fields) | frozenset(Source.model_fields)
"""The words a body's error may name although the body gave them: a record's fields."""
Scheme = Literal["https", "ssh"]
SCHEMES: Final[tuple[Scheme, ...]] = ("https", "ssh")
"""The origins a host's fetch owner fetches (``managed.owner``): https and SSH."""
SOURCE_SCHEMES: Final = web.AppKey("managed_source_schemes", tuple)
"""The origins this deployment's fetch owner fetches (serve's ``--source-schemes``): a
host's, https and SSH; the runtime manager's fetch sandboxes in Kubernetes, https alone."""


class ManagedMeta(Contract):
    """A record's revision, owner, status and state, as the records alone tell it."""

    revision: int
    owner: str
    """``interactive``, the app's and the CLI's, or ``file:<label>``, read-only to both
    until detached (MC-8)."""
    status: Literal["active", "disabled", "removed"]
    state: str
    detached_from: str | None = None
    changed: str
    applied: str | None = None
    """A file's record: the SHA-256 of the file at its last apply (MC-8)."""


class ManagedApproval(Contract):
    """What approves a server left out, as control's status says it (MC-16): the policy
    entry, the revision it was compared with and the operator's command; or the change for
    the ceiling, the slots and a provider. The operator's to copy and run."""

    entry: dict[str, JsonValue] | None = None
    compared: str | None = None
    command: str | None = None


class ManagedControlState(Contract):
    """A server's state for a project as control's status gives it (CS-20, MC-15)."""

    state: Literal["served", "not_in_policy", "connector_unavailable"]
    reason: str | None = None
    since: datetime | None = None
    approval: ManagedApproval | None = None


class ManagedAssignment(Contract):
    """A server assigned to a connector project."""

    project: str
    meta: ManagedMeta
    control: ManagedControlState | None = None
    """None where control's status does not name it: not read, or not yet registered."""


class ManagedCredential(Contract):
    """A server's credential: its key names and state, never a value (MC-22)."""

    meta: ManagedMeta
    keys: list[str]
    state: str
    set_by: str | None = None
    set_at: str | None = None
    applied_at: str | None = None
    inherited: bool = False
    provider: str | None = None
    provider_revision: str | None = None
    reason: str | None = None
    """Why the registrar has not applied the latest setting; never a value."""
    sealed_to: str | None = None
    """The ID of the sealing key its latest setting was sealed to."""


class ManagedBehind(Contract):
    about: str
    index: bool


class ManagedServer(Contract):
    """A server of the deployment (MC-1, MC-24), with its credential and assignments."""

    name: str
    meta: ManagedMeta
    url: str | None
    host: str | None
    mcp_revision: str
    auth: Literal["headers", "bearer", "oauth", "none"]
    headers: dict[str, str]
    scheme: str | None
    scopes: list[str]
    provider: str
    adopted: bool
    """Whether ``provider`` is the operator's, adopted (MC-50): its credential is set
    with the CLI or a file, never the app."""
    about: str
    index: bool
    behind: dict[str, ManagedBehind]
    credential: ManagedCredential | None
    assignments: list[ManagedAssignment]


class ManagedConnector(Contract):
    connected: bool
    since: datetime | None = None


class ManagedProject(Contract):
    """A project of the deployment, and whether it gets a connector sandbox (MC-27)."""

    project: str
    known: bool
    """Whether it is one of this workspace's projects; a connector project the records name
    that is not, is not served (MC-27)."""
    connector_project: ManagedMeta | None = None
    open_sessions: int = 0
    connector: ManagedConnector | None = None
    """Its connector as control's status says it, on connector sandboxes."""


class ManagedFetch(Contract):
    """A fetch of a source (MC-38): asked, running, awaiting its host, done or failed."""

    fetch: int
    ref: str | None
    state: Literal["asked", "running", "awaiting_source_host", "done", "failed"]
    commit: str | None
    import_id: int | None
    asked_by: str
    asked: str
    changed: str
    detail: dict[str, JsonValue]
    """Its reason, whether it was ``unchanged``, its ``license``, what its commit or tag
    said of a signature (``signed``: recorded, never verified, so no trust signal), the
    files withheld and its pass."""


class ManagedRevision(Contract):
    """A fetched revision of a source: an import, which a project may pin, with where it
    was fetched from."""

    import_id: int
    commit: str | None
    archive_sha256: str | None
    created: str
    skills: int
    license: dict[str, JsonValue] | None = None
    origin: str
    """The git URL (without a credential) or repository path, or the archive's name, as
    the import recorded it."""
    ref: str | None = None
    """The ref it was fetched at; None for the repository's default branch, or an archive."""
    other_origin: bool = False
    """Whether it came from another origin than the source's now: fetched before the
    source's origin changed, or imported under its name from elsewhere."""


class ManagedPin(Contract):
    project: str
    import_id: int
    revision: str
    """The commit, archive digest or snapshot it pins."""
    pinned: int
    """The pin's own revision in the project."""
    owner: str


class ManagedSource(Contract):
    """A skill-pack source (MC-34), its fetches, fetched revisions and pins."""

    name: str
    meta: ManagedMeta
    kind: Literal["git", "archive"]
    origin: str
    host: str | None
    ref: str | None
    path: str | None
    model_pass: bool
    fetches: list[ManagedFetch]
    revisions: list[ManagedRevision]
    pins: list[ManagedPin]


class ManagedOverview(Contract):
    """``GET /api/v0/managed``: the managed records as the pages show them."""

    observed_at: datetime
    admin_group: str | None
    """The Authentik group the writes need; None when every user is an admin (D104)."""
    app_credentials: bool
    """Whether the app sets and withdraws credentials: only with an admin group."""
    sealing_key: bool
    """Whether the deployment has a sealing key to seal a credential to (MC-19)."""
    servers: list[ManagedServer]
    projects: list[ManagedProject]
    sources: list[ManagedSource]
    invalid: list[str]
    """Records that no longer read as their kind (``KIND NAME``): the operator repairs
    them with the CLI."""
    removed: dict[str, dict[str, int]]
    """The removed records' last revisions, by kind and name (MC-3): a record made again
    under a removed one's name names that revision as the one it read."""
    pass_tokens: int = 0
    """The tokens the fetches' import passes took by their estimates, over the fetches kept
    (MC-39): the deployment's managed usage, which belongs to no project."""
    pass_cost: float | None = None
    """What they cost as the gateway reported it, where it did."""
    max: int | None = None
    """The operator's bound on connector projects, from control's status."""
    source_schemes: list[Scheme] = Field(default_factory=lambda: list(SCHEMES))
    """The origins this deployment's fetch owner fetches (MC-35): https and SSH on a host,
    https alone in Kubernetes. A source's host is one of these origins' alone, so that the
    operator is never asked to list a host whose source would never be fetched."""
    status_at: datetime | None = None
    status_unavailable: str | None = None
    """Why control's status, and so the owners' reasons, are not shown."""


class ManagedEvent(Contract):
    """One change, refusal or apply (MC-43), and whether undo reverses it (MC-44)."""

    event: int
    at: str
    actor: str
    way: str
    operation: str
    kind: str | None
    name: str
    before: int
    after: int
    outcome: Literal["done", "refused"]
    detail: dict[str, JsonValue]
    undo: bool


class ManagedEvents(Contract):
    events: list[ManagedEvent]
    next_before: int | None


class ManagedChange(Contract):
    """A record a write made or changed."""

    kind: str
    name: str
    meta: ManagedMeta
    note: str | None = None


class ManagedPinChange(Contract):
    """A pin or an unpin: the revision, and the skills added, removed and changed."""

    project: str
    source: str
    revision: str
    import_id: int
    changes: dict[str, JsonValue] | None = None


Verbed = Callable[..., Awaitable[web.StreamResponse]]
"""A write's handler, which takes its route's verb (``verb=``)."""
Expected = Annotated[int, Field(ge=0)]
Revision = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{12,64}$")]


class ChangeAsk(Contract):
    expected: Expected


class ServerForm(Contract):
    """A server's fields as the app sets them; its adopted provider and the servers behind
    it are the operator's (the CLI's or a file's) and kept as they are."""

    url: str | None = None
    mcp_revision: str = "2025-11-25"
    auth: Literal["headers", "bearer", "oauth", "none"] = "none"
    headers: dict[str, str] = Field(default_factory=dict[str, str], max_length=16)
    scheme: str | None = None
    scopes: list[str] = Field(default_factory=list[str], max_length=32)
    about: str = ""
    index: bool = True


class ServerAsk(Contract):
    expected: Expected
    server: ServerForm


class SourceForm(Contract):
    """A git source as the app adds it; an archive is the CLI's or a file's."""

    git: str
    ref: str | None = None
    path: str | None = None
    model_pass: bool = False


class SourceAsk(Contract):
    expected: Expected
    source: SourceForm


class FetchAsk(Contract):
    ref: str | None = None


class PinAsk(Contract):
    revision: Revision | None = None


class DetachAsk(Contract):
    kind: Literal["server", "credential", "project", "assignment", "source"]
    name: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    expected: Expected


class EmptyAsk(Contract):
    pass


def add_routes(app: web.Application) -> None:
    app.router.add_get(BASE, overview)
    app.router.add_get(BASE + "/events", events)
    app.router.add_get(BASE + "/sources/{source}/revisions/{revision}", revision)
    # Each write's verb is the route's, bound here, never read back from the path.
    writes: list[tuple[str, Verbed, tuple[str, ...]]] = [
        ("/servers/{server}", server_written, ("add", "change")),
        ("/servers/{server}", server_status, ("disable", "restore", "remove")),
        ("/servers/{server}/credential", withdraw_credential, ("withdraw",)),
        ("/projects/{project}", connector_project, ("add", "remove")),
        ("/projects/{project}/servers/{server}", assignment, ("assign", "unassign")),
        ("/projects/{project}/sources/{source}", pin, ("pin", "unpin")),
        ("/sources/{source}", source_written, ("add", "change")),
        ("/sources/{source}", source_removed, ("remove",)),
        ("/sources/{source}", fetch, ("fetch", "cancel")),
        ("", detach, ("detach",)),
        ("/events/{event}", undo, ("undo",)),
    ]
    for path, handler, verbs in writes:
        for verb in verbs:
            app.router.add_post(f"{BASE}{path}/{verb}", functools.partial(handler, verb=verb))


# Reads.


async def overview(request: web.Request) -> web.Response:
    """The managed records as the pages show them, for every user."""
    if request.query:
        raise ProjectError(ErrorKind.INVALID_REQUEST, "the managed records' read takes no query")
    config = request.app.get(CONFIGURATION, Configuration())
    # Control's status names the owners' reasons on connector sandboxes; on the direct
    # path, or without control, the records' own states stand alone.
    read: StatusRead | None = None
    if config.checks is not None and config.project is None:
        read = await config.checks.status()
    context = request.app[CONTEXT]
    group = request.app.get(ADMIN_GROUP)
    schemes = cast(tuple[Scheme, ...], request.app.get(SOURCE_SCHEMES, SCHEMES))
    return await json_response(
        request, lambda: _overview(context.documents, context.projects, read, group, schemes)
    )


async def events(request: web.Request) -> web.Response:
    """The events, newest first, a page at a time, filtered by record, way or actor; each
    with whether the app's undo reverses it now, which needs no actor: any user reads them,
    whatever their name."""
    asked = _events_query(request)

    def view() -> ManagedEvents:
        records = ManagedRecords.of(document_store(request))
        # One more than shown: whether there is a page after this one.
        found = records.events(
            kind=asked.kind,
            name=asked.name,
            way=asked.way,
            actor=asked.actor,
            before=asked.before,
            limit=asked.limit + 1,
        )
        shown, more = found[: asked.limit], len(found) > asked.limit
        current = {(r.kind, r.name): r for r in records.records(removed=True)}
        known = frozenset(request.app[CONTEXT].projects.project_ids())
        return ManagedEvents(
            events=[_event(item, current, known) for item in shown],
            next_before=shown[-1].event if more and shown else None,
        )

    return await json_response(request, view)


async def revision(request: web.Request) -> web.Response:
    """One fetched revision of a source: its import and the import's report (skills,
    changes since the import before it, excluded, broken links, hidden characters, the
    license), the pack's text as text for the page to show."""
    source = _name(request, "source", _SOURCE)
    named = request.match_info["revision"]
    if _NUMBER.fullmatch(named) is None:
        raise ProjectError(ErrorKind.INVALID_REQUEST, "a revision is an import's number")
    wanted = int(named)
    if request.query:
        raise ProjectError(ErrorKind.INVALID_REQUEST, "a revision's read takes no query")

    def view() -> SkillImportView:
        found = [
            item
            for item in SkillStore.of(document_store(request)).imports(source)
            if item.import_id == wanted
        ]
        if not found:
            raise ProjectError(ErrorKind.NOT_FOUND, f"{source} has no fetched revision {wanted}")
        return _import_view(found[0])

    return await json_response(request, view)


# Writes: each an admin's, through the operations the CLI makes them with.


async def server_written(request: web.Request, *, verb: str) -> web.Response:
    """Add a server, assigned to no project (MC-30), or change one's fields."""
    require_managed_admin(request, f"{verb} of a managed server")
    name = _name(request, "server", _SERVER)
    asked = await _body(request, ServerAsk, "server")
    actor = _actor(request)

    def write(records: ManagedRecords) -> Record:
        kept: dict[str, object] = {}
        if verb == "change":
            # The operator's fields, which the app neither sets nor drops (MC-50).
            current = records.record("server", name).body
            if isinstance(current, Server):
                kept = {"provider": current.provider, "behind": current.behind}
        form = asked.server
        body = _model(
            Server,
            {
                "url": form.url or None,
                "revision": form.mcp_revision,
                "auth": form.auth,
                "headers": form.headers,
                "scheme": form.scheme or None,
                "scopes": form.scopes,
                "about": form.about,
                "index": form.index,
                **kept,
            },
            "server",
        )
        if verb == "add":
            return records.add(actor, "server", name, body, expected=asked.expected)
        return records.change(actor, "server", name, body, expected=asked.expected)

    return await _written(request, write)


async def server_status(request: web.Request, *, verb: str) -> web.Response:
    """Disable a server (unassigned from every project, its records kept, MC-45), restore
    it, or remove it with its assignments and credential."""
    require_managed_admin(request, f"{verb} of a managed server")
    name = _name(request, "server", _SERVER)
    asked = await _body(request, ChangeAsk, verb)
    actor = _actor(request)

    def write(records: ManagedRecords) -> Record:
        if verb == "disable":
            return records.disable(actor, name, expected=asked.expected)
        if verb == "restore":
            return records.restore(actor, name, expected=asked.expected)
        return records.remove(actor, "server", name, expected=asked.expected)

    note = f"{NOT_REVOKED} Its policy entries are the operator's to remove."
    return await _written(request, write, note if verb == "remove" else None)


async def withdraw_credential(request: web.Request, *, verb: str) -> web.Response:
    """Withdraw a server's credential: its envelope pending is cleared and its provider of
    the registrar's deleted once no connector attaches it (MC-45). Needs an admin group, as
    setting one does."""
    require_credential_admin(request, "withdrawing a server's credential")
    name = _name(request, "server", _SERVER)
    asked = await _body(request, ChangeAsk, "withdrawal")
    actor = _actor(request)
    return await _written(
        request,
        lambda records: records.remove(actor, "credential", name, expected=asked.expected),
        NOT_REVOKED,
    )


async def connector_project(request: web.Request, *, verb: str) -> web.Response:
    """Make a project of the deployment a connector project (MC-14, MC-27), or stop it."""
    require_managed_admin(request, f"{verb} of a connector project")
    project = _name(request, "project", _PROJECT)
    asked = await _body(request, ChangeAsk, "connector project")
    actor = _actor(request)

    def write(records: ManagedRecords) -> Record:
        if verb == "add":
            return records.add(actor, "project", project, Project(), expected=asked.expected)
        return records.remove(actor, "project", project, expected=asked.expected)

    # A connector project is one of the deployment's (MC-27); one the records name that is
    # not may still be stopped.
    return await _written(request, write, known=project if verb == "add" else None)


async def assignment(request: web.Request, *, verb: str) -> web.Response:
    """Assign a server to a connector project, or unassign it: each names its project
    (MC-30)."""
    require_managed_admin(request, f"{verb} of a managed server")
    project = _name(request, "project", _PROJECT)
    server = _name(request, "server", _SERVER)
    asked = await _body(request, ChangeAsk, verb)
    actor = _actor(request)
    name = f"{project}/{server}"

    def write(records: ManagedRecords) -> Record:
        if verb == "assign":
            return records.add(actor, "assignment", name, Assignment(), expected=asked.expected)
        return records.remove(actor, "assignment", name, expected=asked.expected)

    return await _written(request, write, known=project if verb == "assign" else None)


async def source_written(request: web.Request, *, verb: str) -> web.Response:
    """Add a git source, pinned in no project (MC-30), or change one's fields."""
    require_managed_admin(request, f"{verb} of a skill source")
    name = _name(request, "source", _SOURCE)
    asked = await _body(request, SourceAsk, "source")
    actor = _actor(request)
    form = asked.source
    body = _model(
        Source,
        {
            "kind": "git",
            "origin": form.git,
            "ref": form.ref or None,
            "path": form.path or None,
            "model_pass": form.model_pass,
        },
        "source",
    )

    def write(records: ManagedRecords) -> Record:
        if verb == "add":
            return records.add(actor, "source", name, body, expected=asked.expected)
        return records.change(actor, "source", name, body, expected=asked.expected)

    return await _written(request, write)


async def source_removed(request: web.Request, *, verb: str) -> web.Response:
    """Remove a source: refused while a project pins it; its imports are kept (MC-45)."""
    require_managed_admin(request, "removal of a skill source")
    name = _name(request, "source", _SOURCE)
    asked = await _body(request, ChangeAsk, "removal")
    actor = _actor(request)
    return await _written(
        request, lambda records: records.remove(actor, "source", name, expected=asked.expected)
    )


async def fetch(request: web.Request, *, verb: str) -> web.Response:
    """Ask a fetch of a git source at its ref or another (MC-38), or cancel its open one."""
    require_managed_admin(
        request, "a fetch of a skill source" if verb == "fetch" else "a fetch's cancel"
    )
    name = _name(request, "source", _SOURCE)
    actor = _actor(request)
    ref = (await _body(request, FetchAsk, "fetch")).ref if verb == "fetch" else None
    if verb == "cancel":
        await _body(request, EmptyAsk, "cancel")

    def view() -> ManagedFetch:
        records = ManagedRecords.of(document_store(request, access="write"))
        if verb == "fetch":
            return _fetch(fetches.ask(records, actor, name, ref or None))
        return _fetch(fetches.cancel(records, actor, name))

    return await json_response(request, view)


async def pin(request: web.Request, *, verb: str) -> web.Response:
    """Pin a fetched revision of a source in a project, by default its latest, or unpin
    the source there, for runs started afterwards (MC-41)."""
    require_managed_admin(request, f"{'a pin' if verb == 'pin' else 'an unpin'} of a skill source")
    project = _name(request, "project", _PROJECT)
    source = _name(request, "source", _SOURCE)
    if verb == "pin":
        wanted = (await _body(request, PinAsk, "pin")).revision
    else:
        await _body(request, EmptyAsk, "unpin")
        wanted = None
    actor = _actor(request)

    def view() -> ManagedPinChange:
        records = ManagedRecords.of(document_store(request, access="write"))
        if verb == "pin":
            made = pins.pin(records, actor, project, source, wanted)
        else:
            made = pins.unpin(records, actor, project, source)
        imported = made.pinned
        changes = cast(dict[str, JsonValue] | None, made.changes)
        return ManagedPinChange(
            project=made.project,
            source=made.source,
            revision=imported.commit or imported.archive_sha256 or imported.snapshot,
            import_id=imported.import_id,
            changes=changes,
        )

    # A pin is in a project of the deployment's; an unpin may clean up any.
    return await json_response(request, view, project=project if verb == "pin" else None)


async def detach(request: web.Request, *, verb: str) -> web.Response:
    """Make a file's record interactive (MC-8): logged, and the file's later applies leave
    it alone, so that the app and the CLI may change it."""
    require_managed_admin(request, "detaching a file's record")
    asked = await _body(request, DetachAsk, "detach")
    # As a path's name: one no record could have is refused before anything is read.
    if re.fullmatch(NAMES[asked.kind], asked.name) is None or (
        asked.kind == "source" and asked.name == "builtin"
    ):
        raise ProjectError(ErrorKind.INVALID_REQUEST, f"that cannot name a {asked.kind}")
    actor = _actor(request)
    return await _written(
        request,
        lambda records: records.detach(actor, asked.kind, asked.name, expected=asked.expected),
    )


async def undo(request: web.Request, *, verb: str) -> web.Response:
    """The inverse of a record's latest change, as a new change (MC-44): the store's, which
    refuses the app what its routes refuse it. One that makes a connector project or an
    assignment again needs the project to be one of the deployment's, as the routes that
    make them do (MC-27)."""
    require_managed_admin(request, "an undo of a managed change")
    named = request.match_info["event"]
    if _NUMBER.fullmatch(named) is None:
        raise ProjectError(ErrorKind.INVALID_REQUEST, "an event is a number")
    event = int(named)
    await _body(request, EmptyAsk, "undo")
    actor = _actor(request)
    projects = request.app[CONTEXT].projects

    def write(records: ManagedRecords) -> Record:
        found = records.event(event)  # an event never changes: what it names stays so
        project = _remade(found) if found is not None else None
        if project is not None:
            projects.get(project)  # not found, for a project the deployment has not
        return records.undo(actor, event)

    return await _written(request, write)


# The parts.


def _actor(request: web.Request) -> Actor:
    """Who makes the change: the session's user, as the guard found it, never the body."""
    found = identity(request)
    return Actor(way="app", name=operator(request), sub=found.sub or None, admin=found.admin)


def _name(request: web.Request, part: str, pattern: re.Pattern[str]) -> str:
    """The path's ``part``, as its kind names it: refused before any record is read, so
    that a name no record could have makes no event."""
    value = request.match_info[part]
    if pattern.fullmatch(value) is None or (part == "source" and value == "builtin"):
        raise ProjectError(ErrorKind.INVALID_REQUEST, f"that cannot name a {part}")
    return value


async def _body[T: BaseModel](request: web.Request, model: type[T], what: str) -> T:
    """The write's body as ``model``; one that does not read is refused, naming the fields
    and what is wrong with them, never what they held."""
    raw = await json_body(request, f"managed {what}", limit=MAX_BODY)
    return _model(model, raw, what)


def _model[T: BaseModel](model: type[T], raw: object, what: str) -> T:
    try:
        return model.model_validate(raw)
    except ValidationError as error:
        problems = "; ".join(
            dict.fromkeys(
                f"{_field(model, item['loc'])}: {item['msg']}"
                for item in error.errors(include_input=False, include_url=False)
            )
        )
        raise ProjectError(
            ErrorKind.INVALID_REQUEST, f"invalid {what}: {problems}"[:2000]
        ) from None


def _field(model: type[BaseModel], where: tuple[int | str, ...]) -> str:
    """The fields an error's location names, as far as they are ``model``'s: never a
    dictionary's key, such as a header's name, nor a field the body made up, both of which
    are input that a value pasted into the wrong field would be said again with, nor a
    list's index. A made-up field that is one of a record's own, such as a server's
    ``provider``, which the app does not set, is named: it is a word of the records'."""
    named: list[str] = []
    found: type[BaseModel] | None = model
    for part in where:
        if found is None or not isinstance(part, str):
            break
        fields = found.model_fields
        if part not in fields:
            if part in _RECORD_FIELDS:
                named.append(part)
            break
        named.append(part)
        annotation = fields[part].annotation
        found = (
            annotation
            if isinstance(annotation, type) and issubclass(annotation, BaseModel)
            else None
        )
    return ".".join(named) or "body"


async def _written(
    request: web.Request,
    write: Callable[[ManagedRecords], Record],
    note: str | None = None,
    *,
    known: str | None = None,
) -> web.Response:
    """Make a change in the workspace's writer and answer the record it made; ``known``, a
    project the change needs to be one of the deployment's (MC-27), else not found."""

    def view() -> ManagedChange:
        records = ManagedRecords.of(document_store(request, access="write"))
        made = write(records)
        return ManagedChange(kind=made.kind, name=made.name, meta=_meta(made, {}), note=note)

    return await json_response(request, view, project=known)


@dataclass(frozen=True)
class _EventsQuery:
    kind: str | None
    name: str | None
    way: str | None
    actor: str | None
    before: int | None
    limit: int


def _events_query(request: web.Request) -> _EventsQuery:
    """The events' filters, each checked: the record's kind and name, the way, the actor
    as it is shown (``cli:andy``, ``authentik:alice``), a page before an event."""
    allowed = {"kind", "name", "way", "actor", "before", "limit"}
    query = request.query
    if set(query) - allowed or any(len(query.getall(key)) > 1 for key in query):
        raise ProjectError(ErrorKind.INVALID_REQUEST, f"the events take only {sorted(allowed)}")
    kind = query.get("kind") or None
    way = query.get("way") or None
    name = query.get("name") or None
    actor = query.get("actor") or None
    if kind is not None and kind not in KINDS:
        raise ProjectError(ErrorKind.INVALID_REQUEST, "kind is a managed record's kind")
    if way is not None and way not in _WAYS:
        raise ProjectError(ErrorKind.INVALID_REQUEST, f"way is one of {', '.join(_WAYS)}")
    for value in (name, actor):
        if value is not None and (len(value) > 200 or not value.isprintable()):
            raise ProjectError(ErrorKind.INVALID_REQUEST, "a name or an actor is a short line")
    try:
        before = int(query["before"]) if query.get("before") else None
        limit = int(query.get("limit") or EVENTS)
    except ValueError:
        raise ProjectError(ErrorKind.INVALID_REQUEST, "before and limit are numbers") from None
    if not 1 <= limit <= MAX_EVENTS or (before is not None and before < 1):
        raise ProjectError(ErrorKind.INVALID_REQUEST, f"limit is 1 to {MAX_EVENTS}")
    return _EventsQuery(kind, name, way, actor, before, limit)


def _event(
    item: Event, current: dict[tuple[str, str], Record], known: frozenset[str]
) -> ManagedEvent:
    """An event as the activity shows it, with whether the app's undo reverses it now: the
    record's latest change, which has an inverse, of a record the app may change, which the
    store's undo would not refuse the app (``undo_refusal``), and which makes no connector
    project or assignment again in a project the deployment has not."""
    record = current.get((item.kind, item.name)) if item.kind is not None else None
    remade = _remade(item)
    reversible = (
        item.outcome == "done"
        and has_undo(item.operation, item.kind)
        and record is not None
        and record.revision == item.after
        and record.owner == INTERACTIVE
        and record.state != UNREADABLE
        and undo_refusal("app", item.operation, item.kind, item.detail, record) is None
        and (remade is None or remade in known)
    )
    return ManagedEvent(
        event=item.event,
        at=item.at,
        actor=item.actor.shown,
        way=item.actor.way,
        operation=item.operation,
        kind=item.kind,
        name=item.name,
        before=item.before,
        after=item.after,
        outcome=item.outcome,
        detail=cast(dict[str, JsonValue], item.detail),
        undo=reversible,
    )


def _remade(found: Event) -> str | None:
    """The project an undo of ``found`` makes a connector project, or assigns a server in,
    again (the inverse of either's removal); None for any other."""
    if found.operation != "remove" or found.kind not in ("project", "assignment"):
        return None
    return found.name.partition("/")[0]


def _meta(found: Record, applied: dict[str, str | None]) -> ManagedMeta:
    label = found.owner.removeprefix("file:") if found.owner.startswith("file:") else None
    return ManagedMeta(
        revision=found.revision,
        owner=found.owner,
        status=found.status,
        state=found.state,
        detached_from=found.detached_from,
        changed=found.changed,
        applied=applied.get(label) if label is not None else None,
    )


def _host(url: str | None) -> str | None:
    """The host of a server's URL."""
    if not url:
        return None
    try:
        return urlsplit(url).hostname
    except ValueError:
        return None


def _overview(
    documents: DocumentStore,
    projects: ProjectStore,
    read: StatusRead | None,
    group: str | None,
    schemes: tuple[Scheme, ...] = SCHEMES,
) -> ManagedOverview:
    records = ManagedRecords.of(documents)
    every = records.records(removed=True)
    removed: dict[str, dict[str, int]] = {}
    for item in every:
        if item.status == "removed":
            removed.setdefault(item.kind, {})[item.name] = item.revision
    found = [item for item in every if item.status != "removed"]
    invalid = [f"{item.kind} {item.name}" for item in found if item.state == UNREADABLE]
    sound = [item for item in found if item.state != UNREADABLE]
    labels = sorted({item.owner[5:] for item in sound if item.owner.startswith("file:")})
    applied = {label: records.applied(label) for label in labels}
    status = read.status if read is not None else None
    states: Mapping[str, ProjectStatus] = status.projects if status is not None else {}
    credentials = {
        item.name: item
        for item in sound
        if item.kind == "credential" and isinstance(item.body, Credential)
    }
    assigned: dict[str, list[ManagedAssignment]] = {}
    for item in sound:
        if item.kind != "assignment":
            continue
        project, _, server = item.name.partition("/")
        said = states.get(project)
        shown = said.servers.get(server) if said is not None else None
        control = (
            ManagedControlState(
                state=shown.state,
                reason=shown.reason,
                since=shown.since,
                approval=ManagedApproval.model_validate(shown.approval.model_dump())
                if shown.approval is not None
                else None,
            )
            if shown is not None
            else None
        )
        assigned.setdefault(server, []).append(
            ManagedAssignment(project=project, meta=_meta(item, applied), control=control)
        )
    servers = [
        _server(item, credentials.get(item.name), assigned.get(item.name, []), applied)
        for item in sound
        if item.kind == "server" and isinstance(item.body, Server)
    ]
    connector_projects = {item.name: item for item in sound if item.kind == "project"}
    known = set(projects.project_ids())
    listed: list[ManagedProject] = []
    for project in sorted(known | set(connector_projects)):
        record = connector_projects.get(project)
        said = states.get(project)
        listed.append(
            ManagedProject(
                project=project,
                known=project in known,
                connector_project=_meta(record, applied) if record is not None else None,
                open_sessions=_open_sessions(projects, project) if project in known else 0,
                connector=ManagedConnector(
                    connected=said.connector.connected, since=said.connector.since
                )
                if said is not None
                else None,
            )
        )
    skills = SkillStore.of(documents)
    held: dict[str, list[ManagedPin]] = {}
    for project in sorted(known):
        owners = pins.owners(records, project)
        for made in skills.pins(project):
            imported = made.pinned
            held.setdefault(made.source, []).append(
                ManagedPin(
                    project=project,
                    import_id=imported.import_id,
                    revision=imported.commit or imported.archive_sha256 or imported.snapshot,
                    pinned=made.revision,
                    owner=owners.get(made.source, INTERACTIVE),
                )
            )
    sources = [
        _source(records, skills, item, held.get(item.name, []), applied, schemes)
        for item in sound
        if item.kind == "source" and isinstance(item.body, Source)
    ]
    tokens, cost = fetches.pass_usage(records, limit=1000)
    try:
        served_key(documents)
        sealing = True
    except DocumentError:  # none recorded, or one that cannot be read
        sealing = False
    unavailable = (
        None
        if status is not None
        else read.unavailable
        if read is not None
        else "this workspace is not given control's status"
    )
    return ManagedOverview(
        observed_at=datetime.now(UTC),
        admin_group=group,
        app_credentials=bool(group),
        sealing_key=sealing,
        servers=servers,
        projects=listed,
        sources=sources,
        invalid=invalid,
        removed=removed,
        pass_tokens=tokens,
        pass_cost=cost,
        max=status.max if status is not None else None,
        source_schemes=list(schemes),
        status_at=read.at if read is not None else None,
        status_unavailable=unavailable,
    )


def _open_sessions(projects: ProjectStore, project: str) -> int:
    try:
        found = projects.get(project)
    except ProjectError:
        return 0  # a damaged record: its sessions are not known
    return sum(1 for session in found.sessions.values() if session.closed_at is None)


def _server(
    found: Record,
    credential: Record | None,
    assignments: list[ManagedAssignment],
    applied: dict[str, str | None],
) -> ManagedServer:
    body = cast(Server, found.body)
    held: ManagedCredential | None = None
    if credential is not None and isinstance(credential.body, Credential):
        given = credential.body
        held = ManagedCredential(
            meta=_meta(credential, applied),
            keys=list(given.keys),
            state=given.state,
            set_by=given.set_by,
            set_at=given.set_at,
            applied_at=given.applied_at,
            inherited=given.inherited,
            provider=given.provider,
            provider_revision=given.revision,
            reason=given.reason,
            sealed_to=given.sealed_to,
        )
    return ManagedServer(
        name=found.name,
        meta=_meta(found, applied),
        url=body.url,
        host=_host(body.url),
        mcp_revision=body.revision,
        auth=body.auth,
        headers=dict(body.headers),
        scheme=body.scheme,
        scopes=list(body.scopes),
        provider=body.provider or f"ss-mcp-{found.name}",
        adopted=body.provider is not None,
        about=body.about,
        index=body.index,
        behind={
            name: ManagedBehind(about=said.about, index=said.index)
            for name, said in body.behind.items()
        },
        credential=held,
        assignments=sorted(assignments, key=lambda item: item.project),
    )


def _source(
    records: ManagedRecords,
    skills: SkillStore,
    found: Record,
    held: list[ManagedPin],
    applied: dict[str, str | None],
    schemes: tuple[Scheme, ...],
) -> ManagedSource:
    body = cast(Source, found.body)
    return ManagedSource(
        name=found.name,
        meta=_meta(found, applied),
        kind=body.kind,
        origin=body.origin,
        # The host this deployment's fetch owner fetches from: an origin of its kinds'
        # alone (MC-35).
        host=source_host(body.origin, schemes) if body.kind == "git" else None,
        ref=body.ref,
        path=body.path,
        model_pass=body.model_pass,
        fetches=[_fetch(item) for item in fetches.fetches(records, found.name, limit=FETCHES)],
        revisions=[_revision(item, body) for item in skills.imports(found.name, limit=REVISIONS)],
        pins=held,
    )


def _fetch(found: fetches.Fetch) -> ManagedFetch:
    return ManagedFetch(
        fetch=found.fetch,
        ref=found.ref,
        state=found.state,
        commit=found.commit,
        import_id=found.import_id,
        asked_by=found.actor.shown,
        asked=found.asked,
        changed=found.changed,
        detail=cast(dict[str, JsonValue], found.detail),
    )


def _revision(found: Imported, source: Source) -> ManagedRevision:
    named = found.report.get("license")
    skills = found.report.get("skills")
    return ManagedRevision(
        import_id=found.import_id,
        commit=found.commit,
        archive_sha256=found.archive_sha256,
        created=found.created,
        skills=len(cast(list[object], skills)) if isinstance(skills, list) else 0,
        license=cast(dict[str, JsonValue], named) if isinstance(named, dict) else None,
        origin=found.origin,
        ref=found.ref,
        other_origin=not _from_origin(found, source),
    )


def _from_origin(found: Imported, source: Source) -> bool:
    """Whether an import came from ``source``'s origin as it is now, as the import records
    one: a git URL without a credential (``shown_origin``), and an archive by its name. A
    repository's local path is compared as written."""
    if found.kind != source.kind:
        return False
    if source.kind == "archive":
        return found.origin == PurePath(source.origin).name
    return found.origin in (source.origin, shown_origin(source.origin))


def _import_view(found: Imported) -> SkillImportView:
    return SkillImportView(
        import_id=found.import_id,
        source=found.source,
        kind=found.kind,
        origin=found.origin,
        ref=found.ref,
        commit=found.commit,
        archive_sha256=found.archive_sha256,
        created=found.created,
        report=cast(dict[str, JsonValue], found.report),
    )
