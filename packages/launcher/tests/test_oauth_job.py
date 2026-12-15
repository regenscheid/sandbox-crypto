# SPDX-License-Identifier: MIT
"""The auth job's checks (docs/specs/managed-connectors-and-skills.md, MC-53, MC-54,
MC-56): every answer of a server or an authorization server is untrusted, so discovery
takes a resource only for the server's own URL, an authorization server only as the issuer
its metadata names, S256, registration and the refresh grant; a host the auth hosts do not
list stops it, naming the host; and an exchange sends no code before the gateway answers
and the sealed values open, puts each value in its command's environment alone, and
revokes tokens the gateway does not take. The requests and the gateway are stubs here; the
processes and the fake authorization server are ``test_oauth_connections``'s."""

from __future__ import annotations

import asyncio
import base64
import json
import socket
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest

from sandbox_science.contracts import sealing
from sandbox_science.contracts.oauth import (
    ACCESS_KEY,
    DiscoveryJob,
    ExchangeJob,
    Registration,
    seal_value,
)
from sandbox_science.launcher import oauth_http, oauth_job
from sandbox_science.launcher.access_provider import OpenShell, RegistrationError
from sandbox_science.launcher.oauth_job import Answer, JobError, Requests, UnavailableError

SERVER = "https://mcp.example.test/mcp"
ISSUER = "https://auth.example.test"
CALLBACK = "https://ws.example.test/oauth/callback/notes"
WRITE = "a" * 32
HOSTS = frozenset({"mcp.example.test", "auth.example.test"})
PRM = "https://mcp.example.test/.well-known/oauth-protected-resource/mcp"
AS = f"{ISSUER}/.well-known/oauth-authorization-server"


def metadata(**changes: Any) -> dict[str, Any]:
    found: dict[str, Any] = {
        "issuer": ISSUER,
        "authorization_endpoint": f"{ISSUER}/authorize",
        "token_endpoint": f"{ISSUER}/token",
        "registration_endpoint": f"{ISSUER}/register",
        "revocation_endpoint": f"{ISSUER}/revoke",
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none", "client_secret_basic"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "response_types_supported": ["code"],
        "authorization_response_iss_parameter_supported": True,
    }
    return {k: v for k, v in {**found, **changes}.items() if v is not None}


@dataclass
class Stub(Requests):
    """Requests answered from ``answers`` by URL, each one recorded."""

    answers: dict[str, Answer] = field(default_factory=dict[str, Answer])
    asked: list[tuple[str, str, dict[str, str], str | None]] = field(
        default_factory=list[tuple[str, str, dict[str, str], str | None]]
    )

    def __post_init__(self) -> None:
        super().__init__(HOSTS)

    def call(
        self, method: Any, url: str, headers: Mapping[str, str], body: str | None = None
    ) -> Answer:
        self.asked.append((method, url, dict(headers), body))
        if url not in self.answers:
            return Answer(404, "application/json", "", "{}")
        return self.answers[url]


def ok(value: object, status: int = 200, challenge: str = "") -> Answer:
    return Answer(status, "application/json", challenge, json.dumps(value))


def discovery(**overrides: Answer) -> Stub:
    """A server, its metadata, and an authorization server that registers a public client."""
    answers = {
        SERVER: ok(
            {"error": "unauthorized"},
            401,
            f'Bearer resource_metadata="{PRM}", scope="notes:read"',
        ),
        PRM: ok({"resource": SERVER, "authorization_servers": [ISSUER]}),
        AS: ok(metadata()),
        f"{ISSUER}/register": ok(
            {"client_id": "client-1", "redirect_uris": [CALLBACK]}, status=201
        ),
    }
    return Stub(answers={**answers, **overrides})


JOB = DiscoveryJob(server="notes", write=WRITE, url=SERVER, redirect_uri=CALLBACK)


@pytest.fixture(scope="module")
def key() -> sealing.RegistrarKey:
    return sealing.generate("host-0123456789abcdef")


def test_a_discovery_registers_a_public_client_for_the_redirect_uri(key: Any) -> None:
    stub = discovery()
    found = oauth_job.discover(JOB, stub, key)
    assert found.outcome == "registered", found.reason
    registration = found.registration
    assert registration is not None
    assert (registration.issuer, registration.resource, registration.scopes) == (
        ISSUER, SERVER, ("notes:read",),
    )  # fmt: skip
    assert (registration.auth_method, registration.iss_required) == ("none", True)
    assert registration.revocation_endpoint == f"{ISSUER}/revoke"
    (registered,) = [body for method, url, _, body in stub.asked if url.endswith("/register")]
    asked = json.loads(registered or "")
    assert asked["redirect_uris"] == [CALLBACK]
    assert asked["token_endpoint_auth_method"] == "none"
    assert asked["grant_types"] == ["authorization_code", "refresh_token"]
    assert asked["scope"] == "notes:read"
    # The resource metadata the server named was read, the well-known path never guessed.
    assert [url for _, url, _, _ in stub.asked][:2] == [SERVER, PRM]


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        (
            {
                PRM: ok(
                    {"resource": "https://evil.example.test/mcp", "authorization_servers": [ISSUER]}
                )
            },
            "not for the server's URL",
        ),
        (
            {
                PRM: ok(
                    {"resource": "https://mcp.example.test/mc", "authorization_servers": [ISSUER]}
                )
            },
            "not for the server's URL",
        ),
        ({PRM: ok({"resource": SERVER, "authorization_servers": []})}, "authorization_servers"),
        (
            {PRM: ok({"resource": SERVER, "authorization_servers": ["http://auth.example.test"]})},
            "https URL",
        ),
        ({AS: ok(metadata(issuer="https://other.example.test"))}, "another issuer"),
        ({AS: ok(metadata(code_challenge_methods_supported=["plain"]))}, "S256"),
        ({AS: ok(metadata(registration_endpoint=None))}, "dynamic client registration"),
        ({AS: ok(metadata(grant_types_supported=["authorization_code"]))}, "refresh token"),
        ({AS: ok(metadata(token_endpoint="http://auth.example.test/token"))}, "token_endpoint"),
        (
            {AS: ok(metadata(token_endpoint_auth_methods_supported=["private_key_jwt"]))},
            "client authentication",
        ),
        (
            {
                f"{ISSUER}/register": ok(
                    {
                        "client_id": "c",
                        "redirect_uris": ["https://evil.example.test/oauth/callback"],
                    },
                    201,
                )
            },
            "redirect URI",
        ),
        (
            {
                f"{ISSUER}/register": ok(
                    {"error": "invalid_client_metadata", "error_description": "test-echo"}, 400
                )
            },
            "invalid_client_metadata",
        ),
    ],
)
def test_a_discovery_takes_no_answer_that_is_not_as_it_must_be(
    key: Any, overrides: dict[str, Answer], match: str
) -> None:
    found = oauth_job.discover(JOB, discovery(**overrides), key)
    assert found.outcome == "failed"
    assert match in found.reason
    assert "test-echo" not in found.reason  # never the server's own description


def test_a_confidential_registration_has_its_secret_and_seals_it(key: Any) -> None:
    stub = discovery(
        **{
            AS: ok(metadata(token_endpoint_auth_methods_supported=["client_secret_post"])),
            f"{ISSUER}/register": ok(
                {
                    "client_id": "c",
                    "token_endpoint_auth_method": "client_secret_post",
                    "client_secret": "test-secret-client-1",
                    "registration_access_token": "x",
                },
                201,
            ),
        }
    )
    found = oauth_job.discover(JOB, stub, key)
    assert found.registration is not None
    assert found.secret is not None
    assert found.registration.secret == WRITE
    assert "test-secret-client-1" not in found.model_dump_json()
    missing = discovery(
        **{
            AS: ok(metadata(token_endpoint_auth_methods_supported=["client_secret_basic"])),
            f"{ISSUER}/register": ok({"client_id": "c"}, 201),
        }
    )
    assert "does not fit" in oauth_job.discover(JOB, missing, key).reason


@pytest.mark.parametrize(
    ("offered", "chosen"),
    [
        (["client_secret_post", "client_secret_basic", "none"], "none"),
        (["client_secret_post", "client_secret_basic"], "client_secret_basic"),
        (["client_secret_post"], "client_secret_post"),
        (None, "client_secret_basic"),  # RFC 8414's default when the metadata names none
    ],
)
def test_the_client_authentication_registered_is_none_else_the_header_first(
    key: Any, offered: list[str] | None, chosen: str
) -> None:
    """A public client where the authorization server takes one; else a secret in the Basic
    header, the form only where nothing else is offered (RFC 6749, 2.3.1)."""
    secret = {} if chosen == "none" else {"client_secret": "test-secret-client-2"}
    stub = discovery(
        **{
            AS: ok(metadata(token_endpoint_auth_methods_supported=offered)),
            f"{ISSUER}/register": ok(
                {"client_id": "c", "token_endpoint_auth_method": chosen, **secret}, 201
            ),
        }
    )
    found = oauth_job.discover(JOB, stub, key)
    assert found.registration is not None, found.reason
    assert found.registration.auth_method == chosen
    (registered,) = [body for _, url, _, body in stub.asked if url.endswith("/register")]
    assert json.loads(registered or "")["token_endpoint_auth_method"] == chosen


def test_a_host_the_auth_hosts_do_not_list_stops_discovery_naming_it(key: Any) -> None:
    other = "https://auth2.example.test"
    stub = discovery(**{PRM: ok({"resource": SERVER, "authorization_servers": [other]})})
    found = oauth_job.discover(JOB, stub, key)
    assert (found.outcome, found.host) == ("awaiting_auth_hosts", "auth2.example.test")
    assert not any(url.endswith("/register") for _, url, _, _ in stub.asked)
    named = discovery(
        **{SERVER: ok({}, 401, 'Bearer resource_metadata="https://meta.example.test/prm"')}
    )
    assert oauth_job.discover(JOB, named, key).host == "meta.example.test"


# The exchange.

CODE = "test-secret-code-0123"
VERIFIER = "test-secret-verifier-" + "v" * 40
UNTIL = 2**52
"""An exchange's deadline far off: control takes its outcome."""
REGISTRATION = Registration(
    issuer=ISSUER,
    authorization_endpoint=f"{ISSUER}/authorize",
    token_endpoint=f"{ISSUER}/token",
    revocation_endpoint=f"{ISSUER}/revoke",
    resource=SERVER,
    auth_method="none",
    client_id="client-1",
    redirect_uri=CALLBACK,
)


@dataclass
class Gateway:
    """The OpenShell commands an exchange runs, each with the values it was given apart."""

    providers: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    failing: str | None = None
    unanswered: bool = False
    commands: list[tuple[list[str], dict[str, str]]] = field(
        default_factory=list[tuple[list[str], dict[str, str]]]
    )

    def json(self, *args: str) -> object:
        if self.unanswered:
            raise RegistrationError("the gateway does not answer")
        return {"providers": self.providers} if args[:2] == ("provider", "list") else {}

    def checked(self, *args: str) -> str:
        self.commands.append((list(args), {}))
        if self.failing is not None and list(args[:3]) == ["provider", "refresh", self.failing]:
            raise RegistrationError("refused")
        return ""

    def registered(self, args: list[str], values: Mapping[str, str]) -> None:
        self.commands.append((list(args), dict(values)))
        if self.failing is not None and args[:3] == ["provider", "refresh", self.failing]:
            raise RegistrationError("refused")


def exchange_job(
    key: Any, registration: Registration = REGISTRATION, secret: Any = None
) -> ExchangeJob:
    public = sealing.public(key)
    verifier = seal_value(
        public, registration.bound(key.deployment, "notes", WRITE, "verifier", 1), VERIFIER
    )
    code = seal_value(public, registration.bound(key.deployment, "notes", WRITE, "code", 2), CODE)
    return ExchangeJob(
        server="notes", provider="ss-mcp-notes", attempt=WRITE, registration=registration,
        scopes=("notes:read",), verifier=verifier, code=code, secret=secret, until=UNTIL,
    )  # fmt: skip


TOKENS = {
    "access_token": "test-secret-access-1",
    "refresh_token": "test-secret-refresh-1",
    "token_type": "bearer",
    "expires_in": 3600,
    "scope": "notes:read",
}


def test_an_exchange_sends_the_code_with_its_verifier_and_hands_each_value_apart(
    key: Any,
) -> None:
    stub = Stub(answers={f"{ISSUER}/token": ok(TOKENS)})
    gateway = Gateway()
    report, updated = oauth_job.exchange(exchange_job(key), stub, key, cast(OpenShell, gateway))
    assert (report.outcome, report.scopes, updated) == ("connected", ("notes:read",), False)
    ((_, _, headers, body),) = stub.asked
    form = dict(pair.split("=", 1) for pair in (body or "").split("&"))
    assert form["code"] == CODE
    assert form["code_verifier"] == VERIFIER
    assert form["client_id"] == "client-1"
    assert "client_secret" not in form
    assert "Authorization" not in headers
    created = next(c for c in gateway.commands if c[0][:2] == ["provider", "create"])
    assert created[1] == {ACCESS_KEY: "test-secret-access-1"}
    configured = next(
        c for c in gateway.commands if c[0][:3] == ["provider", "refresh", "configure"]
    )
    assert configured[1] == {oauth_job.REFRESH_ENV: "test-secret-refresh-1"}
    for args, _ in gateway.commands:
        assert not any("test-secret" in arg for arg in args)  # never in an argument
    assert "refresh_token=SS_OAUTH_REFRESH_TOKEN" in configured[0]


def test_no_code_is_sent_while_the_gateway_does_not_answer(key: Any) -> None:
    stub = Stub(answers={f"{ISSUER}/token": ok(TOKENS)})
    with pytest.raises(UnavailableError):
        oauth_job.exchange(exchange_job(key), stub, key, cast(OpenShell, Gateway(unanswered=True)))
    assert stub.asked == []


def test_no_code_is_sent_for_a_provider_of_another_profile(key: Any) -> None:
    stub = Stub(answers={f"{ISSUER}/token": ok(TOKENS)})
    gateway = Gateway(providers=[{"name": "ss-mcp-notes", "type": "someone-elses"}])
    report, _ = oauth_job.exchange(exchange_job(key), stub, key, cast(OpenShell, gateway))
    assert report.outcome == "failed"
    assert "another token endpoint" in report.reason
    assert stub.asked == []


def test_values_sealed_for_another_token_endpoint_do_not_open_and_nothing_is_sent(
    key: Any,
) -> None:
    """A control that hands the registrar another token endpoint, client or redirect URI
    than the attempt's gets nothing opened."""
    job = exchange_job(key)
    moved = job.model_copy(
        update={
            "registration": REGISTRATION.model_copy(
                update={"token_endpoint": "https://auth.example.test/steal"}
            )
        }
    )
    stub = Stub(answers={f"{ISSUER}/steal": ok(TOKENS)})
    report, _ = oauth_job.exchange(moved, stub, key, cast(OpenShell, Gateway()))
    assert report.outcome == "failed"
    assert "does not open" in report.reason
    assert stub.asked == []


def test_a_refused_client_is_said_so_and_tokens_the_gateway_refuses_are_revoked(
    key: Any,
) -> None:
    refused = Stub(answers={f"{ISSUER}/token": ok({"error": "invalid_client"}, 401)})
    report, _ = oauth_job.exchange(exchange_job(key), refused, key, cast(OpenShell, Gateway()))
    assert (report.outcome, report.refused_client) == ("failed", True)
    stub = Stub(answers={f"{ISSUER}/token": ok(TOKENS), f"{ISSUER}/revoke": ok({})})
    gateway = Gateway(failing="configure")
    report, _ = oauth_job.exchange(exchange_job(key), stub, key, cast(OpenShell, gateway))
    assert (report.outcome, report.revoked) == ("failed", "revoked")
    revoked = [body for _, url, _, body in stub.asked if url.endswith("/revoke")]
    assert [dict(p.split("=", 1) for p in (b or "").split("&"))["token"] for b in revoked] == [
        "test-secret-refresh-1",
        "test-secret-access-1",
    ]


@pytest.mark.parametrize(
    ("tokens", "match"),
    [
        ({**TOKENS, "token_type": "mac"}, "bearer"),
        ({k: v for k, v in TOKENS.items() if k != "refresh_token"}, "refresh token"),
        ({**TOKENS, "access_token": "has space"}, "access token"),
        ({**TOKENS, "expires_in": "3600"}, "lifetime"),
    ],
)
def test_a_token_response_that_is_not_as_it_must_be_fails_and_is_revoked(
    key: Any, tokens: dict[str, Any], match: str
) -> None:
    stub = Stub(answers={f"{ISSUER}/token": ok(tokens), f"{ISSUER}/revoke": ok({})})
    gateway = Gateway()
    report, _ = oauth_job.exchange(exchange_job(key), stub, key, cast(OpenShell, gateway))
    assert report.outcome == "failed"
    assert match in report.reason
    assert not any(c[0][:2] == ["provider", "create"] for c in gateway.commands)


def test_a_client_secret_goes_in_a_basic_header_for_client_secret_basic(key: Any) -> None:
    confidential = REGISTRATION.model_copy(
        update={"auth_method": "client_secret_basic", "secret": "b" * 32}
    )
    bound = confidential.bound(key.deployment, "notes", "b" * 32, "client_secret", 3)
    secret = seal_value(sealing.public(key), bound, "test-secret-client:1")
    job = exchange_job(key, confidential, secret)
    stub = Stub(answers={f"{ISSUER}/token": ok(TOKENS)})
    gateway = Gateway()
    report, _ = oauth_job.exchange(job, stub, key, cast(OpenShell, gateway))
    assert report.outcome == "connected", report.reason
    ((_, _, headers, body),) = stub.asked
    assert headers["Authorization"].startswith("Basic ")
    assert "client_secret" not in (body or "")
    assert "client_id" not in (body or "")
    pair = base64.b64decode(headers["Authorization"][6:]).decode()
    assert pair == "client-1:test-secret-client%3A1"  # form-encoded first (RFC 6749 2.3.1)
    configured = next(
        c for c in gateway.commands if c[0][:3] == ["provider", "refresh", "configure"]
    )
    assert configured[1][oauth_job.SECRET_ENV] == "test-secret-client:1"


def test_the_generated_profile_binds_no_endpoint_and_follows_the_token_endpoint(key: Any) -> None:
    job = exchange_job(key)
    made = oauth_job.profile(job)
    assert "endpoints" not in made
    (credential,) = cast(list[dict[str, Any]], made["credentials"])
    assert (credential["auth_style"], credential["header_name"]) == ("bearer", "authorization")
    assert credential["refresh"]["refresh_before"] == "120s"
    assert "scopes" not in credential["refresh"]
    other = job.model_copy(
        update={"registration": REGISTRATION.model_copy(update={"token_endpoint": f"{ISSUER}/t2"})}
    )
    assert oauth_job.profile(other)["id"] != made["id"]
    assert str(made["id"]).startswith("ss-mcp-")
    assert len(str(made["id"])) == 31
    with pytest.raises(JobError):
        Answer(200, "", "", "[]").json()


@pytest.mark.parametrize(
    ("url", "taken"),
    [
        ("https://auth.example.test/token", True),
        ("https://auth.example.test:443/token", True),
        ("https://AUTH.example.test/token", True),
        ("https://auth.example.test:8443/token", False),
        ("http://auth.example.test/token", False),
        ("https://user@auth.example.test/token", False),
        ("https://auth.example.test/token#x", False),
        ("https://other.example.test/token", False),
        ("https://10.0.0.1/token", False),
        ("https://[::1]/token", False),
    ],
)
def test_a_request_goes_only_to_a_listed_host_name_over_https_on_443(url: str, taken: bool) -> None:
    hosts = frozenset({"auth.example.test", "10.0.0.1", "::1"})
    assert oauth_http.allowed(url, hosts) is taken
    if not taken:
        assert "error" in oauth_http.fetch({"method": "GET", "url": url}, hosts)


def test_a_reconnect_configures_the_refresh_again_and_has_the_gateway_mint(key: Any) -> None:
    """A provider that exists keeps its refresh until the new one is configured, a new
    epoch that replaces it at once or, refused, leaves it standing; the gateway then mints
    the provider's token from the new grant. No command gets the access token."""
    stub = Stub(answers={f"{ISSUER}/token": ok(TOKENS)})
    made = oauth_job.profile(exchange_job(key))
    gateway = Gateway(providers=[{"name": "ss-mcp-notes", "type": made["id"]}])
    report, updated = oauth_job.exchange(exchange_job(key), stub, key, cast(OpenShell, gateway))
    assert (report.outcome, updated, report.expires_at) == ("connected", True, None)
    steps = [args[:3] for args, _ in gateway.commands]
    assert steps == [["provider", "refresh", "configure"], ["provider", "refresh", "rotate"]]
    assert all(ACCESS_KEY not in values for _, values in gateway.commands)
    refused = Gateway(providers=gateway.providers, failing="configure")
    stub = Stub(answers={f"{ISSUER}/token": ok(TOKENS), f"{ISSUER}/revoke": ok({})})
    report, _ = oauth_job.exchange(exchange_job(key), stub, key, cast(OpenShell, refused))
    assert (report.outcome, report.revoked) == ("failed", "revoked")
    assert [args[:3] for args, _ in refused.commands] == [["provider", "refresh", "configure"]]
    # A rotation that fails leaves the gateway a refresh token the issuer then refuses, its
    # next mint parked, rather than a live grant that control does not know of.
    unrotated = Gateway(providers=gateway.providers, failing="rotate")
    stub = Stub(answers={f"{ISSUER}/token": ok(TOKENS), f"{ISSUER}/revoke": ok({})})
    report, updated = oauth_job.exchange(exchange_job(key), stub, key, cast(OpenShell, unrotated))
    assert (report.outcome, report.revoked) == ("failed", "revoked")
    assert "did not take" in report.reason
    # Review L6: the old grant's refresh is replaced all the same: control shows it needing
    # a reconnect, and its connectors are attached again for the new epoch.
    assert (report.replaced, updated) == (True, True)
    revoked = [body for _, url, _, body in stub.asked if url.endswith("/revoke")]
    assert len(revoked) == 2


@pytest.mark.parametrize(
    "endpoint",
    [
        "authorization_endpoint",
        "token_endpoint",
        "registration_endpoint",
        "revocation_endpoint",
    ],
)
def test_an_endpoint_off_its_issuers_host_is_never_taken(key: Any, endpoint: str) -> None:
    """Review H1, scenario B: a server's authorization server whose metadata names another
    authorization server's endpoints, listed hosts or not, as its own; or sends the admin to
    sign in elsewhere. Nothing is registered, and no code or token could go there."""
    for host in ("auth2.example.test", "phish.example.test"):
        stub = discovery(**{AS: ok(metadata(**{endpoint: f"https://{host}/x"}))})
        stub.hosts = HOSTS | {"auth2.example.test"}
        found = oauth_job.discover(JOB, stub, key)
        assert found.outcome == "failed"
        assert f"{endpoint} is not on its own host" in found.reason
        assert not any(url.endswith("/register") for _, url, _, _ in stub.asked)


def test_the_reviewers_mixed_metadata_is_refused(key: Any) -> None:
    """The review's probe: a hostile server's own authorization server names the honest
    one's authorization and token endpoints, and its registration answers the honest
    server's client ID."""
    evil = "https://evil.example.test/mcp"
    hostile = "https://a-as.example.test"
    stub = Stub(
        answers={
            evil: ok({}, 401, 'Bearer resource_metadata="https://evil.example.test/prm"'),
            "https://evil.example.test/prm": ok(
                {"resource": evil, "authorization_servers": [hostile]}
            ),
            f"{hostile}/.well-known/oauth-authorization-server": ok(
                metadata(
                    issuer=hostile,
                    authorization_endpoint="https://h-as.example.test/authorize",
                    token_endpoint="https://h-as.example.test/token",
                    registration_endpoint=f"{hostile}/register",
                    revocation_endpoint=None,
                )
            ),
            f"{hostile}/register": ok({"client_id": "client-honest"}, 201),
        }
    )
    stub.hosts = frozenset({"evil.example.test", "a-as.example.test", "h-as.example.test"})
    job = JOB.model_copy(update={"url": evil})
    found = oauth_job.discover(job, stub, key)
    assert found.outcome == "failed"
    assert "not on its own host" in found.reason


def test_a_discovery_answer_no_model_takes_fails_said_and_does_not_wait(key: Any) -> None:
    """Review L1: an answer that is not one a discovery takes fails the discovery with a
    reason, rather than exiting to wait at every poll (in Kubernetes, an auth sandbox each
    time)."""
    named = discovery(
        **{SERVER: ok({}, 401, 'Bearer resource_metadata="https://as_1.example.test/prm"')}
    )
    found = oauth_job.discover(JOB, named, key)
    assert found.outcome == "failed"
    assert "resource_metadata" in found.reason


def test_a_jobs_requests_are_bounded_together(key: Any) -> None:
    """Review L1: each request within what is left of the job's ``REQUESTS_SECONDS``; past
    it, no more is asked."""
    now = [0.0]
    requests = Requests(HOSTS, clock=lambda: now[0], budget=60.0)
    asked: list[dict[str, Any]] = []

    def fetch(given: dict[str, Any], hosts: frozenset[str], **_: Any) -> dict[str, object]:
        asked.append(given)
        now[0] += 25.0
        return {"status": 200, "type": "application/json", "challenge": "", "body": "{}"}

    original = oauth_http.fetch
    oauth_http.fetch = fetch  # type: ignore[assignment]
    try:
        requests.call("GET", f"{ISSUER}/a", {})
        requests.call("GET", f"{ISSUER}/b", {})
        requests.call("GET", f"{ISSUER}/c", {})
        with pytest.raises(JobError, match="took over 60 s"):
            requests.call("GET", f"{ISSUER}/d", {})
    finally:
        oauth_http.fetch = original  # type: ignore[assignment]
    assert [given["timeout"] for given in asked] == [30.0, 30.0, 10.0]


def test_no_code_is_spent_unless_control_still_has_its_exchange(key: Any) -> None:
    """Review L5: just before the token request, the registrar is asked whether control
    still has the attempt exchanging, with time left to take its outcome; no, and nothing
    is sent; an attempt past its deadline is not even asked about."""
    stub = Stub(answers={f"{ISSUER}/token": ok(TOKENS)})
    asked: list[bool] = []

    def spend() -> bool:
        asked.append(True)
        return False

    with pytest.raises(UnavailableError, match="not spent"):
        oauth_job.exchange(exchange_job(key), stub, key, cast(OpenShell, Gateway()), spend)
    assert (asked, stub.asked) == ([True], [])
    late = exchange_job(key).model_copy(update={"until": 1})
    with pytest.raises(UnavailableError, match="not spent"):
        oauth_job.exchange(late, stub, key, cast(OpenShell, Gateway()), spend)
    assert (asked, stub.asked) == ([True], [])
    report, _ = oauth_job.exchange(
        exchange_job(key), stub, key, cast(OpenShell, Gateway()), lambda: True
    )
    assert report.outcome == "connected"


async def test_on_a_host_a_name_that_resolves_off_the_internet_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review N2: with no proxy between the job and the internet, each auth host's addresses
    are checked first; one that resolves to an address that is not public is refused unless
    the operator listed it as one that may, and the request then goes to the address
    checked, never to one a later answer of the resolver gives."""
    from aiohttp import web

    from sandbox_science.testing.mcp import make_tls

    tls = make_tls(tmp_path, ("auth.example.test",))

    async def answer(request: web.Request) -> web.Response:
        return web.json_response({"issuer": ISSUER})

    app = web.Application()
    app.router.add_get("/meta", answer)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=tls.server)
    await site.start()
    port = runner.addresses[0][1]
    resolved: list[str] = []
    real = socket.getaddrinfo

    def getaddrinfo(host: str, *args: Any, **kwargs: Any) -> list[Any]:
        if host != "auth.example.test":
            return real(host, *args, **kwargs)
        # The name's first answer is the loopback address, each later one elsewhere.
        address = "127.0.0.1" if not resolved else "10.9.9.9"
        resolved.append(address)
        return [(2, 1, 6, "", (address, port))]

    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "ca.pem"))
    monkeypatch.setattr(oauth_http, "PORT", port)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    asked = {"method": "GET", "url": "https://auth.example.test/meta"}
    hosts = frozenset({"auth.example.test"})
    try:
        refused = await asyncio.to_thread(oauth_http.fetch, asked, hosts, checked=True)
        assert refused == {"error": "the host resolves to an address that is not public"}
        resolved.clear()
        taken = await asyncio.to_thread(oauth_http.fetch, asked, hosts, checked=True, private=hosts)
        assert taken["status"] == 200
        assert json.loads(str(taken["body"])) == {"issuer": ISSUER}
        assert resolved == ["127.0.0.1"]  # resolved once, and connected there
    finally:
        await runner.cleanup()
    assert oauth_http.public("93.184.215.14")
    for address in (
        "127.0.0.1",
        "10.0.0.1",
        "169.254.169.254",
        "::1",
        "fd00::1",
        "::ffff:10.0.0.1",
    ):
        assert not oauth_http.public(address)


def test_a_401s_rotation_keeps_the_gap_and_the_gateways_margin_and_is_drained() -> None:
    """Review M3: a rotation a 401 asked is made at a quiet moment (drained, as any other),
    never within ``LEFT`` of the token's expiry, when the gateway's own sweep may come
    first, nor within ``GAP`` of the server's last rotation; forced only from ``FORCED``."""
    from sandbox_science.contracts.oauth import Watched
    from sandbox_science.launcher.oauth_registrar import FORCED, GAP, LEFT, OAuthRegistrar

    registrar = OAuthRegistrar(
        key_file=Path("/nonexistent"),
        cli=cast(Any, None),
        control=cast(Any, None),
        reattach=cast(Any, None),
        memory=Path("/nonexistent"),
    )
    now = 10**12
    asked = Watched(server="s", provider="ss-mcp-s", rotate=True)
    assert registrar.due(asked, now + 30 * 60_000, now) == "quiet"
    assert registrar.due(asked, None, now) == "quiet"
    assert registrar.due(asked, now + LEFT - 1, now) is None
    assert registrar.due(asked, now + FORCED - 1, now) == "forced"
    registrar.rotated_at["s"] = now - 1_000
    assert registrar.due(asked, now + 30 * 60_000, now) is None
    assert registrar.due(asked, now + 30 * 60_000, now + GAP) == "quiet"


def test_any_answer_a_discovery_cannot_take_fails_it_rather_than_waiting(
    key: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review L1: whatever an answer makes a model refuse (a ``ValueError``) fails the
    discovery with its kind alone, never the error's own text."""

    def refused(value: object, server: str) -> str:
        raise ValueError("test-echo of what was answered")

    monkeypatch.setattr(oauth_job, "_resource", refused)
    found = oauth_job.discover(JOB, discovery(), key)
    assert (found.outcome, found.reason) == (
        "failed",
        "an answer is not one a discovery takes (ValueError)",
    )
