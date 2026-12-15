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
from urllib.parse import urlsplit, urlunsplit

from . import parts, toml
from .config import LauncherConfig, SkillPackConfig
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
) -> str:
    """The file: each server with its credential headers, the projects it is named for
    (None for every connector project) and its URL; ``about`` and ``index`` as
    ``[mcp_direct]`` gives them, a ``SERVER/BEHIND`` key for a server behind a portal."""
    found: dict[str, object] = {"label": label}
    listed: dict[str, object] = {}
    for name, (headers, _, url) in servers.items():
        behind = sorted(
            {
                key.partition("/")[2]
                for key in (*about, *(index or ()))
                if key.startswith(f"{name}/")
            }
        )
        listed[name] = {
            "url": url,
            "auth": "headers" if headers else "none",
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
        direct.provider, site.skills.packs,
    )  # fmt: skip


async def apply(
    config: LauncherConfig, layout: Layout, supervisor: Supervisor, env: Mapping[str, str]
) -> list[str]:
    """``up``'s apply of the file ``launcher``: what it says when the apply is refused."""
    path = layout.root / f"launcher-{MANAGED_FILE}"
    path.write_text(host_document(config), encoding="utf-8")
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
    return [
        f"error: managed records: the config was not applied as the file launcher: {said[0]}; "
        "the connectors follow the records as they stand, so a connector project the config "
        "names and the records do not gets no connector"
    ]
