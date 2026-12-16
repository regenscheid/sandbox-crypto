# SPDX-License-Identifier: MIT
"""The helper policy (docs/specs/managed-connectors-and-skills.md, MC-35): exact hosts for
git upload-pack and for OAuth's HTTPS GET and POST, denying by default, and nothing else."""

from __future__ import annotations

import pytest

from sandbox_science.policy import PolicyLoadError, parse_policy
from sandbox_science.policy.helpers import helper_hosts

HEAD = "apiVersion: sandbox-science/v0alpha1\nkind: ProjectPolicy\nmetadata: {name: helpers}\n"
DENY = "defaults: {action: deny}\n"
SOURCE = (
    "  - name: source-github\n    operation: git\n    action: allow\n"
    "    match: {hosts: [GitHub.com], git_service: upload-pack}\n"
)
AUTH = (
    "  - name: auth-portal\n    operation: http\n    action: allow\n"
    "    match: {hosts: [auth.example.org], methods: [GET, POST], ports: [443]}\n"
)

BOTH = AUTH.replace("auth.example.org", "github.com")
"""An auth rule for a host a git rule lists as well."""


def _hosts(text: str) -> tuple[list[str], list[str]]:
    found = helper_hosts(parse_policy(text.encode(), source="helpers.yaml"))
    return sorted(found.sources), sorted(found.auth)


def test_a_helper_policy_lists_source_and_auth_hosts():
    assert _hosts(HEAD + DENY + "network:\n  rules:\n" + SOURCE + AUTH) == (
        ["github.com"],
        ["auth.example.org"],
    )
    assert _hosts(HEAD + DENY) == ([], [])


@pytest.mark.parametrize(
    ("text", "why"),
    [
        (HEAD + "network:\n  rules:\n" + SOURCE, "defaults.action is not deny"),
        (HEAD + DENY + "network:\n  rules:\n" + SOURCE.replace("GitHub.com", "'*.github.com'"),
         "not an allow of exact hosts"),
        (HEAD + DENY + "network:\n  rules:\n" + SOURCE.replace("action: allow", "action: alert"),
         "not an allow of exact hosts"),
        (HEAD + DENY + "network:\n  rules:\n" + SOURCE.replace("}", ", ports: [80]}"),
         "not an allow of exact hosts"),
        (HEAD + DENY + "network:\n  rules:\n" + SOURCE.replace("upload-pack", "receive-pack"),
         "not for upload-pack"),
        (HEAD + DENY + "network:\n  rules:\n" + AUTH.replace("GET, POST", "GET, PUT"),
         "not for GET and POST"),
        (HEAD + DENY + "packages:\n  pypi: {action: allow}\n", "it has packages"),
        (HEAD + DENY + "network:\n  rules:\n" + SOURCE + BOTH,
         "github.com is a skill source and an auth host"),
    ],
)  # fmt: skip
def test_anything_else_is_refused_as_another_kind_of_policy(text: str, why: str):
    with pytest.raises(PolicyLoadError, match=why):
        _hosts(text)
