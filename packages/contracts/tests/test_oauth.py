# SPDX-License-Identifier: MIT
"""What an ``oauth`` connection seals, and the URLs and challenges it takes
(docs/specs/managed-connectors-and-skills.md, MC-53, MC-54, MC-58): a verifier, code or
client secret opens only for the server, attempt, issuer, token endpoint, client, redirect
URI and resource it was sealed for, never as a credential's envelope; every endpoint is an
https URL with a host name; the redirect URI is the workspace's callback alone."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from sandbox_science.contracts import sealing
from sandbox_science.contracts.oauth import (
    CallsAsked,
    Discovered,
    OAuthBound,
    Registration,
    challenge,
    https_url,
    open_value,
    redirect_uri,
    scopes_of,
    seal_value,
)
from sandbox_science.contracts.sealing import SealingError

VERIFIER = "test-secret-verifier-0123456789abcdefghijklmnopqrstuvwxyz"
REGISTRATION = Registration(
    issuer="https://auth.example.test",
    authorization_endpoint="https://auth.example.test/authorize",
    token_endpoint="https://auth.example.test/token",
    resource="https://mcp.example.test/mcp",
    auth_method="none",
    client_id="client-1",
    redirect_uri="https://workspace.example.test/oauth/callback",
)
ATTEMPT = "a" * 32


@pytest.fixture(scope="module")
def key() -> sealing.RegistrarKey:
    return sealing.generate("research/atlas-test")


def bound(**changes: object) -> OAuthBound:
    made = REGISTRATION.bound(
        "research/atlas-test", "notes", ATTEMPT, "verifier", 1_700_000_000_000
    )
    return made.model_copy(update=changes)


def test_a_sealed_verifier_opens_only_for_what_it_was_sealed_for(key) -> None:
    envelope = seal_value(sealing.public(key), bound(), VERIFIER)
    assert open_value(key, envelope, bound()) == VERIFIER
    for changed in (
        {"server": "other"},
        {"kind": "code"},
        {"token_endpoint": "https://evil.example.test/token"},
        {"client_id": "client-2"},
        {"redirect_uri": "https://evil.example.test/oauth/callback"},
        {"resource": "https://mcp.example.test/other"},
        {"issuer": "https://evil.example.test"},
    ):
        with pytest.raises(SealingError):
            open_value(key, envelope, bound(**changed))
    # Offered as another attempt, or as sealed at another time, even with its fields made to
    # match, it does not open.
    moved = envelope.model_copy(update={"write": "b" * 32})
    with pytest.raises(SealingError):
        open_value(key, moved, bound(write="b" * 32))
    with pytest.raises(SealingError):
        open_value(sealing.generate("research/atlas-test"), envelope, bound())


def test_a_connections_envelope_never_opens_as_a_credentials_or_the_other_way(key) -> None:
    """Each kind seals under a label of its own (``LABEL``)."""
    envelope = seal_value(sealing.public(key), bound(), VERIFIER)
    credential = sealing.Bound(
        deployment="research/atlas-test",
        server="notes",
        write=ATTEMPT,
        sealed_at=envelope.sealed_at,
        provider="ss-mcp-notes",
        headers={"Authorization": "TOKEN"},
    )
    with pytest.raises(SealingError):
        sealing.unseal(key, envelope, credential)
    sealed = sealing.seal(sealing.public(key), credential, {"TOKEN": VERIFIER})
    with pytest.raises(SealingError):
        open_value(key, sealed, bound(sealed_at=sealed.sealed_at))


def test_a_value_is_printable_ascii_without_a_space(key) -> None:
    for wrong in ("", "has space", "tab\there", "é" * 4, "x" * 8193):
        with pytest.raises(SealingError):
            seal_value(sealing.public(key), bound(), wrong)


@pytest.mark.parametrize(
    "url",
    [
        "http://auth.example.test/token",
        "https://user:pass@auth.example.test/token",
        "https://auth.example.test/token#fragment",
        "https://127.0.0.1/token",
        "https://[::1]/token",
        "https://auth.example.test:notaport/token",
        "https://auth.example.test/to ken",
        "file:///etc/passwd",
    ],
)
def test_an_endpoint_is_an_https_url_with_a_host_name(url: str) -> None:
    with pytest.raises(ValueError, match=r"https|URL"):
        https_url(url)


def test_the_redirect_uri_is_the_workspaces_callback_alone() -> None:
    assert redirect_uri("https://ws.example.test/oauth/callback")
    assert redirect_uri("http://127.0.0.1:8200/oauth/callback")
    assert redirect_uri("http://localhost:8200/oauth/callback")
    assert redirect_uri("http://[::1]:8200/oauth/callback")
    for wrong in (
        "https://ws.example.test/oauth/callback/",
        "https://ws.example.test/oauth/callback?x=1",
        "https://ws.example.test/elsewhere",
        "http://ws.example.test/oauth/callback",
        "http://127.0.0.1/oauth/callback",
        "https://10.0.0.1/oauth/callback",
        "https://user@ws.example.test/oauth/callback",
    ):
        with pytest.raises(ValueError, match="redirect URI"):
            redirect_uri(wrong)


def test_a_bearer_challenge_is_read_and_its_scopes_bounded() -> None:
    said = challenge(
        'Bearer realm="r", error="insufficient_scope", scope="notes:read notes:write", '
        'resource_metadata="https://mcp.example.test/.well-known/oauth-protected-resource"'
    )
    assert said["error"] == "insufficient_scope"
    assert scopes_of(said["scope"]) == ("notes:read", "notes:write")
    # Another scheme's parameters are not the Bearer challenge's.
    assert challenge('Basic realm="x", error="nope"') == {}
    assert challenge('Basic realm="x", Bearer error="invalid_token"') == {"error": "invalid_token"}
    assert challenge("Bearer " + "x" * 9000) == {}
    # What is no scope token is left out, and at most 32 are kept.
    assert scopes_of('a "b" c\\d ' + " ".join(f"s{i}" for i in range(40)))[:2] == ("a", "s0")
    assert len(scopes_of(" ".join(f"s{i}" for i in range(40)))) == 32


def test_a_discovery_report_names_what_its_outcome_needs() -> None:
    with pytest.raises(ValidationError, match="names its registration"):
        Discovered(write=ATTEMPT, outcome="registered")
    with pytest.raises(ValidationError, match="names its host"):
        Discovered(write=ATTEMPT, outcome="awaiting_auth_hosts")
    secret = REGISTRATION.model_copy(update={"secret": ATTEMPT})
    with pytest.raises(ValidationError, match="sealed secret"):
        Discovered(write=ATTEMPT, outcome="registered", registration=secret)


def test_a_pause_is_bounded_and_asks_one_thing() -> None:
    assert CallsAsked(pause=90).pause == 90
    for wrong in ({"pause": 91}, {"pause": 0}, {}, {"pause": 5, "resume": True}):
        with pytest.raises(ValidationError):
            CallsAsked.model_validate(wrong)
