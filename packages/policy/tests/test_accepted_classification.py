# SPDX-License-Identifier: MIT
"""``classification: accepted`` (docs/specs/managed-connectors-and-skills.md, MC-31 to
MC-33): a server added through the managed records has no checked-in classification, only
the project's accepted revision, and serves listings only until there is one, at the fence
and in the policy middleware's decisions, whatever its tool rules or its server's hints
say; a draft from the hints alone is pinned to the listing and proposes nothing but
``read`` and ``unclassified``; and what a class may do stays the policy's."""

from __future__ import annotations

import hashlib
from typing import cast

import pytest

from sandbox_science.policy import Action, PolicyLoadError, PoolCeiling, parse_policy
from sandbox_science.policy.classification import (
    awaiting_classification,
    catalog_names,
    revision_classification,
    server_classification,
    widening_reasons,
)
from sandbox_science.policy.classify_draft import hints_draft
from sandbox_science.policy.effects import ACCEPTED, EffectClass
from sandbox_science.policy.evaluate import LISTING_METHODS, evaluate_mcp_message
from sandbox_science.policy.mcp_answers import callable_tools
from sandbox_science.policy.openshell import AgentMcpTarget, compile_agent_mcp, tool_admission

OPEN = PoolCeiling.unrestricted()
TARGET = AgentMcpTarget(
    middleware="sandbox-science-policy", project="lattice", binaries=("/usr/bin/python3.13",)
)
SEARCH, SAVE = "papers_search", "papers_save"


def policy(entry: str = "", effects: str = "") -> str:
    """A policy whose one server, papers, is classified ``accepted``; ``entry`` adds to it
    (tool rules, ``classify``), ``effects`` to ``mcp``."""
    return f"""apiVersion: sandbox-science/v0alpha1
kind: ProjectPolicy
metadata: {{name: lattice}}
mcp:
{effects}  servers:
    papers:
      url: https://papers.example.invalid/mcp
      revision: "2025-11-25"
      auth: {{mode: none}}
      classification: accepted
{entry}"""


def revision(tools: dict[str, str]) -> bytes:
    """A project revision of papers' classification, each tool with its class."""
    entries = "".join(
        f'  {name}:\n    class: {effect}\n    reason: "Reviewed."\n'
        for name, effect in tools.items()
    )
    return (
        "apiVersion: sandbox-science/v0alpha1\nkind: ToolClassification\nserver: papers\n"
        f"tools:\n{entries}"
    ).encode()


def call(name: str, arguments: dict[str, object] | None = None) -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments or {}},
    }


def test_accepted_names_no_checked_in_classification_and_others_must_exist() -> None:
    assert ACCEPTED not in catalog_names()
    loaded = parse_policy(policy())
    server = loaded.policy.mcp.servers["papers"]
    assert server.classification == ACCEPTED
    assert server_classification(server) is None
    assert awaiting_classification(server, None)
    accepted = revision_classification(revision({SEARCH: "read"}), "papers")
    assert server_classification(server, accepted) is accepted
    assert not awaiting_classification(server, accepted)
    with pytest.raises(PolicyLoadError, match="no checked-in classification 'acceptance'"):
        parse_policy(policy().replace("classification: accepted", "classification: acceptance"))


@pytest.mark.parametrize(
    "entry",
    [
        "",
        '      tools: {allow: ["*"]}\n',
        f"      classify: {{{SEARCH}: read}}\n",
    ],
)
def test_awaiting_its_classification_no_call_passes_and_listings_do(entry: str) -> None:
    """MC-31 in the middleware's decision: every tool call is denied, whatever the policy's
    tool rules, its own ``classify`` entries or the server's read hint say, while the
    listing methods pass; once a revision is in force the policy decides as for any
    server."""
    loaded = parse_policy(policy(entry))
    hints = {SEARCH: EffectClass.READ}
    denied = evaluate_mcp_message("papers", call(SEARCH), loaded, ceiling=OPEN, hints=hints)
    assert denied.action is Action.DENY
    assert "awaits its classification" in denied.reason
    listing = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
    assert evaluate_mcp_message("papers", listing, loaded, ceiling=OPEN).action is Action.ALLOW
    accepted = revision_classification(revision({SEARCH: "read", SAVE: "write"}), "papers")
    allowed = evaluate_mcp_message(
        "papers", call(SEARCH), loaded, ceiling=OPEN, classification=accepted
    )
    assert allowed.action is Action.ALLOW
    held = evaluate_mcp_message("papers", call(SAVE), loaded, ceiling=OPEN, classification=accepted)
    # The policy's own rule decides over the class, as for any server.
    assert held.action is (Action.ALLOW if "allow" in entry else Action.ESCALATE)


def admitted(text: str, classification: bytes | None = None) -> tuple[str, ...]:
    loaded = parse_policy(text)
    revisions = (
        {"papers": revision_classification(classification, "papers")}
        if classification is not None
        else {}
    )
    compiled = compile_agent_mcp(loaded, TARGET, ceiling=OPEN, classifications=revisions)
    (endpoint,) = compiled.policy.network_policies["mcp-papers"].endpoints
    methods = {rule.allow.method for rule in endpoint.rules or ()}
    assert {"initialize", "tools/list"} <= methods  # the listing methods, always
    return tool_admission(endpoint).allow


def test_its_fence_admits_no_tool_until_a_revision_is_in_force() -> None:
    """MC-31 at the fence: the endpoint admits the discovery methods and no tool name, even
    with tool rules that would admit every tool, until a revision is accepted; then the
    tools the revision classifies, as for any classified server."""
    assert admitted(policy()) == ()
    assert admitted(policy('      tools: {allow: ["*"]}\n')) == ()
    assert set(admitted(policy(), revision({SEARCH: "read", SAVE: "write"}))) == {SEARCH, SAVE}


def test_its_listing_passes_whole_while_it_awaits_and_is_judged_after() -> None:
    """The middleware's rewrite leaves an awaiting server's listing whole, so that its
    client reports every tool for the admin's draft (its fence shows none); once a revision
    is in force, a tool the policy denies leaves the listing again."""
    loaded = parse_policy(policy(f'      tools: {{deny: ["{SAVE}"]}}\n'))
    page: dict[str, object] = {"tools": [{"name": SEARCH}, {"name": SAVE}]}
    kept, dropped = callable_tools("papers", page, loaded, ceiling=OPEN)
    assert (kept, dropped) == (page, 0)
    accepted = revision_classification(revision({SEARCH: "read", SAVE: "read"}), "papers")
    kept, dropped = callable_tools("papers", page, loaded, ceiling=OPEN, classification=accepted)
    listed = cast("list[dict[str, object]]", kept["tools"])
    assert [tool["name"] for tool in listed] == [SEARCH]
    assert dropped == 1


def test_a_hints_draft_proposes_read_only_where_a_hint_says_so() -> None:
    """MC-32's draft from hints alone: each tool pinned to its digest, ``read`` when its
    hint is and ``unclassified`` for any other hint, a write hint included, since a hint
    is the server's word; a name no classification can hold is left out and said."""
    pin = hashlib.sha256(b"search").hexdigest()
    other = hashlib.sha256(b"save").hexdigest()
    text, left = hints_draft(
        "papers",
        [
            (SEARCH, pin, "read"),
            (SAVE, other, "write"),
            ("a tool", pin, "read"),
            ("x", "f", "read"),
        ],
    )
    assert left == ["a tool", "x"]
    found = revision_classification(text.encode(), "papers")
    assert {name: (entry.effect, entry.sha256) for name, entry in found.tools.items()} == {
        SEARCH: (EffectClass.READ, pin),
        SAVE: (EffectClass.UNCLASSIFIED, other),
    }
    assert text.startswith(
        "# SPDX-License-Identifier: MIT\n# DRAFT from the reported listing's hints"
    )


def test_what_a_class_may_do_stays_the_policys() -> None:
    """MC-33: an accepted revision names classes only. The policy's ``effects`` decide
    what each class does (here a read escalates, with no grant past once), and a file
    that tries to say what a class may do is no classification."""
    loaded = parse_policy(
        policy(effects="  effects:\n    read: {action: escalate, max_grant: once}\n")
    )
    accepted = revision_classification(revision({SEARCH: "read"}), "papers")
    decision = evaluate_mcp_message(
        "papers", call(SEARCH), loaded, ceiling=OPEN, classification=accepted
    )
    assert (decision.action, decision.max_grant) == (Action.ESCALATE, "once")
    widened = revision({SEARCH: "read"}).decode() + "effects:\n  read: {action: allow}\n"
    with pytest.raises(PolicyLoadError):
        revision_classification(widened.encode(), "papers")
    granted = (
        revision({SEARCH: "read"})
        .decode()
        .replace('reason: "Reviewed."', 'reason: "Reviewed."\n    max_grant: project')
    )
    with pytest.raises(PolicyLoadError):
        revision_classification(granted.encode(), "papers")


CONTENT = (
    ("prompts/get", {"name": "x"}),
    ("resources/read", {"uri": "file:///x"}),
    ("resources/subscribe", {"uri": "file:///x"}),
    ("resources/unsubscribe", {"uri": "file:///x"}),
    ("completion/complete", {"ref": {"type": "ref/prompt", "name": "x"}, "argument": {}}),
    ("logging/setLevel", {"level": "info"}),
)
"""The methods that read or ask for content, which a server awaiting its classification
admits none of."""


def test_listings_only_admits_a_sessions_methods_and_the_listings_alone() -> None:
    """MC-31, review L-3: while the server awaits its classification its endpoint admits
    a session's methods and the listings, and the middleware decides the same, so that no
    prompt, resource or completion of the server's, which a call would read, passes before
    an admin accepts a classification; once one is in force, the protocol's methods pass as
    for any server."""
    loaded = parse_policy(policy())
    compiled = compile_agent_mcp(loaded, TARGET, ceiling=OPEN)
    (endpoint,) = compiled.policy.network_policies["mcp-papers"].endpoints
    assert {rule.allow.method for rule in endpoint.rules or ()} == set(LISTING_METHODS)
    accepted = revision_classification(revision({SEARCH: "read"}), "papers")
    for method, params in CONTENT:
        message = {"jsonrpc": "2.0", "id": 3, "method": method, "params": params}
        denied = evaluate_mcp_message("papers", message, loaded, ceiling=OPEN)
        assert denied.action is Action.DENY, method
        passed = evaluate_mcp_message(
            "papers", message, loaded, ceiling=OPEN, classification=accepted
        )
        assert passed.action is Action.ALLOW, method
    for method in sorted(LISTING_METHODS - {"initialize"}):
        message = {"jsonrpc": "2.0", "method": method, "params": {}}
        if not method.startswith("notifications/"):
            message["id"] = 4
        assert evaluate_mcp_message("papers", message, loaded, ceiling=OPEN).action is (
            Action.ALLOW
        ), method


@pytest.mark.parametrize(
    "effects",
    [
        "",
        "  effects:\n    unclassified: {action: alert}\n",
        "  effects:\n    unclassified: {action: allow}\n",
    ],
)
def test_a_draft_widens_whatever_it_lets_through_a_listings_only_server(effects: str) -> None:
    """Review L-1: the widenings of a draft for a server awaiting its classification are
    counted from what is in force, every call denied, not from no classification at all:
    whatever the policy's ``effects`` make of ``unclassified``, a tool the draft lets pass
    unasked is a widening, and so is one whose escalation a session's or the project's grant
    may answer; one that asks once, or stays denied, is not."""
    loaded = parse_policy(policy(effects=effects))
    text, _ = hints_draft(
        "papers",
        [
            (SEARCH, hashlib.sha256(b"search").hexdigest(), "read"),
            (SAVE, hashlib.sha256(b"save").hexdigest(), "unclassified"),
        ],
    )
    proposed = revision_classification(text.encode(), "papers")
    found = widening_reasons(loaded.policy, "papers", None, proposed, {})
    assert found[SEARCH] == ["read passes without asking, where the server serves listings only"]
    if "allow" in effects or "alert" in effects:
        assert found[SAVE] == [
            "unclassified passes without asking, where the server serves listings only"
        ]
    else:
        assert SAVE not in found  # it asks, once each call: no grant answers it
    granted = revision_classification(
        revision({SEARCH: "read", SAVE: "write"}), "papers"
    )  # a write's grant may reach the project
    wider = widening_reasons(loaded.policy, "papers", None, granted, {})
    assert wider[SAVE] == ["any grant of write on papers (up to project) would cover it"]
