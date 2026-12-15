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
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qsl

import pytest

from sandbox_science.contracts import sealing
from sandbox_science.contracts.oauth import (
    ACCESS_KEY,
    DiscoveryJob,
    Exchanged,
    ExchangeJob,
    Refreshed,
    Registration,
    Revoke,
    Watched,
    open_value,
    seal_value,
)
from sandbox_science.launcher import oauth_http, oauth_job
from sandbox_science.launcher.access_provider import OpenShell, RegistrationError
from sandbox_science.launcher.config import LauncherError
from sandbox_science.launcher.oauth_job import Answer, JobError, Requests, UnavailableError

SERVER = "https://mcp.example.test/mcp"
ISSUER = "https://auth.example.test"
CALLBACK = "https://ws.example.test/oauth/callback/notes/ssssssssssssssssssssss"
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
        if self.failing is not None and args[1:2] == (self.failing,):
            raise RegistrationError("refused")
        return ""

    def registered(self, args: list[str], values: Mapping[str, str]) -> None:
        self.commands.append((list(args), dict(values)))
        if self.failing is not None and args[1:2] == [self.failing]:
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
    # Lab F22 gave an expiry to ``update`` alone: the create names none.
    assert not any(arg.startswith("--credential-expires-at") for arg in created[0])
    # No gateway refresh: the refresh token is sealed for control, opened by this key alone.
    assert not any(c[0][:2] == ["provider", "refresh"] for c in gateway.commands)
    assert report.refresh is not None
    bound = REGISTRATION.bound(
        key.deployment, "notes", report.refresh.write, "refresh_token", report.refresh.sealed_at
    )
    assert open_value(key, report.refresh, bound) == "test-secret-refresh-1"
    assert "test-secret-refresh-1" not in report.model_dump_json()
    for args, values in gateway.commands:
        assert not any("test-secret" in arg for arg in args)  # never in an argument
        assert "test-secret-refresh-1" not in values.values()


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
    assert "another profile" in report.reason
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


def test_a_refused_client_is_said_so_and_a_grant_the_gateway_refuses_is_handed_over(
    key: Any,
) -> None:
    """A grant issued that the gateway does not take is reported sealed, for control to
    queue for revocation, retried as a disconnect's (review L-5), not revoked once here."""
    refused = Stub(answers={f"{ISSUER}/token": ok({"error": "invalid_client"}, 401)})
    report, _ = oauth_job.exchange(exchange_job(key), refused, key, cast(OpenShell, Gateway()))
    assert (report.outcome, report.refused_client) == ("failed", True)
    stub = Stub(answers={f"{ISSUER}/token": ok(TOKENS), f"{ISSUER}/revoke": ok({})})
    gateway = Gateway(failing="create")
    report, _ = oauth_job.exchange(exchange_job(key), stub, key, cast(OpenShell, gateway))
    assert (report.outcome, report.revoked) == ("failed", None)
    assert report.refresh is not None
    bound = REGISTRATION.bound(
        key.deployment, "notes", report.refresh.write, "refresh_token", report.refresh.sealed_at
    )
    assert open_value(key, report.refresh, bound) == "test-secret-refresh-1"
    assert not any(url.endswith("/revoke") for _, url, _, _ in stub.asked)


@pytest.mark.parametrize(
    ("tokens", "match"),
    [
        ({**TOKENS, "token_type": "mac"}, "bearer"),
        ({k: v for k, v in TOKENS.items() if k != "refresh_token"}, "refresh token"),
        ({**TOKENS, "access_token": "has space"}, "access token"),
        ({**TOKENS, "expires_in": "soon"}, "lifetime"),
        ({**TOKENS, "expires_in": -1}, "lifetime"),
        ({**TOKENS, "refresh_token": "x" * 8193}, "refresh token"),
    ],
)
def test_a_token_response_that_is_not_as_it_must_be_fails_and_is_revoked(
    key: Any, tokens: dict[str, Any], match: str
) -> None:
    """One whose refresh token can be kept hands it over sealed, for control to queue for
    revocation; one whose cannot has what it issued revoked at once."""
    stub = Stub(answers={f"{ISSUER}/token": ok(tokens), f"{ISSUER}/revoke": ok({})})
    gateway = Gateway()
    report, _ = oauth_job.exchange(exchange_job(key), stub, key, cast(OpenShell, gateway))
    assert report.outcome == "failed"
    assert match in report.reason
    assert not any(c[0][:2] == ["provider", "create"] for c in gateway.commands)
    revoked = [body for _, url, _, body in stub.asked if url.endswith("/revoke")]
    if report.refresh is None:
        assert revoked  # nothing kept: what was issued is revoked here
    else:
        assert revoked == []  # handed over: control queues it


@pytest.mark.parametrize(
    ("lifetime", "seconds"),
    [(3600, 3600), (3600.9, 3600), ("3600", 3600), (None, None)],
)
def test_a_lifetime_is_taken_as_servers_send_it(
    key: Any, lifetime: object, seconds: int | None
) -> None:
    """``expires_in`` as a number of seconds, an integer, a finite number or digits, and a
    response that names no type taken as a bearer token's."""
    answered = {k: v for k, v in TOKENS.items() if k not in ("expires_in", "token_type")}
    if lifetime is not None:
        answered["expires_in"] = lifetime
    stub = Stub(answers={f"{ISSUER}/token": ok(answered)})
    before = int(time.time() * 1000)
    report, _ = oauth_job.exchange(exchange_job(key), stub, key, cast(OpenShell, Gateway()))
    assert report.outcome == "connected"
    if seconds is None:
        assert report.expires_at is None
    else:
        assert report.expires_at is not None
        assert before + seconds * 1000 <= report.expires_at <= before + seconds * 1000 + 5_000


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
    # The client secret goes to the token endpoint alone, never to the gateway.
    assert all("test-secret-client:1" not in values.values() for _, values in gateway.commands)


def test_the_generated_profile_binds_no_endpoint_and_keeps_one_placeholder(key: Any) -> None:
    """MC-57, option C, as lab F22 found 0.1.12: a stable placeholder, which the registrar's
    updates keep for the running processes, and the ``external`` refresh, the registrar's,
    since OpenShell's lint refuses a stable placeholder with a refresh of the gateway's."""
    job = exchange_job(key)
    made = oauth_job.profile(job)
    assert "endpoints" not in made
    (credential,) = cast(list[dict[str, Any]], made["credentials"])
    assert (credential["auth_style"], credential["header_name"]) == ("bearer", "authorization")
    assert credential["stable_placeholder"] is True
    assert credential["refresh"] == {"strategy": "external"}
    assert made["id"] == oauth_job.profile_id("notes")
    other = job.model_copy(
        update={"registration": REGISTRATION.model_copy(update={"token_endpoint": f"{ISSUER}/t2"})}
    )
    assert oauth_job.profile(other)["id"] == made["id"]  # the server's, whatever its client
    assert oauth_job.profile(job.model_copy(update={"server": "other"}))["id"] != made["id"]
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


def test_a_reconnect_updates_the_provider_and_leaves_the_old_grant_to_control(key: Any) -> None:
    """MC-58, option C: a provider that exists has its access token updated onto its
    stable placeholder; the old grant is control's to queue for revocation (review L-5), so
    the job opens and revokes none of it; no command gets a refresh token."""
    stub = Stub(answers={f"{ISSUER}/token": ok(TOKENS), f"{ISSUER}/revoke": ok({})})
    made = oauth_job.profile(exchange_job(key))
    gateway = Gateway(providers=[{"name": "ss-mcp-notes", "type": made["id"]}])
    old = seal_value(
        sealing.public(key),
        REGISTRATION.bound(key.deployment, "notes", "b" * 32, "refresh_token", 3),
        "test-secret-refresh-old",
    )
    job = exchange_job(key).model_copy(update={"refresh": old})
    report, updated = oauth_job.exchange(job, stub, key, cast(OpenShell, gateway))
    assert (report.outcome, updated) == ("connected", True)
    ((args, values),) = gateway.commands
    assert report.expires_at is not None
    assert args == [
        "provider", "update", "ss-mcp-notes", "--credential", ACCESS_KEY,
        "--credential-expires-at", f"{ACCESS_KEY}={instant(report.expires_at)}", "--wait",
    ]  # fmt: skip
    assert values == {ACCESS_KEY: "test-secret-access-1"}
    assert not any(url.endswith("/revoke") for _, url, _, _ in stub.asked)
    # The gateway refusing the new token keeps the old grant, and hands the new one over to
    # be queued for revocation.
    refused = Gateway(providers=gateway.providers, failing="update")
    stub = Stub(answers={f"{ISSUER}/token": ok(TOKENS), f"{ISSUER}/revoke": ok({})})
    report, updated = oauth_job.exchange(job, stub, key, cast(OpenShell, refused))
    assert (report.outcome, report.revoked, updated) == ("failed", None, False)
    assert report.refresh is not None
    assert not any(url.endswith("/revoke") for _, url, _, _ in stub.asked)


def test_a_new_grant_is_handed_over_to_keep_before_anything_else(key: Any) -> None:
    """Review L-2: once the token response holds a refresh token, it is sealed and handed
    to the registrar to keep, in the report control is to be told should the job go no
    further, before the gateway is touched; a registrar that does not keep it has what was
    issued revoked, so that no grant is left that control does not know of."""
    stub = Stub(answers={f"{ISSUER}/token": ok(TOKENS), f"{ISSUER}/revoke": ok({})})
    gateway = Gateway()
    handed: list[tuple[Exchanged, int]] = []

    def keep(report: Exchanged) -> bool:
        handed.append((report, len(gateway.commands)))
        return True

    job = exchange_job(key)
    report, _ = oauth_job.exchange(job, stub, key, cast(OpenShell, gateway), keep=keep)
    ((kept, commands),) = handed
    assert commands == 0  # before the provider is made
    assert (kept.outcome, kept.refresh) == ("failed", report.refresh)
    assert report.outcome == "connected"
    stub = Stub(answers={f"{ISSUER}/token": ok(TOKENS), f"{ISSUER}/revoke": ok({})})
    gateway = Gateway()
    report, _ = oauth_job.exchange(job, stub, key, cast(OpenShell, gateway), keep=lambda _: False)
    assert (report.outcome, report.revoked, report.refresh) == ("failed", "revoked", None)
    assert not any(c[0][:2] == ["provider", "create"] for c in gateway.commands)
    revoked = [body for _, url, _, body in stub.asked if url.endswith("/revoke")]
    tokens = [dict(p.split("=", 1) for p in (b or "").split("&"))["token"] for b in revoked]
    assert tokens == ["test-secret-refresh-1", "test-secret-access-1"]
    # A refresh alike: handed over before the provider is updated; not kept, revoked.
    held = watched(key)
    refreshed: list[tuple[Refreshed, int]] = []
    gateway = Gateway()

    def keeps(report: Refreshed) -> bool:
        refreshed.append((report, len(gateway.commands)))
        return True

    stub = Stub(answers={f"{ISSUER}/token": ok(TOKENS)})
    said, _ = oauth_job.refresh(held, stub, key, cast(OpenShell, gateway), keep=keeps)
    ((kept_refresh, commands),) = refreshed
    assert commands == 0
    assert (kept_refresh.spent, kept_refresh.refresh) == (held.refresh.write, said.refresh)
    stub = Stub(answers={f"{ISSUER}/token": ok(TOKENS), f"{ISSUER}/revoke": ok({})})
    said, updated = oauth_job.refresh(
        held, stub, key, cast(OpenShell, Gateway()), keep=lambda _: False
    )
    assert (said.outcome, said.failure, updated) == ("failed", "invalid_grant", False)
    assert any(url.endswith("/revoke") for _, url, _, _ in stub.asked)


@pytest.mark.parametrize(
    "answered",
    [
        {**TOKENS, "expires_in": "soon"},
        {k: v for k, v in TOKENS.items() if k != "access_token"},
        {**TOKENS, "token_type": "mac"},
        {**TOKENS, "access_token": "a" * 8193},
    ],
)
def test_a_refresh_token_issued_is_kept_whatever_else_of_the_answer_is_wrong(
    key: Any, answered: dict[str, Any]
) -> None:
    """Review L-1: the server may have spent the old refresh token, so the one it issued
    in its place is sealed and reported, a failure that passes, whatever else is wrong."""
    held = watched(key)
    stub = Stub(answers={f"{ISSUER}/token": ok(answered)})
    gateway = Gateway()
    said, updated = oauth_job.refresh(held, stub, key, cast(OpenShell, gateway))
    assert (said.outcome, said.failure, updated) == ("failed", "transient", False)
    assert said.refresh is not None
    assert gateway.commands == []
    bound = REGISTRATION.bound(
        key.deployment, "notes", said.refresh.write, "refresh_token", said.refresh.sealed_at
    )
    assert open_value(key, said.refresh, bound) == "test-secret-refresh-1"


def test_a_refresh_token_too_long_to_keep_is_revoked_and_the_grant_is_for_a_reconnect(
    key: Any,
) -> None:
    long = "r" * 9000
    stub = Stub(answers={f"{ISSUER}/token": ok({**TOKENS, "refresh_token": long}),
                         f"{ISSUER}/revoke": ok({})})  # fmt: skip
    said, _ = oauth_job.refresh(watched(key), stub, key, cast(OpenShell, Gateway()))
    assert (said.outcome, said.failure, said.refresh) == ("failed", "invalid_grant", None)
    revoked = [body for _, url, _, body in stub.asked if url.endswith("/revoke")]
    assert any(long in (body or "") for body in revoked)
    assert long not in said.model_dump_json()


def instant(milliseconds: int) -> str:
    """An expiry as lab F22 gave it to ``--credential-expires-at``: RFC 3339 in UTC, to the
    second it falls in."""
    return datetime.fromtimestamp(milliseconds // 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def watched(key: Any, value: str = "test-secret-refresh-1", **changes: Any) -> Watched:
    held = seal_value(
        sealing.public(key),
        REGISTRATION.bound(key.deployment, "notes", "c" * 32, "refresh_token", 4),
        value,
    )
    return Watched(
        server="notes", provider="ss-mcp-notes", registration=REGISTRATION, refresh=held,
        expires_at=1, **changes,
    )  # fmt: skip


def test_a_refresh_installs_the_new_token_and_seals_the_one_issued_in_its_place(
    key: Any,
) -> None:
    """MC-57, option C: the ``refresh_token`` grant at the pinned token endpoint, with the
    client's authentication and ``resource``; the new access token pushed onto the stable
    placeholder, that key alone, with its expiry, ``--wait`` (lab F22); a refresh token the
    server issued in place of the old sealed for control; none issued, none kept."""
    stub = Stub(answers={f"{ISSUER}/token": ok(TOKENS)})
    gateway = Gateway()
    held = watched(key)
    said, updated = oauth_job.refresh(held, stub, key, cast(OpenShell, gateway))
    assert (said.outcome, updated, said.spent) == ("refreshed", True, held.refresh.write)
    ((_, _, _, body),) = stub.asked
    form = dict(pair.split("=", 1) for pair in (body or "").split("&"))
    assert (form["grant_type"], form["refresh_token"], form["client_id"]) == (
        "refresh_token", "test-secret-refresh-1", "client-1",
    )  # fmt: skip
    assert "scope" not in form  # the scopes granted, kept (RFC 6749, 6)
    assert dict(parse_qsl(body or ""))["resource"] == SERVER  # RFC 8707, as the exchange's
    ((args, values),) = gateway.commands
    assert said.expires_at is not None
    assert args == [
        "provider", "update", "ss-mcp-notes", "--credential", ACCESS_KEY,
        "--credential-expires-at", f"{ACCESS_KEY}={instant(said.expires_at)}", "--wait",
    ]  # fmt: skip
    assert values == {ACCESS_KEY: "test-secret-access-1"}
    assert said.refresh is not None
    bound = REGISTRATION.bound(
        key.deployment, "notes", said.refresh.write, "refresh_token", said.refresh.sealed_at
    )
    assert open_value(key, said.refresh, bound) == "test-secret-refresh-1"
    assert said.expires_at is not None
    kept = {k: v for k, v in TOKENS.items() if k != "refresh_token"}
    said, _ = oauth_job.refresh(
        watched(key), Stub(answers={f"{ISSUER}/token": ok(kept)}), key, cast(OpenShell, Gateway())
    )
    assert (said.outcome, said.refresh) == ("refreshed", None)
    # A token with no lifetime is pushed with no expiry.
    endless = Gateway()
    lifeless = {k: v for k, v in TOKENS.items() if k != "expires_in"}
    said, _ = oauth_job.refresh(
        watched(key), Stub(answers={f"{ISSUER}/token": ok(lifeless)}), key, cast(Any, endless)
    )
    assert (said.outcome, said.expires_at) == ("refreshed", None)
    ((args, _),) = endless.commands
    assert args == ["provider", "update", "ss-mcp-notes", "--credential", ACCESS_KEY, "--wait"]


def test_an_expiry_is_pushed_as_the_second_it_falls_in() -> None:
    """``--credential-expires-at`` takes RFC 3339 in UTC; the expiry is never moved later
    than the token's own."""
    assert oauth_job._instant(1_797_352_824_999) == "2026-12-15T16:40:24Z"
    assert oauth_job._instant(1_797_352_824_000) == "2026-12-15T16:40:24Z"


@pytest.mark.parametrize(
    ("answer", "failure"),
    [
        (ok({"error": "invalid_grant"}, 400), "invalid_grant"),
        (ok({"error": "invalid_client"}, 401), "invalid_client"),
        (ok({"error": "temporarily_unavailable"}, 503), "transient"),
        (ok({"token_type": "mac", "access_token": "x"}), "transient"),
    ],
)
def test_a_refresh_refused_or_in_trouble_says_why(key: Any, answer: Answer, failure: str) -> None:
    gateway = Gateway()
    held = watched(key)
    said, updated = oauth_job.refresh(
        held, Stub(answers={f"{ISSUER}/token": answer}), key, cast(OpenShell, gateway)
    )
    assert (said.outcome, said.failure, updated) == ("failed", failure, False)
    assert said.spent == held.refresh.write
    assert gateway.commands == []
    assert "test-secret" not in said.model_dump_json()


def test_a_refresh_the_gateway_does_not_take_keeps_the_token_issued_in_its_place(
    key: Any,
) -> None:
    """The server may have spent the old refresh token: the new one is kept all the same,
    and the next refresh takes it."""
    gateway = Gateway(failing="update")
    said, updated = oauth_job.refresh(
        watched(key), Stub(answers={f"{ISSUER}/token": ok(TOKENS)}), key, cast(OpenShell, gateway)
    )
    assert (said.outcome, said.failure, updated) == ("failed", "transient", False)
    assert said.refresh is not None


def test_a_revocation_revokes_the_grant_with_its_hint_or_says_why_not(key: Any) -> None:
    """MC-59, option C: the refresh token revoked at the pinned revocation endpoint with
    ``token_type_hint`` and the client's authentication; none named, a refusal, or no
    grant held, said; trouble that passes waits for the next poll."""
    grant = watched(key)
    job = Revoke(
        server="notes", provider="ss-mcp-notes", registration=REGISTRATION, refresh=grant.refresh
    )
    stub = Stub(answers={f"{ISSUER}/revoke": ok({})})
    assert oauth_job.revoke(job, stub, key).outcome == "revoked"
    ((_, url, _, body),) = stub.asked
    form = dict(pair.split("=", 1) for pair in (body or "").split("&"))
    assert (url, form["token"], form["token_type_hint"], form["client_id"]) == (
        f"{ISSUER}/revoke", "test-secret-refresh-1", "refresh_token", "client-1",
    )  # fmt: skip
    refused = oauth_job.revoke(job, Stub(answers={f"{ISSUER}/revoke": ok({}, 400)}), key)
    assert refused.outcome == "failed"
    with pytest.raises(UnavailableError):
        oauth_job.revoke(job, Stub(answers={f"{ISSUER}/revoke": ok({}, 503)}), key)
    unnamed = job.model_copy(
        update={"registration": REGISTRATION.model_copy(update={"revocation_endpoint": None})}
    )
    assert oauth_job.revoke(unnamed, Stub(), key).outcome == "not_named"
    nothing = job.model_copy(update={"refresh": None})
    assert oauth_job.revoke(nothing, Stub(), key).outcome == "none"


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

    # A proxy the environment names is not used: it would resolve and connect itself, out
    # of the check's reach (review note 4).
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "ca.pem"))
    monkeypatch.setattr(oauth_http, "PORT", port)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    asked = {"method": "GET", "url": "https://auth.example.test/meta"}
    hosts = frozenset({"auth.example.test"})
    try:
        refused = await asyncio.to_thread(oauth_http.fetch, asked, hosts, checked=True)
        assert refused == {"error": "the host resolves to an address that is not public"}
        # A host the operator lists as private, whose addresses are not checked, may go
        # through the environment's proxy; with none, it goes straight to its address.
        for name in ("HTTPS_PROXY", "https_proxy"):
            monkeypatch.delenv(name)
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
        "::",
        "fd00::1",
        "::ffff:10.0.0.1",
        "64:ff9b::7f00:1",  # NAT64 of 127.0.0.1
        "64:ff9b::a9fe:a9fe",  # NAT64 of 169.254.169.254
        "64:ff9b:1::a00:1",  # NAT64's local-use prefix
        "::7f00:1",  # IPv4-compatible 127.0.0.1
        "::a00:1",  # IPv4-compatible 10.0.0.1
        "2002:a00:1::1",  # 6to4 of 10.0.0.1
    ):
        assert not oauth_http.public(address), address
    assert oauth_http.public("64:ff9b::5db8:d70e")  # NAT64 of a public address
    assert oauth_http.public("2606:4700::1111")


def test_a_refresh_is_due_at_a_quiet_moment_and_before_expiry_whatever_the_gap() -> None:
    """MC-57 and review M3: a refresh a 401 asked is made at a quiet moment (drained, as any
    other), no sooner than ``GAP`` after the server's last; from ``QUIET`` before expiry at a
    quiet moment, from ``FORCED`` whatever is in flight; and within ``LEFT`` of expiry, or
    past it, at once whatever the gap, as nothing else refreshes it."""
    from sandbox_science.launcher.oauth_registrar import (
        FORCED,
        GAP,
        LEFT,
        QUIET,
        OAuthRegistrar,
    )

    registrar = OAuthRegistrar(
        key_file=Path("/nonexistent"),
        cli=cast(Any, None),
        control=cast(Any, None),
        memory=Path("/nonexistent"),
    )
    now = 10**12
    held = cast(Any, Watched).model_construct(server="s", provider="ss-mcp-s", rotate=False)
    asked = held.model_copy(update={"rotate": True})
    assert registrar.due(held, now + 30 * 60_000, now) is None
    assert registrar.due(held, now + QUIET - 1, now) == "quiet"
    assert registrar.due(held, now + FORCED - 1, now) == "forced"
    assert registrar.due(asked, now + 30 * 60_000, now) == "quiet"
    assert registrar.due(asked, None, now) == "quiet"
    registrar.rotated_at["s"] = now - 1_000
    assert registrar.due(asked, now + 30 * 60_000, now) is None
    assert registrar.due(held, now + FORCED - 1, now) is None
    assert registrar.due(held, now + LEFT - 1, now) == "forced"
    assert registrar.due(held, now - 1, now) == "forced"  # past it, at once
    assert registrar.due(asked, now + 30 * 60_000, now + GAP) == "quiet"


def test_a_token_with_no_lifetime_is_refreshed_by_when_it_was_obtained() -> None:
    """Review note 6: a token response that names no lifetime leaves no expiry to refresh
    by; such a token is refreshed at a quiet moment from 50 minutes after it was obtained,
    and whatever is in flight from 61, as one of 65 minutes would be."""
    from sandbox_science.launcher.oauth_registrar import UNTIMED, OAuthRegistrar

    registrar = OAuthRegistrar(
        key_file=Path("/nonexistent"),
        cli=cast(Any, None),
        control=cast(Any, None),
        memory=Path("/nonexistent"),
    )
    now = 10**12
    minute = 60_000
    held = cast(Any, Watched).model_construct(
        server="s", provider="ss-mcp-s", rotate=False, obtained_at=now - 30 * minute
    )
    assert 65 * minute == UNTIMED
    assert registrar.due(held, None, now) is None
    assert registrar.due(held, None, now + 20 * minute) == "quiet"
    assert registrar.due(held, None, now + 31 * minute) == "forced"
    unknown = held.model_copy(update={"obtained_at": None})
    assert registrar.due(unknown, None, now + 10**9) is None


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


def test_the_registrars_memory_is_rewritten_over_what_it_held(tmp_path: Path) -> None:
    """Review L-6: the memory file is replaced in one step, and the old file's bytes are
    then overwritten in place, so that a sealed token no longer named does not stay in them
    (as far as the file system writes in place)."""
    import os

    from sandbox_science.launcher.oauth_registrar import _scrubbed

    path = tmp_path / "oauth-exchanged.json"
    path.write_text('{"sealed": "test-secret-sealed-token"}\n')
    old = os.open(path, os.O_RDONLY)
    try:
        _scrubbed(path, "{}\n")
        size = os.fstat(old).st_size
        assert os.pread(old, size, 0) == bytes(size)
    finally:
        os.close(old)
    assert path.read_text() == "{}\n"
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_a_registrar_gone_is_no_keep_and_the_grant_is_revoked(key: Any) -> None:
    """Third review, 1: a registrar gone (its end of the pipes closed) is no keep, not an
    error: the job then revokes what the server issued, and for a refresh the grant's spent
    token too, so that nothing of it stays valid that control does not know of."""
    import subprocess
    import sys

    program = (
        "import os, sys\n"
        "from sandbox_science.launcher import oauth_job\n"
        "r, w = os.pipe()\n"
        "os.close(r)\n"
        "sys.stdout = os.fdopen(w, 'w')\n"
        "print(oauth_job._asked({'keep': {'x': 1}}), file=sys.stderr)\n"
    )
    done = subprocess.run(
        [sys.executable, "-I", "-c", program], capture_output=True, text=True, check=False
    )
    assert done.stderr.strip() == "False"
    held = watched(key, "test-secret-refresh-0")
    stub = Stub(answers={f"{ISSUER}/token": ok(TOKENS), f"{ISSUER}/revoke": ok({})})
    said, _ = oauth_job.refresh(held, stub, key, cast(OpenShell, Gateway()), keep=lambda _: False)
    assert (said.outcome, said.failure) == ("failed", "invalid_grant")
    revoked = [body for _, url, _, body in stub.asked if url.endswith("/revoke")]
    tokens = [dict(p.split("=", 1) for p in (b or "").split("&"))["token"] for b in revoked]
    assert tokens == ["test-secret-refresh-1", "test-secret-access-1", "test-secret-refresh-0"]
    assert "with the grant" in said.reason


class Told:
    """Control's routes as the registrar calls them, in memory: what it was told, and
    whether it takes reports (``refusing``: an answer other than 409, every time)."""

    def __init__(self, refusing: bool = False) -> None:
        self.reports: list[Any] = []
        self.refusing = refusing

    def connections(self) -> Any:
        from sandbox_science.contracts.oauth import ManagedConnections

        return ManagedConnections()

    def connection_report(self, server: str, report: Any) -> None:
        if self.refusing:
            raise LauncherError("control answered /managed/connections/notes with 400")
        self.reports.append((server, report))

    def calls(self, server: str, asked: Any) -> Any:
        from sandbox_science.contracts.oauth import CallsAnswer

        return CallsAnswer(in_flight=0, paused=asked.pause is not None)


def registrar_at(memory: Path, control: Any, **options: Any) -> Any:
    from sandbox_science.launcher.oauth_registrar import OAuthRegistrar

    return OAuthRegistrar(
        key_file=Path("/nonexistent"), cli=cast(Any, None), control=control, memory=memory,
        say=lambda _: None, **options,
    )  # fmt: skip


def test_a_hand_over_the_registrar_cannot_save_is_no_keep(key: Any, tmp_path: Path) -> None:
    """Third review, 2: the registrar answers ``go`` only once it saved the report handed
    over; a memory it cannot save (a link where its file is, here) is no keep, for the job
    to revoke what was issued rather than go on with a grant none would know of."""
    real = tmp_path / "real.json"
    real.write_text('{"servers": {}, "refreshes": {}}\n')
    link = tmp_path / "oauth-exchanged.json"
    link.symlink_to(real)
    registrar = registrar_at(link, Told())
    held = watched(key)
    issued = seal_value(
        sealing.public(key),
        REGISTRATION.bound(key.deployment, "notes", "d" * 32, "refresh_token", 5),
        "test-secret-refresh-2",
    )
    handed = Refreshed(
        outcome="failed", failure="transient", spent=held.refresh.write, refresh=issued,
        reason="unfinished",
    )  # fmt: skip
    assert registrar._kept_refresh(held)(handed.model_dump(mode="json")) is False
    link.unlink()
    assert registrar._kept_refresh(held)(handed.model_dump(mode="json")) is True


async def test_no_refresh_and_no_exchange_while_the_memory_cannot_be_saved(
    key: Any, tmp_path: Path
) -> None:
    """Third review, 2: while the registrar's memory cannot be saved (a full or read-only
    disk), no refresh token is spent nor code exchanged, as a grant issued could not be
    kept: the server is said to wait, with why, its refresh failing as trouble that passes
    and its attempt ending for a connect again."""
    import os

    if os.geteuid() == 0:
        pytest.skip("a read-only folder is written all the same by root")
    folder = tmp_path / "state"
    folder.mkdir()
    told = Told()
    registrar = registrar_at(folder / "oauth-exchanged.json", told)
    os.chmod(folder, 0o500)
    try:
        await registrar.once()
        assert registrar.unsaved is not None
        held = watched(key).model_copy(update={"expires_at": 1})
        ran: list[str] = []

        async def refreshed(*_: Any, **__: Any) -> Any:
            ran.append("refresh")
            return None

        registrar._refresh = refreshed
        listing = {"providers": [{"name": "ss-mcp-notes", "type": oauth_job.profile_id("notes")}]}
        await registrar._watch(held, listing)
        await registrar._exchange(exchange_job(key))
    finally:
        os.chmod(folder, 0o700)
    assert ran == []
    (_, refresh), (_, exchanged) = told.reports
    assert (refresh.outcome, refresh.failure) == ("failed", "transient")
    assert "cannot be saved" in refresh.reason
    assert exchanged.outcome == "failed"
    assert "no code was exchanged" in exchanged.reason


async def test_a_report_control_never_takes_holds_its_server_back_no_longer_than_a_bound(
    key: Any, tmp_path: Path
) -> None:
    """Third review, 3: a kept report control answers with trouble at every try (400 here)
    holds its server's jobs back for ``HOLD_MOST`` alone; then the grant it holds is
    revoked here, said, and the server's jobs (its revocation, its refresh) go on."""
    from sandbox_science.launcher.oauth_registrar import HOLD_MOST, Memory, Refresh

    told = Told(refusing=True)
    memory = tmp_path / "oauth-exchanged.json"
    registrar = registrar_at(memory, told)
    held = watched(key)
    issued = seal_value(
        sealing.public(key),
        REGISTRATION.bound(key.deployment, "notes", "d" * 32, "refresh_token", 5),
        "test-secret-refresh-2",
    )
    report = Refreshed(
        outcome="failed", failure="transient", spent=held.refresh.write, refresh=issued,
        reason="unfinished",
    )  # fmt: skip
    entry = Refresh(
        spent=report.spent, report=report, registration=REGISTRATION, since=registrar._now()
    )
    registrar._remember(Memory(refreshes={"notes": entry}))
    revoked: list[Any] = []

    async def revoking(payload: Any, name: str, hosts: Any, **_: Any) -> Any:
        revoked.append(payload["revoke"])
        return {"kind": "revoked", "outcome": "revoked"}

    async def hosts() -> frozenset[str]:
        return frozenset({"auth.example.test"})

    registrar._job = revoking
    registrar._hosts = hosts
    assert await registrar._retold() == {"notes"}  # within its hold: held back
    assert revoked == []
    old = entry.model_copy(update={"since": registrar._now() - int(HOLD_MOST * 1000) - 1})
    registrar._remember(Memory(refreshes={"notes": old}))
    assert await registrar._retold() == {"notes"}  # its hold over: its grant revoked here
    ((job),) = revoked
    assert (job["retired"], job["refresh"]["write"]) == (True, issued.write)
    assert Memory.model_validate_json(memory.read_bytes()) == Memory()
    assert await registrar._retold() == set()  # and its server's jobs go on


async def test_one_servers_wait_holds_no_other_back(key: Any, tmp_path: Path) -> None:
    """Third review, 7: each server's work runs apart from the others', so a job waiting
    for the helper sandboxes (a fetch holding them) holds no other server's back; and the
    quiet window opens sooner by the longest such wait."""
    from sandbox_science.contracts.oauth import DiscoveryJob, ManagedConnections
    from sandbox_science.launcher.oauth_registrar import QUIET

    first = DiscoveryJob(server="first", write="a" * 32, url=SERVER, redirect_uri=CALLBACK)
    second = first.model_copy(update={"server": "second", "write": "b" * 32})

    class Asked(Told):
        def connections(self) -> Any:
            return ManagedConnections(discover=(first, second))

    registrar = registrar_at(tmp_path / "oauth-exchanged.json", Asked())
    release = asyncio.Event()
    done: list[str] = []

    async def discovered(job: DiscoveryJob) -> None:
        if job.server == "first":
            await release.wait()
        done.append(job.server)

    registrar._discover = discovered
    polled = asyncio.create_task(registrar.once())
    for _ in range(100):
        if done:
            break
        await asyncio.sleep(0.01)
    assert done == ["second"]  # while the first still waits
    release.set()
    await asyncio.wait_for(polled, 5)
    assert done == ["second", "first"]

    class Helpers:
        python = "/usr/bin/python3"
        longest_wait = 1200.0

    behind = registrar_at(tmp_path / "other.json", Told(), helpers=cast(Any, Helpers()))
    held = cast(Any, Watched).model_construct(server="s", provider="ss-mcp-s", rotate=False)
    now = 10**12
    assert registrar.due(held, now + QUIET + 10 * 60_000, now) is None
    assert behind.due(held, now + QUIET + 10 * 60_000, now) == "quiet"


async def test_a_report_taken_that_cannot_be_forgotten_holds_nothing_back(
    key: Any, tmp_path: Path
) -> None:
    """Third review, 2: a report control took whose memory cannot be rewritten without it
    (the file not saved) is marked taken here: its server's jobs are held back no more,
    and it is forgotten once the memory saves again."""
    from sandbox_science.launcher.oauth_registrar import Memory, Refresh

    memory = tmp_path / "oauth-exchanged.json"
    told = Told()
    registrar = registrar_at(memory, told)
    held = watched(key)
    report = Refreshed(outcome="refreshed", spent=held.refresh.write)
    entry = Refresh(
        spent=report.spent, report=report, registration=REGISTRATION, since=registrar._now()
    )
    registrar._remember(Memory(refreshes={"notes": entry}))
    real = tmp_path / "real.json"
    memory.rename(real)
    memory.symlink_to(real)  # the memory can be read, not rewritten
    assert await registrar._retold() == {"notes"}  # told, and taken
    assert len(told.reports) == 1
    assert await registrar._retold() == set()  # not told again, nor held back
    assert len(told.reports) == 1
    memory.unlink()
    real.rename(memory)
    await registrar._retold()
    assert Memory.model_validate_json(memory.read_bytes()) == Memory()
    assert registrar.taken == set()
