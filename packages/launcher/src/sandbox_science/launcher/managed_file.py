# SPDX-License-Identifier: MIT
"""The deployment's configured MCP servers and skill packs as a managed file
(docs/specs/managed-connectors-and-skills.md, MC-50).

The connector projects, their servers and the packs a configuration names become records
owned by one file: ``launcher`` on a host, which ``up`` applies through ``sandbox-science-harness
managed apply``, and ``site`` in Kubernetes, which the site generator writes into control's
Secret and control applies at each start. The servers keep the configuration's provider,
adopted, and their credential is ``external``: the operator's file or Secret registers it.
Control and the owners of connector sandboxes follow the records (lane M2), so a refused
apply leaves the deployment's connectors as the records were; it is said and the
deployment starts all the same.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit, urlunsplit

from pydantic import TypeAdapter, ValidationError

from sandbox_science.contracts.managed_connectors import (
    ConnectorServer,
    ProviderName,
    ServerName,
)
from sandbox_science.policy import load_policy
from sandbox_science.policy.errors import PolicyLoadError
from sandbox_science.policy.model import BearerAuth

from . import parts, toml
from .config import LauncherConfig, LauncherError, SkillPackConfig
from .kubernetes_config import MANAGED_FILE, BundleConfig
from .kubernetes_site_config import Site
from .state import Layout
from .supervise import Supervisor


def document(
    label: str,
    servers: Mapping[str, tuple[Mapping[str, str], tuple[str, ...] | None, str | None]],
    projects: tuple[str, ...],
    about: Mapping[str, str],
    index: tuple[str, ...] | None,
    provider: str | None,
    packs: Mapping[str, SkillPackConfig],
    bearer: frozenset[str] = frozenset(),
) -> str:
    """The file: each server with its credential headers, the projects it is named for
    (None for every connector project) and its URL; ``about`` and ``index`` as
    ``[mcp_direct]`` gives them, a ``SERVER/BEHIND`` key for a server behind a portal. A
    server of ``bearer``, whose policy sends its credential as a bearer token, is a
    ``bearer`` record with its one header. Raises LauncherError, naming the server and the
    rule, for one the managed records could not take, so that the file is never made to be
    refused at control's start."""
    found: dict[str, object] = {"label": label}
    listed: dict[str, object] = {}
    for name, (headers, _, url) in servers.items():
        _check(name, headers, provider if headers else None, about, index)
        behind = sorted(
            {
                key.partition("/")[2]
                for key in (*about, *(index or ()))
                if key.startswith(f"{name}/")
            }
        )
        auth = "headers" if headers else "none"
        listed[name] = {
            "url": url,
            "auth": "bearer" if name in bearer and len(headers) == 1 else auth,
            "headers": dict(headers) if headers else None,
            "credential": "external" if headers else None,
            "provider": provider if headers else None,
            "about": about.get(name, ""),
            "index": index is None or name in index,
            "behind": {
                server: {
                    "about": about.get(f"{name}/{server}", ""),
                    "index": index is None or f"{name}/{server}" in index,
                }
                for server in behind
            }
            or None,
        }
    found["servers"] = listed
    found["projects"] = {
        project: {
            "servers": [
                name for name, (_, named, _) in servers.items() if named is None or project in named
            ]
        }
        for project in projects
    }
    found["sources"] = {
        name: {
            "git": _shown_origin(pack.git) if pack.git is not None else None,
            "archive": str(pack.archive) if pack.archive is not None else None,
            "ref": pack.ref,
            "path": pack.path,
        }
        for name, pack in packs.items()
    }
    return toml.dumps(found)


def _check(
    name: str,
    headers: Mapping[str, str],
    provider: str | None,
    about: Mapping[str, str],
    index: tuple[str, ...] | None,
) -> None:
    """Whether the server's name, headers, provider and the servers behind it are ones the
    managed records take (``contracts.managed_connectors``); a LauncherError naming the
    first rule it breaks otherwise."""
    rules = (
        (_SERVER.validate_python, name, "a server's name: a-z, 0-9 and '-', at most 56"),
        (_SERVER_OF.validate_python, {"headers": dict(headers), "provider": provider},
         "credential headers of A-Z, a-z, 0-9 and '-', none twice in any case, each with a "
         "provider key of A-Z, 0-9 and '_', led by A-Z, and a provider of a-z, 0-9 and '-', "
         "never ss-mcp-…, the registrar's own"),
    )  # fmt: skip
    behind = {
        key.partition("/")[2] for key in (*about, *(index or ())) if key.startswith(f"{name}/")
    }
    for check, value, rule in rules:
        try:
            check(value)
        except ValidationError:
            raise LauncherError(f"server {name} cannot be a managed record: {rule}") from None
    for server in behind:
        try:
            _PROVIDER.validate_python(server)
        except ValidationError:
            raise LauncherError(
                f"{name}/{server} cannot be a managed record's: a-z, 0-9 and '-'"
            ) from None


_SERVER: Final = TypeAdapter(ServerName)
_PROVIDER: Final = TypeAdapter(ProviderName)
_SERVER_OF: Final = TypeAdapter(ConnectorServer)


def bearer_servers(policy: Path) -> frozenset[str]:
    """The servers ``policy`` sends a bearer token to, which the file makes ``bearer``
    records, so that an approval proposes adding the bearer entry's ``key`` rather than
    changing its mode; none when the policy cannot be read, whose load says why."""
    try:
        loaded = load_policy(policy)
    except (OSError, PolicyLoadError):
        return frozenset()
    servers = loaded.policy.mcp.servers
    return frozenset(
        name for name, server in servers.items() if isinstance(server.auth, BearerAuth)
    )


def _shown_origin(origin: str) -> str:
    """``origin`` as a skill import records it (``orchestrator.skills.sources``), for no
    record holds a credential: a URL without its password, and without its user name
    unless it is an SSH login. Git still finds the user's credentials as it does now."""
    parts = urlsplit(origin)
    if not parts.scheme or "@" not in parts.netloc:
        return origin
    host = parts.netloc.rpartition("@")[2]
    user = parts.username if parts.scheme == "ssh" and parts.password is None else None
    return urlunsplit(parts._replace(netloc=f"{user}@{host}" if user else host))


def host_document(config: LauncherConfig) -> str:
    """The host config's ``[mcp_direct]`` and ``[skills.packs]`` as the file ``launcher``.
    Its one provider, when it names one, is the servers'; with several, the policy's
    headers say which, and the records name none."""
    direct = config.mcp_direct
    servers = (
        {
            name: (server.credentials, server.projects, server.url)
            for name, server in direct.servers.items()
        }
        if direct is not None
        else {}
    )
    provider = direct.providers[0] if direct is not None and len(direct.providers) == 1 else None
    return document(
        "launcher",
        servers,
        config.connector_projects(),
        direct.about if direct is not None else {},
        direct.index if direct is not None else None,
        provider,
        config.skills.packs,
        bearer_servers(Path(config.worker.policy)),
    )


def site_document(site: Site, bundle: BundleConfig) -> str:
    """The site's ``[mcp_direct]`` with ``[connectors]``, and its ``[skills.packs]``, as the
    file ``site``: its one provider is every server's."""
    direct = bundle.mcp_direct
    assert direct is not None  # noqa: S101 - written only with [mcp_direct]
    servers = {
        name: (server.credentials, server.projects, None) for name, server in direct.servers.items()
    }
    return document(
        "site", servers, bundle.connector_projects(), direct.about, direct.index,
        direct.provider, site.skills.packs, bearer_servers(Path(site.worker_policy)),
    )  # fmt: skip


async def apply(
    config: LauncherConfig, layout: Layout, supervisor: Supervisor, env: Mapping[str, str]
) -> list[str]:
    """``up``'s apply of the file ``launcher``: what it says when the apply is refused, or
    when the file is not made, for a server the records could not take."""
    path = layout.root / f"launcher-{MANAGED_FILE}"
    try:
        made = host_document(config)
    except LauncherError as exc:
        return [_refused(str(exc))]
    path.write_text(made, encoding="utf-8")
    path.chmod(0o600)
    argv = [
        str(parts.commands(config) / parts.HARNESS), "managed", "apply", str(path),
        "--state-dir", str(layout.control),
    ]  # fmt: skip
    status, text = await supervisor.outcome(
        "managed apply launcher", argv, layout.control, config.start_timeout, env
    )
    if status == 0:
        return []
    said = text.strip().splitlines()[-1:] or ["no output"]
    return [_refused(said[0])]


def _refused(why: str) -> str:
    return (
        f"error: managed records: the config was not applied as the file launcher: {why}; "
        "the connectors follow the records as they stand, so a connector project the config "
        "names and the records do not gets no connector"
    )
