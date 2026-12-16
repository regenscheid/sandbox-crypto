# SPDX-License-Identifier: MIT
"""Who a browser session is (D104): the operator's login link, or a user Authentik admitted.

The guard (app.py) sets each API request's ``Identity``. A session opened with the login
link that ``serve`` prints is the operator's: it is named ``user``, the workspace's one
user as the records have always named it, and it is an admin. A session opened from
Authentik's forward-auth token (forward_auth.py) is named by the token's username, carries
the token's ``sub``, and is an admin when the configured admin group is in the token's
groups, or when no admin group is configured. A username is for display; wherever the
workspace compares users (a logout ends every session of its user, and opening a session
past the limit ends the oldest of that user's own first), it compares ``sub``, which
Authentik keeps whatever the username becomes.

The admin-only actions call ``require_admin``: accepting or editing an MCP service's
classification and re-accepting its tool list after drift (CL-3, CL-4), drafting one from
a reported listing's hints, a project-scope grant, clearing a hold, resolving a recovery,
deciding a resource extension and changing the agents' model settings. Each is logged
with the user's name, and so is each answer to a permission request and each revoked
grant (``log_action``). Turning a configured MCP
service back on is admin-only too; the connector settings refuse it in the transaction
that writes them (``widen``), so that no change between a check and the write slips by.

Every change of the managed connectors and skills (managed.py, docs/specs/managed-
connectors-and-skills.md, MC-42) calls ``require_managed_admin``, which is stricter: a
server, a connector project, an assignment, a skill source, a fetch, a pin or an unpin, a
detach and an undo are an admin's, and without an admin group they are the operator's
login link's alone, refused to every user Authentik admits (D104 as amended for MC-42), so
that without one no such user changes the deployment's managed servers, connector
projects, assignments, sources or pins. The other admin-only actions stay every user's
without an admin group, as D104 has always had it: accepting or drafting a server's
classification among them, which decides what a project's runs are offered of a server
already assigned to it. A server's credential is set and withdrawn through the app only
with an admin group, the login link included
(``managed_credentials.require_credential_admin``).

Where a write records an ``Author``, it is the session's (``author``): the operator's is
``USER``, as before, and an Authentik user's is ``authentik:<username>``, so that no
Authentik user, whatever their name, is recorded as the operator. Chat messages, plan
edits and a Resume's reasoning effort record it too, as their author or operator; the
agents still read each of them as the workspace's one user's. Each answer to a
permission request, and each revoked grant, reaches the worker with its user
(``answered_by``): the name, and the ``sub`` for an Authentik login (protocol 21).

``GET /api/v0/me`` answers the request's identity, for the page to show the name and to
disable what the user may not do, saying why.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Final, Literal

from aiohttp import web

from sandbox_science.contracts import Contract, ErrorKind
from sandbox_science.contracts.permission_requests import AnsweredBy
from sandbox_science.orchestrator.documents import USER, Author
from sandbox_science.orchestrator.projects import ProjectError

from .forward_auth import AUTHOR

_log = logging.getLogger(__name__)

Login = Literal["token", "forward"]


@dataclass(frozen=True)
class Identity:
    user: str
    login: Login
    admin: bool
    expires: float | None = None
    """For a forward-auth session, when its token expires (seconds since the epoch)."""
    token: bytes = b""
    """For a forward-auth session, the SHA-256 of the token that opened it."""
    sub: str = ""
    """For a forward-auth session, the token's ``sub``: who the user is, whatever their
    username; empty for the operator's login link."""


OPERATOR: Final = Identity(user=USER.user or "user", login="token", admin=True)
"""The login link's session: the operator's own login."""
FORWARD_AUTHOR: Final = AUTHOR
"""Prefixes an Authentik user's name as a record's author; the operator's is ``user``. A
session is opened only for a username the records can name so (forward_auth.py)."""
IDENTITY: Final = web.RequestKey("workspace_identity", Identity)
ADMIN_GROUP: Final = web.AppKey("workspace_admin_group", str)
"""The Authentik group the admin-only actions need; absent, every user is an admin."""


class Viewer(Contract):
    """``GET /api/v0/me``: who this session is, and what it may do."""

    user: str
    login: Login
    """``token`` for the login link, ``forward`` for a login through Authentik."""
    admin: bool
    admin_group: str | None
    """The Authentik group the admin-only actions need; null when none is configured."""


def identity(request: web.Request) -> Identity:
    """The request's identity, which the guard set; a request without one is refused."""
    found = request.get(IDENTITY)
    if found is None:
        raise ProjectError(ErrorKind.POLICY_DENIED, "not logged in")
    return found


def author(request: web.Request) -> Author:
    """The request's user as a record's author: the operator's login is ``USER``, an
    Authentik user ``authentik:<username>``, never the operator whatever the name."""
    found = identity(request)
    if found.login == "token":
        return USER
    return Author(kind="user", user=FORWARD_AUTHOR + found.user)


def answered_by(request: web.Request) -> AnsweredBy:
    """The request's user as an answer to a permission request names them: the author's
    name, with the ``sub`` of an Authentik login."""
    found = identity(request)
    return AnsweredBy(user=operator(request), sub=found.sub or None)


def operator(request: web.Request) -> str:
    """The request's user, as the records that name an operator by text name it."""
    return author(request).user or "user"


def require_admin(request: web.Request, action: str) -> None:
    """Refuse ``action`` (403) unless the request's user is an admin, and log who did it."""
    found = identity(request)
    if not found.admin:
        group = request.app.get(ADMIN_GROUP, "")
        _log.warning("refused %s to %s: not in the admin group", action, found.user)
        raise ProjectError(
            ErrorKind.POLICY_DENIED,
            f"{action} is for the workspace's admins: members of the Authentik group {group}",
        )
    _log.info("admin action: %s by %s (%s login)", action, found.user, found.login)


def require_managed_admin(request: web.Request, action: str) -> None:
    """Refuse ``action``, a change of the managed connectors and skills (MC-42), unless
    the request's user is an admin and, while no admin group is configured, unless it is
    the operator's login link. A session Authentik's token opened is ``forward`` from the
    moment it opens (app.py), never the login link's, whatever the request says; without
    an admin group it would make every user Authentik admits an admin (D104)."""
    found = identity(request)
    if found.login != "token" and not request.app.get(ADMIN_GROUP):
        _log.warning("refused %s to %s: no admin group is configured", action, found.user)
        raise ProjectError(
            ErrorKind.POLICY_DENIED,
            f"{action} through the app needs an admin group, which this workspace has not: "
            "without one every user Authentik admits would be an admin (D104). The operator "
            "names one ([ingress.forward_auth] admin_group, or serve's "
            "--forward-auth-admin-group), or makes the change with the CLI or the login link",
        )
    require_admin(request, action)


def log_action(request: web.Request, action: str) -> None:
    """Log ``action``, which the request's user took, with their name, as ``require_admin``
    logs an admin's."""
    found = identity(request)
    _log.info("user action: %s by %s (%s login)", action, found.user, found.login)


async def me(request: web.Request) -> web.Response:
    found = identity(request)
    group = request.app.get(ADMIN_GROUP)
    viewer = Viewer(user=found.user, login=found.login, admin=found.admin, admin_group=group)
    return web.json_response(viewer.model_dump(mode="json"), headers={"Cache-Control": "no-store"})
