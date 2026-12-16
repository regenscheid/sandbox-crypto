# SPDX-License-Identifier: MIT
"""The MCP egress of the sandbox that makes a project's connector calls (D98), compiled from
the project policy: each project's connector sandbox on a host (``compile_connector_egress``,
below), and the agent runtime's own on the Kubernetes bundle's direct path.

With the Kubernetes bundle's ``[mcp_direct]`` the agent's connector calls leave from the
runtime's own sandbox, through OpenShell's proxy (D98; the MCP proxy retired on 2026-10-26,
docs/MCP-CONNECTORS.md). Beside its platform services (``compile_orchestrator``), the
sandbox then gets (``compile_agent_mcp``):

- one inspected ``protocol: mcp`` endpoint per configured server, whose native rules allow
  and deny tools by name, bound to its provider's credentials, and admitting only the
  runtime's interpreter;
- the policy middleware, registered under the targets file's name, for those servers'
  hosts, with the project and the caller ``agent-runtime`` in its config: it decides every
  request the native rules admit, holds escalated calls and records each one.

The runtime's client gets, for each server, the tool names that same compiled endpoint
admits (``tool_admission``), so its listings show the model no tool OpenShell refuses by
name. That list only narrows what the model sees: OpenShell enforces the compiled rules
whatever the runtime shows or asks, so a runtime that widened it gains nothing.

A configured server must be one of the project policy's, at the policy's URL, and one the
floor and the pool ceiling let the compiler admit; anything else is refused before a
sandbox is made. Only the configured servers' endpoints are kept.

The fence admits tools by the classification in force for the project when it is
compiled: the project's accepted revision of a server's classification where the policy
store binds one, else the catalog's. The Kubernetes runtime manager compiles it at every
creation of the runtime's sandbox, reading the revisions through the worker
(``runtime_manager.fence``), so a revision accepted while a runtime runs reaches its fence
at the next replacement; the host launcher compiles each connector sandbox's at its
creation from the fence inputs the worker answers, and replaces the sandbox within its
poll when they change (``launcher.connectors``). Until
a fence is compiled again the policy middleware, which reads the binding at every call, is
the authority: a narrowing applies to the next call whatever the fence admits, and a
widening is refused at the stale fence (stricter).
A binding or revision that cannot be read leaves the server's fence on the catalog's, with
a warning; the middleware refuses that server's calls until it can be read.

A project's connector sandbox (docs/specs/connector-sandboxes.md) gets the same egress for
its project (``compile_connector_egress``), from the project's policy revision in force,
except that a server the project cannot have is left out for that project, with a warning,
instead of refusing the start: each project's policy decides which servers it gets.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Final

from sandbox_science.contracts.classifications import RuntimeClassifications
from sandbox_science.contracts.managed_connectors import LISTED, Reason
from sandbox_science.contracts.oauth import ACCESS_KEY
from sandbox_science.policy import LoadedPolicy, PoolCeiling, load_ceiling, load_policy
from sandbox_science.policy.classification import (
    ServerClassification,
    awaiting_classification,
    revision_classification,
)
from sandbox_science.policy.errors import PolicyLoadError
from sandbox_science.policy.evaluate import DEFAULT_FLOOR
from sandbox_science.policy.model import BearerAuth, HeadersAuth, McpAuth, McpServer, OAuthAuth
from sandbox_science.policy.openshell import (
    AgentMcpTarget,
    Compiled,
    Finding,
    MiddlewareSelector,
    NetworkPolicy,
    OpenShellPolicy,
    Severity,
    compile_agent_mcp,
    load_targets,
    tool_admission,
)
from sandbox_science.policy.store import FenceClassifications

from .config import LauncherError, McpDirectServer

CALLER = "agent-runtime"
"""The name the policy middleware's records and permission requests give the runtime."""


@dataclass(frozen=True)
class DirectEgress:
    """The compiled egress: the network policies and middleware to merge into the runtime
    sandbox's policy, and the runtime client's servers (``runtime.json``'s ``mcp``)."""

    project: str
    fragment: OpenShellPolicy
    servers: dict[str, dict[str, Any]]
    findings: tuple[Finding, ...]
    revisions: dict[str, str] = field(default_factory=dict[str, str])
    """The project's accepted classification revision (hex) the fence admits each
    server's tools by; a server not named here is admitted by the catalog's."""
    providers: tuple[str, ...] = ()
    """The providers its endpoints bind credentials to: the only ones a connector sandbox
    attaches (docs/specs/connector-sandboxes.md, CS-6)."""
    left_out: dict[str, Reason] = field(default_factory=dict[str, Reason])
    """Each server a project's connector leaves out, by reason
    (docs/specs/managed-connectors-and-skills.md, MC-15), which its owner registers. One
    awaiting its classification (``LISTED``) is in ``servers`` too: its connector holds it
    for listings only, its endpoint admitting no tool (MC-31)."""

    def runtime(self) -> dict[str, Any]:
        """``runtime.json``'s ``mcp``: the project and each server's URL, credential
        headers and admitted tools."""
        return {"project": self.project, "servers": self.servers}

    def warnings(self) -> list[str]:
        return [
            f"{finding.subject}: {finding.message}"
            for finding in self.findings
            if finding.severity is not Severity.INFO
        ]

    def fence_notes(self) -> list[str]:
        """One line for each configured server saying which classification its fence
        admits tools by: the project's accepted revision, or, when none applies (none is
        bound, the policy names no classification for the server, or the binding or the
        revision failed), the checked-in one, with whether a warning about the server's
        classification came with the compile."""
        notes: list[str] = []
        for server in sorted(self.servers):
            revision = self.revisions.get(server)
            if self.left_out.get(server) == LISTED:
                notes.append(
                    f"{server} awaits the project's accepted classification: its connector "
                    "lists it and admits none of its tools until an admin accepts one"
                )
                continue
            if revision is not None:
                notes.append(
                    f"{server}'s tools are admitted by the project's accepted "
                    f"classification revision {revision[:12]}"
                )
                continue
            subject = f"mcp.servers.{server}.classification"
            warned = any(
                finding.subject == subject and finding.severity is not Severity.INFO
                for finding in self.findings
            )
            notes.append(
                f"{server}'s tools are admitted by the checked-in classification, "
                + ("with a warning above" if warned else "without warnings")
            )
        return notes


def compile_direct(
    *,
    policy: Path,
    ceiling: Path,
    targets: Path,
    project: str,
    servers: Mapping[str, McpDirectServer],
    python: str,
    classifications: FenceClassifications | None = None,
) -> DirectEgress:
    """Compile the runtime sandbox's egress to ``servers`` for ``project``'s ``policy``,
    admitting tools by the project's classification revisions in force
    (``classifications``: the host reads them from the policy store the worker and the
    middleware share, the Kubernetes runtime manager through the worker) where the policy
    names a classification for the server, else by the catalog's."""
    try:
        loaded = load_policy(policy)
    except (OSError, PolicyLoadError) as exc:
        raise LauncherError(f"the direct MCP path cannot read its policy files: {exc}") from None
    pool, middleware = _platform(ceiling, targets)
    return _egress(loaded, pool, middleware, project, servers, python, classifications)


def compile_connector_egress(
    *,
    policy: LoadedPolicy,
    ceiling: Path,
    targets: Path,
    project: str,
    servers: Mapping[str, McpDirectServer],
    python: str,
    classifications: FenceClassifications | None = None,
    providers: Mapping[str, Collection[str]] | None = None,
    attachable: Collection[str] | None = None,
    granted: Mapping[str, Collection[str]] | None = None,
) -> DirectEgress:
    """Compile a project's connector sandbox's MCP egress (docs/specs/connector-sandboxes.md,
    CS-4, CS-22): as the runtime's, from ``policy``, the project's revision in force, but a
    server the project's policy does not declare, names at another URL or binds to a
    provider ``providers`` does not give it, the floor or the pool ceiling rules out, or
    whose compiled native rules admit no tool name is left out for this project alone, with
    a warning and its reason (``DirectEgress.left_out``), rather than refusing; so is one
    whose provider is not of ``attachable``, the operator's, which its owner would not
    attach (``awaiting_credential``); and so is a managed ``oauth`` server whose connection
    holds scopes (``granted``) the project's policy, naming the scopes it may have, does not
    approve (``awaiting_policy``, MC-58). A server its policy classifies ``accepted`` with no
    revision in force is kept for listings only, its endpoint admitting no tool, and given
    the reason ``awaiting_classification`` beside (MC-31). The egress
    may then serve no server at all, and its project gets no connector sandbox. A policy
    whose servers do not compile together (two on one endpoint, say) still raises
    LauncherError."""
    pool, middleware = _platform(ceiling, targets)
    declared = policy.policy.mcp.servers
    findings: list[Finding] = []
    kept: dict[str, McpDirectServer] = {}
    left: dict[str, Reason] = {}
    for name, server in servers.items():
        if name not in declared:
            findings.append(_left_out(project, name, "its policy does not declare the server"))
            left[name] = "awaiting_policy"
        elif server.url is not None and server.url != declared[name].url:
            findings.append(_left_out(project, name, "its policy names the server at another URL"))
            left[name] = "awaiting_policy"
        else:
            kept[name] = server
    egress = _egress(
        policy, pool, middleware, project, kept, python, classifications,
        leave_out=True, providers=providers, attachable=attachable, granted=granted,
    )  # fmt: skip
    return replace(
        egress,
        findings=(*findings, *egress.findings),
        left_out={**left, **egress.left_out},
    )


def _platform(ceiling: Path, targets: Path) -> tuple[PoolCeiling, str]:
    """The pool ceiling and the policy middleware's registration name."""
    try:
        return load_ceiling(ceiling), load_targets(targets).sandbox.middleware
    except (OSError, PolicyLoadError) as exc:
        raise LauncherError(f"the direct MCP path cannot read its policy files: {exc}") from None


def _left_out(project: str, server: str, why: str) -> Finding:
    return Finding(
        Severity.WARNING,
        f"mcp.servers.{server}",
        f"left out of project {project}'s connectors: {why}",
    )


def _egress(
    loaded: LoadedPolicy,
    pool: PoolCeiling,
    middleware: str,
    project: str,
    servers: Mapping[str, McpDirectServer],
    python: str,
    classifications: FenceClassifications | None,
    *,
    leave_out: bool = False,
    providers: Mapping[str, Collection[str]] | None = None,
    attachable: Collection[str] | None = None,
    granted: Mapping[str, Collection[str]] | None = None,
) -> DirectEgress:
    """The egress to ``servers`` for ``project`` under ``loaded``; with ``leave_out`` a server
    that does not compile, whose rules admit no tool, or whose endpoint binds a provider
    ``providers`` does not give it, is left out with a finding and its reason instead of
    refusing the whole."""
    declared = loaded.policy.mcp.servers
    if not leave_out:
        for name, server in servers.items():
            if name not in declared:
                raise LauncherError(
                    f"mcp_direct.servers.{name} is not one of the project policy's MCP servers"
                )
            if server.url is not None and server.url != declared[name].url:
                raise LauncherError(
                    f"mcp_direct.servers.{name}.url differs from the project policy's URL for it"
                )
    target = AgentMcpTarget(
        middleware=middleware, project=project, caller=CALLER, binaries=(python + "*",)
    )
    revisions, notes = _classifications(classifications, servers, declared)

    reasons: dict[str, Reason] = {}

    def build(
        chosen: Mapping[str, ServerClassification],
    ) -> tuple[Compiled, dict[str, NetworkPolicy], dict[str, dict[str, Any]], list[Finding]]:
        compiled = compile_agent_mcp(loaded, target, ceiling=pool, classifications=chosen)
        network: dict[str, NetworkPolicy] = {}
        runtime: dict[str, dict[str, Any]] = {}
        left: list[Finding] = []
        reasons.clear()
        for name, server in servers.items():
            entry = compiled.policy.network_policies.get(f"mcp-{name}")
            if entry is None:
                why = next(
                    (f.message for f in compiled.findings if f.subject == f"mcp.servers.{name}"),
                    "not compiled",
                )
                if not leave_out:
                    raise LauncherError(f"mcp_direct.servers.{name}: {why}")
                left.append(_left_out(project, name, why))
                reasons[name] = _bound(name, declared[name].host, pool)
                continue
            (endpoint,) = entry.endpoints
            admitted = tool_admission(endpoint)
            listed = awaiting_classification(declared[name], chosen.get(name))
            if leave_out and not admitted.allow and not listed:
                left.append(_left_out(project, name, "its policy admits none of its tools"))
                reasons[name] = "not_in_policy"
                continue
            binding = endpoint.credential_binding
            accepted = providers.get(name, ()) if providers is not None else None
            if accepted is not None and server.credentials and binding is None:
                # Its policy binds no one provider: no credential reaches its calls (two
                # providers named, say), so it is not shown served while every call fails.
                why = "its policy binds no one provider for the server's credential headers"
                left.append(_left_out(project, name, why))
                reasons[name] = "awaiting_policy"
                continue
            if accepted is not None and binding is not None and binding.provider not in accepted:
                why = f"its policy binds the provider {binding.provider}, not the server's"
                left.append(_left_out(project, name, why))
                reasons[name] = "awaiting_policy"
                continue
            if (
                attachable is not None
                and binding is not None
                and binding.provider not in attachable
            ):
                why = f"its provider {binding.provider} is not one its owner attaches"
                left.append(_left_out(project, name, why))
                reasons[name] = "provider_not_attached"
                continue
            if accepted is not None and not _headers_agree(server, declared[name].auth):
                why = "its policy does not name the server's credential headers and keys"
                left.append(_left_out(project, name, why))
                reasons[name] = "awaiting_policy"
                continue
            held = (granted or {}).get(name)
            if (why := _beyond(held, declared[name].auth)) is not None and accepted is not None:
                # One connection serves every project given the server (MC-51): a project
                # whose policy names the scopes it may have is not given one that holds more,
                # or one whose scopes are not known.
                left.append(_left_out(project, name, why))
                reasons[name] = "awaiting_policy"
                continue
            network[f"mcp-{name}"] = entry
            runtime[name] = {
                "url": declared[name].url,
                "credentials": dict(server.credentials),
                "tools": admitted.model_dump(mode="json"),
                # Only with one, so that a connector of an earlier image reads the rest.
                **({"scheme": server.scheme} if server.scheme is not None else {}),
            }
            if listed:
                # Held for listings only (MC-31): its connector lists it, for the canaries,
                # the user's check and the admin's draft; its runs are not offered it, and
                # its client makes no run's request of it.
                reasons[name] = LISTED
                runtime[name]["listed"] = True
        return compiled, network, runtime, left

    try:
        compiled, network, runtime, left = build(revisions)
    except ValueError as exc:  # CompileError, or a fence pydantic refuses
        if not revisions:
            raise LauncherError(f"the direct MCP path does not compile: {exc}") from None
        # A revision that loads but does not compile leaves its server's fence on the
        # catalog's, as an unreadable one does, rather than failing the runtime's creation.
        failing = _failing(revisions, build) or {name: str(exc) for name in revisions}
        revisions = {name: rev for name, rev in revisions.items() if name not in failing}
        notes.extend(_uncompiled(name, why) for name, why in sorted(failing.items()))
        try:
            compiled, network, runtime, left = build(revisions)
        except ValueError as again:
            raise LauncherError(f"the direct MCP path does not compile: {again}") from None
    hosts = sorted({e.host for entry in network.values() for e in entry.endpoints if e.host})
    middlewares = (
        {
            key: value.model_copy(update={"endpoints": MiddlewareSelector(include=tuple(hosts))})
            for key, value in (compiled.policy.network_middlewares or {}).items()
        }
        if hosts
        else {}
    )
    fragment = OpenShellPolicy(network_policies=network, network_middlewares=middlewares or None)
    bound = sorted(
        {
            endpoint.credential_binding.provider
            for entry in network.values()
            for endpoint in entry.endpoints
            if endpoint.credential_binding is not None
        }
    )
    return DirectEgress(
        project,
        fragment,
        runtime,
        (*compiled.findings, *notes, *left),
        {name: found.revision for name, found in revisions.items() if found.revision},
        tuple(bound),
        dict(reasons),
    )


_PLACEHOLDER: Final = re.compile(r"\$\{provider:[a-z0-9-]+\.([A-Z][A-Z0-9_]*)\}")


def _headers_agree(server: McpDirectServer, auth: McpAuth) -> bool:
    """Whether each credential header a managed server's record sends is one its policy
    names, with the same provider key (MC-13: the policy's ``auth`` names them): a record
    never puts a placeholder in a header, or a key in one, the operator did not approve. A
    ``bearer`` policy names its one header and key (``BearerAuth.header``, ``key``), which
    the record must send exactly; one that names no key approves no record's. An ``oauth``
    one approves the access token in ``Authorization`` alone."""
    sent = list(server.credentials.items())
    if not sent:
        return True
    if isinstance(auth, OAuthAuth):
        # A connected oauth server's access token, which its provider holds as one key
        # and its connector sends as a bearer token (MC-56).
        return [(header.lower(), key) for header, key in sent] == [("authorization", ACCESS_KEY)]
    if isinstance(auth, BearerAuth):
        if auth.key is None or len(sent) != 1:
            return False
        ((header, key),) = sent
        return header.lower() == auth.header.lower() and key == auth.key
    if not isinstance(auth, HeadersAuth):
        return False
    for header, key in sent:
        # Each header the record sends, against each the policy names alike, never one of
        # several folded into another.
        named = [v for h, v in auth.headers.items() if h.lower() == header.lower()]
        found = _PLACEHOLDER.search(named[0]) if len(named) == 1 else None
        if found is None or found.group(1) != key:
            return False
    return len({header.lower() for header, _ in sent}) == len(sent)


def _beyond(held: Collection[str] | None, auth: McpAuth) -> str | None:
    """Why a managed ``oauth`` server's connection, holding the scopes ``held`` (None: not
    one), is beyond what its policy approves, naming the scopes the project may have
    (``OAuthAuth.scopes``): a scope it does not name, or scopes not known (the authorization
    server named none, and none was asked), which may be any; none when the policy names
    none (MC-58)."""
    if held is None or not isinstance(auth, OAuthAuth) or not auth.scopes:
        return None
    if not held:
        return (
            "its connection's scopes are not known (its authorization server named none), "
            "and its policy names the scopes the project may have"
        )
    beyond = [scope for scope in held if scope not in auth.scopes]
    if not beyond:
        return None
    return (
        "its connection holds scopes its policy does not approve: "
        + ", ".join(beyond[:8])
        + (" …" if len(beyond) > 8 else "")
    )


def _bound(name: str, host: str, pool: PoolCeiling) -> Reason:
    """Why the compile left a declared server out (MC-15): its host on the floor, which no
    approval moves, or out of the pool ceiling, which the operator's file moves; else
    something its policy says."""
    if DEFAULT_FLOOR.check_host(host) is not None:
        return "refused_floor"
    if pool.check_mcp_server(name) is not None or pool.check_host(host) is not None:
        return "awaiting_ceiling"
    return "not_in_policy"


def _failing(
    revisions: Mapping[str, ServerClassification],
    build: Callable[[Mapping[str, ServerClassification]], object],
) -> dict[str, str]:
    """The servers whose revision alone does not compile, with why."""
    failing: dict[str, str] = {}
    for name, revision in revisions.items():
        try:
            build({name: revision})
        except ValueError as exc:
            failing[name] = str(exc)
    return failing


def _uncompiled(name: str, why: str) -> Finding:
    return Finding(
        Severity.WARNING,
        f"mcp.servers.{name}.classification",
        f"the project's accepted classification revision does not compile into the fence "
        f"({why[:300]}); the fence admits tools by the checked-in classification, and the "
        "policy middleware decides each call by the revision",
    )


def _classifications(
    found: FenceClassifications | None,
    servers: Mapping[str, McpDirectServer],
    declared: Mapping[str, McpServer],
) -> tuple[dict[str, ServerClassification], list[Finding]]:
    """The project's accepted revisions of the configured servers' classifications, and a
    finding for each server whose fence they decide or whose binding cannot be read."""
    if found is None:
        return {}, []
    # A revision applies only where the policy names a classification for the server
    # (``server_classification``), so only those servers' are taken.
    classified = {name for name in servers if declared[name].classification is not None}
    revisions = {name: rev for name, rev in found.revisions.items() if name in classified}
    notes: list[Finding] = []
    for name, revision in sorted(revisions.items()):
        notes.append(
            Finding(
                Severity.INFO,
                f"mcp.servers.{name}.classification",
                f"the fence admits tools by the project's accepted revision {revision.revision}",
            )
        )
    for name, why in sorted(found.unreadable.items()):
        if name in classified:
            # The middleware reads the same binding at every call, and fails the same way.
            notes.append(
                Finding(
                    Severity.WARNING,
                    f"mcp.servers.{name}.classification",
                    f"the project's classification binding cannot be read ({why}); the fence "
                    "admits tools by the checked-in classification, and the policy "
                    "middleware refuses the server's calls until the binding can be read",
                )
            )
    for name, why in sorted(found.unread.items()):
        if name in classified:
            # Only this reader failed: the binding itself may be sound.
            notes.append(
                Finding(
                    Severity.WARNING,
                    f"mcp.servers.{name}.classification",
                    f"the project's classification in force could not be read for the fence "
                    f"({why}); the fence admits tools by the checked-in classification until "
                    "the runtime is next replaced, and the policy middleware decides each "
                    "call by the classification in force",
                )
            )
    return revisions, notes


def merged(base: OpenShellPolicy, fragment: OpenShellPolicy) -> OpenShellPolicy:
    """``base``, the runtime sandbox's platform services, with the egress ``fragment``
    (``DirectEgress.fragment``) added; a name the two share is refused, never replaced."""
    shared = base.network_policies.keys() & fragment.network_policies.keys()
    middlewares = {**(base.network_middlewares or {})}
    shared |= middlewares.keys() & (fragment.network_middlewares or {}).keys()
    if shared:
        raise LauncherError(f"the runtime's policy already has {', '.join(sorted(shared))}")
    middlewares.update(fragment.network_middlewares or {})
    return base.model_copy(
        update={
            "network_policies": {**base.network_policies, **fragment.network_policies},
            "network_middlewares": middlewares or None,
        }
    )


def worker_classifications(answer: RuntimeClassifications) -> FenceClassifications:
    """The revisions in force the worker answered (``GET /v1/runtime-classifications``),
    each checked as the policy store checks its own. A binding or revision the worker
    could not read, or a file that does not load as the server's classification, is
    unreadable (the middleware refuses those calls too); a file that does not digest to its
    revision is unread here alone. Either way its server's fence takes the catalog's."""
    revisions: dict[str, ServerClassification] = {}
    unreadable: dict[str, str] = {}
    unread: dict[str, str] = {}
    for entry in answer.servers:
        if entry.error_kind is not None:
            unreadable[entry.server] = entry.error or f"the {entry.error_kind} cannot be read"
            continue
        if entry.revision is None:
            continue
        data = (entry.classification or "").encode()
        if hashlib.sha256(data).hexdigest() != entry.revision:
            unread[entry.server] = f"the file the worker sent is not revision {entry.revision}"
            continue
        try:
            revisions[entry.server] = revision_classification(data, entry.server)
        except PolicyLoadError as exc:
            # The middleware loads the same file the same way, and refuses.
            unreadable[entry.server] = f"revision {entry.revision} cannot be loaded: {exc}"
    return FenceClassifications(revisions, unreadable, unread)
