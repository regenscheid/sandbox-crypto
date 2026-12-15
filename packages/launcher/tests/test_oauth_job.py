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

import base64
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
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
CALLBACK = "https://ws.example.test/oauth/callback"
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
    stub = discovery(**{AS: ok(metadata(token_endpoint="https://tokens.example.test/token"))})
    found = oauth_job.discover(JOB, stub, key)
    assert (found.outcome, found.host) == ("awaiting_auth_hosts", "tokens.example.test")
    assert not any(url.endswith("/register") for _, url, _, _ in stub.asked)
    named = discovery(
        **{SERVER: ok({}, 401, 'Bearer resource_metadata="https://meta.example.test/prm"')}
    )
    assert oauth_job.discover(JOB, named, key).host == "meta.example.test"


# The exchange.

CODE = "test-secret-code-0123"
VERIFIER = "test-secret-verifier-" + "v" * 40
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
        scopes=("notes:read",), verifier=verifier, code=code, secret=secret,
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
    report, _ = oauth_job.exchange(exchange_job(key), stub, key, cast(OpenShell, unrotated))
    assert (report.outcome, report.revoked) == ("failed", "revoked")
    assert "did not take" in report.reason
    revoked = [body for _, url, _, body in stub.asked if url.endswith("/revoke")]
    assert len(revoked) == 2


def test_an_authorization_endpoint_on_an_unlisted_host_waits_for_the_operator(key: Any) -> None:
    """No server's metadata sends the admin's browser to sign in on a host the operator did
    not list."""
    stub = discovery(
        **{AS: ok(metadata(authorization_endpoint="https://phish.example.test/authorize"))}
    )
    found = oauth_job.discover(JOB, stub, key)
    assert (found.outcome, found.host) == ("awaiting_auth_hosts", "phish.example.test")
    assert not any(url.endswith("/register") for _, url, _, _ in stub.asked)
