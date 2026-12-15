# SPDX-License-Identifier: MIT
"""The helper policy (docs/specs/managed-connectors-and-skills.md, MC-35): the hosts the
runtime manager's helper sandboxes may reach, which only the operator widens.

It is a project policy file that denies by default and has two sets of rules for exact
hosts, and nothing else: ``operation: git`` with ``git_service: upload-pack`` for the
skill sources a fetch sandbox reads (MC-36), and ``operation: http`` with ``GET`` and
``POST`` for the OAuth endpoints an auth sandbox calls (MC-52). The operator stores it with
``sandbox-science-worker policy add --helpers``, under the project ``HELPERS`` of the
worker's policy store, and each helper sandbox is bound to it and compiled from it with
only its own kind's rules for the host its job needs.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from .decision import Action
from .errors import PolicyLoadError
from .hosts import HostKind
from .loader import LoadedPolicy
from .model import Credentials, Data, GitRule, Mcp, Packages, SharedData

HELPERS: Final = "ss-helpers"
"""The project of the worker's policy store the helper policy is granted to, and which
labels each helper sandbox: ``policy add`` grants to it only with ``--helpers``, after
checking the file is a helper policy."""
_PORTS: Final = ((), (443,))


@dataclass(frozen=True)
class HelperHosts:
    """The hosts each kind of helper sandbox may reach."""

    sources: frozenset[str]
    """Git hosts a fetch sandbox reads skill sources from (upload-pack only)."""
    auth: frozenset[str]
    """HTTPS hosts an auth sandbox calls (``GET`` and ``POST``)."""


def helper_hosts(loaded: LoadedPolicy) -> HelperHosts:
    """The helper policy's hosts, once it is one. Raises PolicyLoadError naming the first
    thing that makes it another kind of policy: a default other than deny, a rule that is
    not an allow of exact hosts on port 443 of either kind, or anything besides its rules,
    such as packages, MCP servers, credentials or data."""
    policy = loaded.policy
    where = f"{loaded.source or 'the policy'} is not a helper policy"
    if policy.defaults.action is not Action.DENY:
        raise PolicyLoadError(f"{where}: its defaults.action is not deny")
    others = {
        "packages": policy.packages != Packages(),
        "monitors": bool(policy.monitors),
        "mcp": policy.mcp != Mcp(),
        "credentials": policy.credentials != Credentials(),
        "shared_data": policy.shared_data != SharedData(),
        "data": policy.data != Data(),
    }
    if named := [key for key, given in others.items() if given]:
        raise PolicyLoadError(f"{where}: it has {', '.join(named)}")
    sources: set[str] = set()
    auth: set[str] = set()
    for rule in policy.network.rules:
        match = rule.match
        exact = all(host.kind is HostKind.EXACT for host in match.hosts)
        if rule.action is not Action.ALLOW or not exact or match.ports not in _PORTS:
            raise PolicyLoadError(f"{where}: rule {rule.name} is not an allow of exact hosts")
        if isinstance(rule, GitRule):
            if rule.match.git_service != "upload-pack":
                raise PolicyLoadError(f"{where}: git rule {rule.name} is not for upload-pack")
            sources.update(host.value for host in match.hosts)
        else:
            if not rule.match.methods or not set(rule.match.methods) <= {"GET", "POST"}:
                raise PolicyLoadError(f"{where}: http rule {rule.name} is not for GET and POST")
            auth.update(host.value for host in match.hosts)
    if both := sorted(sources & auth):
        # A fetch sandbox is bound to the whole helper policy, so a host it may reach for git
        # would admit its GET and POST through the auth rules too: one kind a host.
        raise PolicyLoadError(f"{where}: {', '.join(both)} is a skill source and an auth host")
    return HelperHosts(frozenset(sources), frozenset(auth))
