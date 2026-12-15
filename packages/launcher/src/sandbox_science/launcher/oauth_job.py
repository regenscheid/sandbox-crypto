# SPDX-License-Identifier: MIT
"""The registrar's process for one auth job of a managed ``oauth`` server
(docs/specs/managed-connectors-and-skills.md, MC-52 to MC-59): a discovery and
registration; an attempt's exchange, which ends with the server's provider holding the
access token and control the grant's refresh token, sealed; a refresh of the access token
with it; or a disconnected server's revocation of its grant.

    python -I -m sandbox_science.launcher.oauth_job --key KEY_FILE \\
        --openshell /absolute/path/to/openshell [--sandbox NAME --python PYTHON] \\
        [--host HOST ...] [--private-host HOST ...] < job.json

Its standard input is one JSON line, ``{"discover": DiscoveryJob}``, ``{"exchange":
ExchangeJob}``, ``{"refresh": Watched}`` or ``{"revoke": Revoke}``; its standard output
one line of what it came to: the ``Discovered``, ``Exchanged``, ``Refreshed`` or
``Revoked`` report for control, with an exchange's or a refresh's ``updated`` (an existing
provider updated). Before an exchange spends its code it asks the registrar, one line out
and one in (``{"spend": attempt}``, ``{"go": true}``); and once a token response holds a
refresh token, it is sealed and handed to the registrar to keep before anything else is
done with it (``{"keep": report}``, ``{"go": true}``), the report control is to be told if
the job goes no further, so that a registrar or a job that stops then loses no grant: one
the registrar could not keep is revoked at once. Hardened as ``sealed_provider`` is: no
core file, not traceable, no ``FAKE_*`` or ``LD_*`` variable, a checked OpenShell CLI, a
key file of its user's that no one else may read.

- **Where the requests go.** On a host, from this process, to ``https://`` URLs on port 443
  of the hosts ``--host`` names (``[mcp_direct] auth_hosts``), their addresses checked;
  in Kubernetes from the auth sandbox ``--sandbox``, which runs ``oauth_http`` and reaches
  only the helper policy's auth hosts, through ``openshell sandbox exec``, whose standard
  input and output carry them: the runtime manager's own process never holds a code, a
  verifier or a token. A URL on another host stops a discovery as ``awaiting_auth_hosts``,
  naming it. No redirect is followed; every answer is untrusted JSON, bounded and checked.
- **Discovery** (MC-53, MCP authorization 2025-11-25): the server asked without a token,
  its ``WWW-Authenticate`` read (RFC 6750, RFC 9728's ``resource_metadata``); its protected
  resource metadata, whose ``resource`` must be the server's own origin and a prefix of its
  path; the first authorization server it names whose metadata answers (RFC 8414, or
  OpenID discovery), whose ``issuer`` must be the one it was asked as and whose endpoints
  must be on its own host; S256 (RFC 7636), a registration endpoint (RFC 7591) and the
  ``authorization_code`` grant required; then a client registered for the server's
  redirect URI with ``token_endpoint_auth_method: none`` where the server allows it. A
  client secret it issues is sealed here to the registrar's key; a registration access
  token is dropped.
- **Exchange** (MC-54, MC-56): before anything is sent, the gateway's listing is read and
  the provider checked to be the registrar's, so that no code is spent while the gateway
  does not answer; then the verifier and the code (and a client secret) open, each only
  for the server, attempt, issuer, token and revocation
  endpoints, client, redirect URI and resource it was sealed for; the token request is made
  (``authorization_code``, ``code_verifier``, ``redirect_uri``, ``resource``); the refresh
  token is sealed here to the registrar's key for control (the owner's decision of
  2026-12-15, MC-57's option C); and the access token goes into the provider
  ``ss-mcp-<server>``, created from a profile generated for the server (one
  ``OAUTH_ACCESS_TOKEN`` credential, ``auth_style: bearer``, a stable placeholder with the
  ``external`` refresh strategy, no endpoint, D57) or, for one that exists, updated with
  the token's expiry: its value in its command's environment alone. A reconnect's old
  grant is control's to queue for revocation (MC-59). A refresh token issued that cannot
  be installed is reported sealed, which control queues for revocation too; tokens that
  cannot be sealed are revoked at once where the metadata names a revocation endpoint this
  process may reach, so that no grant is left live that control does not know of.
- **Refresh** (MC-57): the grant's refresh token opens, the ``refresh_token`` grant is
  asked at the pinned token endpoint with the client's authentication and ``resource``, the
  new access token goes into the provider (``provider update --credential
  OAUTH_ACCESS_TOKEN --credential-expires-at OAUTH_ACCESS_TOKEN=<expiry> --wait``, onto its
  stable placeholder, as lab F22 ran it on 0.1.12), and a refresh token the server issued
  in place of the old is sealed for control. ``--wait`` returns once the sandboxes applied
  the new value, which is when the registrar lets the server's calls go on. A refresh
  token issued in place of the old is sealed and kept before anything else, whatever else
  of the answer is wrong, since the old one may be spent. A refusal of the grant or the
  client is said so; other trouble passes.
- **Revocation** (MC-59): the grant's refresh token opens and is revoked at the pinned
  revocation endpoint with its hint and the client's authentication; none named, a
  refusal, or none held is said so; trouble that passes waits for the next poll. A
  retired grant's outcome names it (``Revoked.retired``).

Its exit is 0 with the report, or ``WAIT`` with why on its standard error for trouble met
before a code was sent, or that passes (the gateway, the key file, the sandbox, a
revocation endpoint that does not answer), which leaves the job to the next poll. No value
is in an argument, an error, or anything it prints.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import json
import math
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal, cast
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

import yaml
from pydantic import ValidationError

from sandbox_science.contracts.oauth import (
    ACCESS_KEY,
    MAX_VALUE,
    AuthMethod,
    Discovered,
    DiscoveryJob,
    Exchanged,
    ExchangeJob,
    OAuthBound,
    Refreshed,
    RefreshFailure,
    Registration,
    Revocation,
    Revoke,
    Revoked,
    Watched,
    challenge,
    checked_value,
    https_url,
    open_value,
    same_host,
    scopes_of,
    seal_value,
)
from sandbox_science.contracts.sealing import (
    Envelope,
    RegistrarKey,
    SealingError,
    new_write,
    public,
    sealed_now,
)

from . import oauth_http
from .access_provider import (
    OpenShell,
    RegistrationError,
    check_cli,
    check_environment,
    harden,
    has_profile,
    provider_names,
)
from .sealed_provider import matched, read_key, type_of

WAIT: Final = 3
"""The exit of trouble met before any code was sent, or that passes: the job stays for the
next poll."""
REFRESH_HINT: Final = "refresh_token"
"""What a revocation of the grant's refresh token says it is (RFC 7009, 2.1)."""
CLIENT_NAME: Final = "Sandbox Science"
_UNKEPT: Final = 64 * 1024
"""The longest refresh token revoked when it is too long to keep (``MAX_VALUE``)."""
_METADATA_BYTES: Final = 64 * 1024
_STDIN_BYTES: Final = 256 * 1024
_EXEC_SECONDS: Final = 120.0
REQUESTS_SECONDS: Final = 240.0
"""How long all of one job's requests may take together, each within ``oauth_http``'s own
bound: a server that answers slowly, request after request, keeps no job past it."""
MCP_REVISION: Final = "2025-11-25"
_JSON: Final = {"Accept": "application/json"}


class JobError(Exception):
    """Why a job cannot go on: a ``failed`` outcome. Its message holds no value."""


class UnavailableError(Exception):
    """Trouble that is not the job's (the gateway, the sandbox, the key): it waits."""


@dataclass(frozen=True)
class Answer:
    status: int
    kind: str
    challenge: str
    body: str

    def json(self) -> dict[str, Any]:
        """The body as a JSON object, or a ``JobError``."""
        try:
            found = json.loads(self.body)
        except (ValueError, RecursionError):
            raise JobError("an answer is not JSON") from None
        if not isinstance(found, dict):
            raise JobError("an answer is not a JSON object")
        return cast(dict[str, Any], found)


class Requests:
    """The job's HTTPS requests: from this process on a host, or through an auth sandbox's
    ``oauth_http`` in Kubernetes; either reaches only ``hosts``."""

    def __init__(
        self,
        hosts: frozenset[str],
        *,
        cli: str | None = None,
        sandbox: str | None = None,
        python: str | None = None,
        private: frozenset[str] = frozenset(),
        budget: float = REQUESTS_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.hosts, self.private, self.clock = hosts, private, clock
        """``private``: the auth hosts the operator lets resolve to addresses that are not
        public, on a host (``[mcp_direct] auth_private_hosts``)."""
        self.deadline = clock() + budget
        self.budget = budget
        self._process: subprocess.Popen[str] | None = None
        if sandbox is not None:
            if cli is None or python is None:
                raise UnavailableError("an auth sandbox's requests need the CLI and its Python")
            argv = [
                cli, "sandbox", "exec", "-n", sandbox, "--no-tty", "--no-login-shell", "--",
                python, "-I", "-c", Path(oauth_http.__file__).read_text(encoding="utf-8"),
                *sorted(hosts),
            ]  # fmt: skip
            try:
                self._process = subprocess.Popen(  # noqa: S603 - the checked CLI
                    argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                )  # fmt: skip
            except OSError as exc:
                raise UnavailableError(
                    f"the auth sandbox's exec did not start: {exc.strerror}"
                ) from None

    def allowed(self, url: str) -> bool:
        return oauth_http.allowed(url, self.hosts)

    def call(
        self,
        method: Literal["GET", "POST"],
        url: str,
        headers: Mapping[str, str],
        body: str | None = None,
    ) -> Answer:
        """One request's answer, within what is left of the job's ``REQUESTS_SECONDS``; a
        ``JobError`` when there is none."""
        left = self.deadline - self.clock()
        if left <= 0:
            raise JobError(f"the job's requests took over {self.budget:g} s")
        asked = {
            "method": method,
            "url": url,
            "headers": dict(headers),
            "body": body,
            "limit": _METADATA_BYTES,
            "timeout": min(oauth_http.TIMEOUT, left),
        }
        if self._process is None:
            found = oauth_http.fetch(asked, self.hosts, checked=True, private=self.private)
        else:
            found = self._relayed(asked)
        if "error" in found:
            raise JobError(f"{urlsplit(url).hostname}: {str(found['error'])[:200]}")
        try:
            return Answer(
                int(cast(int, found["status"])),
                str(found.get("type", "")),
                str(found.get("challenge", "")),
                str(found["body"]),
            )
        except (KeyError, TypeError, ValueError):
            raise JobError("the auth sandbox answered something that is no answer") from None

    def _relayed(self, asked: Mapping[str, object]) -> dict[str, object]:
        process = self._process
        assert process is not None  # noqa: S101 - relayed only with a sandbox
        assert process.stdin is not None  # noqa: S101 - piped
        assert process.stdout is not None  # noqa: S101 - piped
        try:
            process.stdin.write(json.dumps(asked) + "\n")
            process.stdin.flush()
            line = process.stdout.readline(oauth_http.LIMIT * 2 + 65536)
        except OSError:
            raise JobError("the auth sandbox's exec ended") from None
        if not line:
            raise JobError("the auth sandbox's exec ended")
        try:
            found = json.loads(line)
        except ValueError:
            raise JobError("the auth sandbox answered something that is no answer") from None
        return cast(dict[str, object], found) if isinstance(found, dict) else {"error": "none"}

    def close(self) -> None:
        if self._process is not None:
            if self._process.stdin is not None:
                self._process.stdin.close()
            try:
                self._process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait()


# Discovery and registration (MC-53).


def discover(job: DiscoveryJob, requests: Requests, key: RegistrarKey) -> Discovered:
    """The server's authorization server found and a client registered, or why not."""

    def waiting(url: str) -> Discovered:
        host = (urlsplit(url).hostname or "").lower()
        return Discovered(
            write=job.write,
            outcome="awaiting_auth_hosts",
            host=host,
            reason=f"{host} is not among the auth hosts this deployment's helper policy lists",
        )

    try:
        if not requests.allowed(job.url):
            return waiting(job.url)
        probe = requests.call(
            "POST",
            job.url,
            {
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                "MCP-Protocol-Version": MCP_REVISION,
            },
            json.dumps(_INITIALIZE),
        )
        said = challenge(probe.challenge) if probe.status == 401 else {}
        named = said.get("resource_metadata")
        candidates = [_https(named, "resource_metadata")] if named else _resource_metadata(job.url)
        metadata: dict[str, Any] | None = None
        for url in candidates:
            if not requests.allowed(url):
                return waiting(url)
            answer = requests.call("GET", url, _JSON)
            if answer.status == 200:
                metadata = answer.json()
                break
        if metadata is None:
            raise JobError("the server publishes no protected resource metadata (RFC 9728)")
        resource = _resource(metadata.get("resource"), job.url)
        issuers = _list(metadata.get("authorization_servers"), "authorization_servers", 16)
        supported = (
            _scopes(metadata) if isinstance(metadata.get("scopes_supported"), list) else None
        )
        offered = scopes_of(said.get("scope", "")) or _scopes(metadata)
        if supported is not None:
            offered = tuple(scope for scope in offered if scope in supported)
        asked = job.scopes or offered
        found, issuer = None, ""
        for issuer in [_https(item, "an authorization server") for item in issuers[:4]]:
            for url in _issuer_metadata(issuer):
                if not requests.allowed(url):
                    return waiting(url)
                answer = requests.call("GET", url, _JSON)
                if answer.status != 200:
                    continue
                found = answer.json()
                if found.get("issuer") != issuer:
                    raise JobError(f"the metadata of {issuer} names another issuer (RFC 8414, 3.3)")
                break
            if found is not None:
                break
        if found is None:
            raise JobError("no authorization server the server names publishes its metadata")
        method = _method(found)
        endpoints = {
            name: _https(found.get(name), name)
            for name in ("authorization_endpoint", "token_endpoint", "registration_endpoint")
            if found.get(name) is not None
        }
        if "registration_endpoint" not in endpoints:
            raise JobError(
                f"{issuer} offers no dynamic client registration (RFC 7591), the only kind "
                "this deployment makes"
            )
        if "authorization_endpoint" not in endpoints or "token_endpoint" not in endpoints:
            raise JobError(f"{issuer}'s metadata names no authorization or token endpoint")
        revocation = found.get("revocation_endpoint")
        revocation = _https(revocation, "revocation_endpoint") if revocation else None
        # Each endpoint on the issuer's own host: no server's metadata names another
        # authorization server's endpoints as its own, so that no code, token or secret of
        # one server's grant goes to another's, nor one's grant is taken for another's
        # (RFC 9700, 4.4).
        for name, value in (*endpoints.items(), ("revocation_endpoint", revocation)):
            if value is not None and not same_host(value, issuer):
                raise JobError(
                    f"{issuer}'s {name} is not on its own host: an authorization server's "
                    "endpoints are taken on its issuer's host alone"
                )
        # The authorization endpoint is the admin's browser's to open, not this job's to
        # reach: it is listed all the same, so that no server's word sends the admin to sign
        # in on a host the operator did not approve.
        for name in ("token_endpoint", "registration_endpoint", "authorization_endpoint"):
            if not requests.allowed(endpoints[name]):
                return waiting(endpoints[name])
        client: dict[str, object] = {
            "redirect_uris": [job.redirect_uri],
            "token_endpoint_auth_method": method,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "client_name": CLIENT_NAME,
            **({"scope": " ".join(asked)} if asked else {}),
        }
        answer = requests.call(
            "POST",
            endpoints["registration_endpoint"],
            {**_JSON, "Content-Type": "application/json"},
            json.dumps(client),
        )
        if answer.status not in (200, 201):
            raise JobError(f"the registration was refused: {_refusal(answer)}")
        registered = answer.json()
        given = registered.get("token_endpoint_auth_method", method)
        if given not in ("none", "client_secret_basic", "client_secret_post"):
            raise JobError("the registration gave a client authentication this cannot make")
        uris = registered.get("redirect_uris", [job.redirect_uri])
        if not isinstance(uris, list) or job.redirect_uri not in uris:
            raise JobError("the registration is not for the workspace's redirect URI")
        secret = registered.get("client_secret")
        if (given != "none") != isinstance(secret, str):
            raise JobError("the registration's client secret does not fit its authentication")
        try:
            registration = Registration(
                issuer=issuer,
                authorization_endpoint=endpoints["authorization_endpoint"],
                token_endpoint=endpoints["token_endpoint"],
                revocation_endpoint=revocation,
                resource=resource,
                scopes=asked,
                supported=supported,
                iss_required=found.get("authorization_response_iss_parameter_supported") is True,
                auth_method=given,
                client_id=str(registered.get("client_id", "")),
                redirect_uri=job.redirect_uri,
                secret=job.write if isinstance(secret, str) else None,
            )
        except ValidationError:
            raise JobError("the registration's client ID or endpoints are not ones taken") from None
        sealed = None
        if isinstance(secret, str):
            bound = registration.bound(
                key.deployment, job.server, job.write, "client_secret", sealed_now()
            )
            try:
                sealed = seal_value(public(key), bound, checked_value(secret, "client secret"))
            except SealingError as exc:
                raise JobError(str(exc)) from None
        return Discovered(
            write=job.write, outcome="registered", registration=registration, secret=sealed
        )
    except JobError as exc:
        return Discovered(write=job.write, outcome="failed", reason=str(exc)[:2000])
    except ValueError as exc:
        # An answer no model of this job takes, a host name among them: the discovery
        # fails, said, rather than waiting at every poll; never the error's own text,
        # which could repeat what was answered.
        why = f"an answer is not one a discovery takes ({type(exc).__name__})"
        return Discovered(write=job.write, outcome="failed", reason=why)


_INITIALIZE: Final = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": MCP_REVISION,
        "capabilities": {},
        "clientInfo": {"name": "sandbox-science-registrar", "version": "0.1"},
    },
}


def _https(value: object, what: str) -> str:
    try:
        return https_url(str(value)) if isinstance(value, str) else https_url("")
    except ValueError:
        raise JobError(f"its {what} is not an https URL that may be reached") from None


def _list(value: object, what: str, most: int) -> list[object]:
    if not isinstance(value, list) or not 0 < len(cast(list[object], value)) <= most:
        raise JobError(f"its {what} is not a list of 1 to {most} items")
    return cast(list[object], value)


def _scopes(metadata: Mapping[str, Any]) -> tuple[str, ...]:
    found = metadata.get("scopes_supported")
    if not isinstance(found, list):
        return ()
    return scopes_of(" ".join(str(item) for item in cast(list[object], found)[:64]))


def _resource_metadata(server: str) -> list[str]:
    """RFC 9728's well-known URLs of ``server``'s protected resource metadata: with its
    path inserted, then at its root."""
    parts = urlsplit(server)
    path = parts.path.rstrip("/")
    root = urlunsplit(("https", parts.netloc, "/.well-known/oauth-protected-resource", "", ""))
    return [f"{root}{path}", root] if path else [root]


def _issuer_metadata(issuer: str) -> list[str]:
    """The metadata URLs of ``issuer`` in MCP's order: RFC 8414's with its path inserted,
    then OpenID discovery's inserted and appended; or at the root for one with no path."""
    parts = urlsplit(issuer)
    path = parts.path.rstrip("/")
    base = urlunsplit(("https", parts.netloc, "", "", ""))
    if not path:
        return [
            f"{base}/.well-known/oauth-authorization-server",
            f"{base}/.well-known/openid-configuration",
        ]
    return [
        f"{base}/.well-known/oauth-authorization-server{path}",
        f"{base}/.well-known/openid-configuration{path}",
        f"{base}{path}/.well-known/openid-configuration",
    ]


def _resource(value: object, server: str) -> str:
    """The protected resource metadata's ``resource``: the server's own origin, and its
    path a prefix of the server's on a segment's boundary (RFC 9728, 3.3)."""
    found = _https(value, "resource")
    given, own = urlsplit(found), urlsplit(server)
    same = (given.hostname, given.port or 443) == (own.hostname, own.port or 443)
    path, mine = given.path.rstrip("/"), own.path.rstrip("/")
    if not same or given.query or not (mine == path or mine.startswith(f"{path}/")):
        raise JobError("its protected resource metadata is not for the server's URL")
    return found


def _method(metadata: Mapping[str, Any]) -> AuthMethod:
    """The client authentication to register: ``none`` where the authorization server
    takes it, else a client secret, in the header first (RFC 8414's default)."""
    if "S256" not in _strings(metadata.get("code_challenge_methods_supported")):
        raise JobError("the authorization server does not offer PKCE with S256 (RFC 7636)")
    grants = metadata.get("grant_types_supported")
    if grants is not None and "authorization_code" not in _strings(grants):
        raise JobError("the authorization server does not offer the authorization_code grant")
    if grants is not None and "refresh_token" not in _strings(grants):
        raise JobError("the authorization server issues no refresh token, which the gateway needs")
    types = metadata.get("response_types_supported")
    if types is not None and "code" not in _strings(types):
        raise JobError("the authorization server does not answer with a code")
    offered = metadata.get("token_endpoint_auth_methods_supported", ["client_secret_basic"])
    for method in ("none", "client_secret_basic", "client_secret_post"):
        if method in _strings(offered):
            return method
    raise JobError("the authorization server takes no client authentication this can make")


def _strings(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in cast(list[object], value) if isinstance(item, str)]


def _refusal(answer: Answer) -> str:
    """An authorization server's refusal as OAuth names it (RFC 6749, 5.2), never its
    description, which could repeat what was sent."""
    try:
        code = answer.json().get("error")
    except JobError:
        code = None
    if isinstance(code, str) and code.isascii() and code.replace("_", "").isalnum():
        return f"{code} (HTTP {answer.status})"
    return f"HTTP {answer.status}"


# The exchange, the refresh and the revocation (MC-54, MC-56, MC-57, MC-59).


@dataclass(frozen=True)
class Tokens:
    access: str
    refresh: str | None
    expires_at: int | None
    scopes: tuple[str, ...] | None


def profile_id(server: str) -> str:
    """The ID of the profile generated for ``server``'s OAuth connection, which M3's
    deletion takes as the registrar's (``ss-mcp-<24 hex>``)."""
    digest = hashlib.sha256(
        json.dumps({"server": server, "kind": "oauth-external"}, sort_keys=True).encode()
    ).hexdigest()[:24]
    return f"ss-mcp-{digest}"


def profile(job: ExchangeJob) -> dict[str, object]:
    """The provider profile generated for an ``oauth`` server: its access token placed as a
    bearer token, with no endpoint, the connectors' compiled policy binding it to the
    server's host (D57), and a stable placeholder (``stable_placeholder``), so that the
    registrar's ``provider update`` of each refreshed token keeps the one placeholder the
    running processes hold, whose next connections carry the new value (MC-57, option C;
    lab F22 on 0.1.12). Its refresh is ``external``: the registrar's, which holds the
    refresh token sealed; OpenShell refuses a stable placeholder with a refresh of the
    gateway's own (``profile lint``, lab F22)."""
    return {
        "id": profile_id(job.server),
        "display_name": f"{job.server} (managed MCP server, OAuth)",
        "description": "A managed MCP server's OAuth access token, which the registrar "
        "refreshes; bound to its host by the connectors' compiled policy",
        "category": "other",
        "credentials": [
            {
                "name": "access_token",
                "description": f"OAuth access token of the managed MCP server {job.server}",
                "env_vars": [ACCESS_KEY],
                "required": True,
                "auth_style": "bearer",
                "header_name": "authorization",
                "stable_placeholder": True,
                "refresh": {"strategy": "external"},
            }
        ],
    }


def exchange(
    job: ExchangeJob,
    requests: Requests,
    key: RegistrarKey,
    openshell: OpenShell,
    spend: Callable[[], bool] = lambda: True,
    keep: Callable[[Exchanged], bool] = lambda _: True,
) -> tuple[Exchanged, bool]:
    """The attempt's code exchanged, its access token installed and its refresh token
    sealed for control: the report, and whether an existing provider was updated (a
    reconnect). Trouble before the code is sent raises ``UnavailableError``, which leaves
    the job for the next poll; and the code is spent only once ``spend`` says control still
    has this attempt's exchange under way, with time left to take its outcome (the
    registrar asks control at that moment). The refresh token issued is sealed and kept
    (``keep``) before anything else: one the registrar does not keep is revoked."""
    registration = job.registration
    wanted = profile(job)
    provider = f"ss-mcp-{job.server}"
    if job.provider != provider:
        return _failed(job, "the provider is not the registrar's own for the server"), False
    try:
        listing = openshell.json("provider", "list")
    except RegistrationError as exc:
        raise UnavailableError(str(exc)) from None
    exists = provider in provider_names(listing)
    if exists and type_of(listing, provider) != wanted["id"]:
        return _failed(
            job,
            f"the provider {provider} exists for another profile, or one the registrar did "
            "not make: disconnect, wait for its deletion, then connect again",
        ), False  # fmt: skip
    if not requests.allowed(registration.token_endpoint):
        return _failed(job, "the token endpoint is not among the auth hosts now"), False
    try:
        verifier = open_value(key, job.verifier, _bound(job, key, "verifier", job.verifier))
        code = open_value(key, job.code, _bound(job, key, "code", job.code))
        secret = _secret(job.server, registration, job.secret, key)
    except SealingError as exc:
        return _failed(job, f"what was sealed for the attempt does not open: {exc}"), False
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": registration.redirect_uri,
        "code_verifier": verifier,
        "resource": registration.resource,
    }
    if job.until <= int(time.time() * 1000) or not spend():
        raise UnavailableError(
            "control no longer has this attempt's exchange under way, or too little time is "
            "left to take its outcome: its code is not spent"
        )
    try:
        answer = requests.call(
            "POST", registration.token_endpoint, *_authenticated(registration, secret, form)
        )
    except JobError as exc:
        return _failed(job, f"the token request failed: {exc}"), False
    if answer.status != 200:
        said = _refusal(answer)
        refused = said.split(" ")[0] in ("invalid_client", "unauthorized_client")
        return _failed(job, f"the token endpoint refused the code: {said}", refused), False
    sealed, unkept = _sealed_grant(answer, job.server, registration, key)
    if sealed is None:
        # No refresh token the platform can keep: the grant cannot be held, so what was
        # issued is revoked at once, as no queue can hold it.
        found = [*_maybe_tokens(answer), *_unkept(answer)]
        revoked = _revoke(registration, requests, secret, found) if found else None
        why = unkept or "the token response holds no refresh token, which the platform needs"
        return _failed(job, why, revoked=revoked), False
    unfinished = _failed(job, "the exchange did not finish: its grant is to be revoked")
    if not keep(unfinished.model_copy(update={"refresh": sealed})):
        revoked = _revoke(registration, requests, secret, _maybe_tokens(answer))
        why = "the registrar did not keep the grant, which was revoked: connect again"
        return _failed(job, why, revoked=revoked), False
    try:
        tokens = _tokens(answer, job.scopes, refresh=True)
    except JobError as exc:
        return _failed(job, str(exc), refresh=sealed), False  # queued for revocation
    try:
        _installed(job.provider, openshell, tokens, exists, wanted)
    except (RegistrationError, OSError) as exc:
        why = f"the gateway did not take the token: {exc}"
        return _failed(job, why, refresh=sealed), False  # queued for revocation
    report = Exchanged(
        attempt=job.attempt,
        outcome="connected",
        scopes=tokens.scopes if tokens.scopes is not None else job.scopes,
        expires_at=tokens.expires_at,
        refresh=sealed,
    )
    return report, exists


def refresh(
    job: Watched,
    requests: Requests,
    key: RegistrarKey,
    openshell: OpenShell,
    keep: Callable[[Refreshed], bool] = lambda _: True,
) -> tuple[Refreshed, bool]:
    """The access token refreshed with the grant's refresh token (RFC 6749, 6), at the
    pinned token endpoint, with the client's authentication and ``resource``, and installed
    with ``provider update`` onto its stable placeholder: the report, with the refresh token
    the server issued in its place sealed for control, and whether the provider was
    updated. That token is sealed and kept (``keep``) before anything else, whatever else of
    the answer is wrong, since the server may have spent the old one: one the registrar
    does not keep, or one the platform cannot hold, is revoked, and the grant is then for a
    reconnect. A refusal of the grant or the client is said so (a reconnect mends it); other
    trouble passes (``transient``), and is tried again in the window."""
    registration = job.registration
    if not requests.allowed(registration.token_endpoint):
        return _unrefreshed(job, "transient", "the token endpoint is not among the auth hosts now")
    try:
        secret = _secret(job.server, registration, job.secret, key)
        held = _grant(job.server, registration, job.refresh, key)
    except SealingError as exc:
        return _unrefreshed(job, "invalid_grant", f"the sealed grant does not open: {exc}")
    assert held is not None  # noqa: S101 - a watched connection holds its grant
    form = {"grant_type": "refresh_token", "refresh_token": held, "resource": registration.resource}
    try:
        answer = requests.call(
            "POST", registration.token_endpoint, *_authenticated(registration, secret, form)
        )
    except JobError as exc:
        return _unrefreshed(job, "transient", f"the token request failed: {exc}")
    if answer.status != 200:
        said = _refusal(answer)
        word = said.split(" ")[0]
        if word == "invalid_grant":
            return _unrefreshed(job, "invalid_grant", f"the server refused the grant: {said}")
        if word in ("invalid_client", "unauthorized_client"):
            return _unrefreshed(job, "invalid_client", f"the server refused the client: {said}")
        return _unrefreshed(job, "transient", f"the token endpoint answered {said}")
    sealed, unkept = _sealed_grant(answer, job.server, registration, key)
    if unkept is not None:
        _revoke(registration, requests, secret, [*_maybe_tokens(answer), *_unkept(answer)])
        return _unrefreshed(
            job, "invalid_grant", f"the server issued a refresh token the platform cannot "
            f"keep ({unkept}), which was revoked: connect again",
        )  # fmt: skip
    if sealed is not None:
        unfinished = Refreshed(
            outcome="failed", failure="transient", spent=job.refresh.write, refresh=sealed,
            reason="the refresh did not finish: the refresh token issued in place of the old "
            "is kept",
        )  # fmt: skip
        if not keep(unfinished):
            # The token issued and the one spent, which a server may still take a while:
            # nothing is left of the grant that control would not know of.
            _revoke(registration, requests, secret, _maybe_tokens(answer))
            _revoke(registration, requests, secret, [held])
            return _unrefreshed(
                job, "invalid_grant", "the registrar did not keep the refresh token the server "
                "issued, which was revoked with the grant: connect again",
            )  # fmt: skip
    try:
        tokens = _tokens(answer, None, refresh=False)
    except JobError as exc:
        # The token issued in place of the spent one is kept all the same.
        return Refreshed(
            outcome="failed", failure="transient", spent=job.refresh.write, refresh=sealed,
            reason=f"the token response is not one taken: {exc}"[:2000],
        ), False  # fmt: skip
    try:
        _installed(job.provider, openshell, tokens, True, None)
    except (RegistrationError, OSError) as exc:
        # The refresh token the server issued in place of the old is kept all the same: the
        # old one may be spent, and the next refresh takes the new.
        return Refreshed(
            outcome="failed", failure="transient", refresh=sealed, spent=job.refresh.write,
            reason=f"the gateway did not take the refreshed token: {exc}"[:2000],
        ), False  # fmt: skip
    return Refreshed(
        outcome="refreshed", refresh=sealed, spent=job.refresh.write,
        expires_at=tokens.expires_at, scopes=tokens.scopes,
    ), True  # fmt: skip


def revoke(job: Revoke, requests: Requests, key: RegistrarKey) -> Revoked:
    """A disconnected server's grant revoked (RFC 7009) at the pinned revocation endpoint,
    the refresh token with its hint, with the client's authentication: what came of it.
    Trouble that passes (no answer, a 5xx) raises ``UnavailableError``, for the next poll."""
    registration = job.registration
    if registration is None or job.refresh is None:
        return Revoked(outcome="none", reason="the connection held no grant")
    endpoint = registration.revocation_endpoint
    if endpoint is None:
        unnamed = Revoked(outcome="not_named", reason="the authorization server names none")
        return _named(job, unnamed)
    if not requests.allowed(endpoint):
        said = Revoked(outcome="failed", reason="its revocation endpoint is not an auth host now")
        return _named(job, said)
    try:
        secret = _secret(job.server, registration, job.secret, key)
        held = _grant(job.server, registration, job.refresh, key)
    except SealingError as exc:
        shut = Revoked(outcome="failed", reason=f"the sealed grant does not open: {exc}")
        return _named(job, shut)
    assert held is not None  # noqa: S101 - checked above
    form = {"token": held, "token_type_hint": REFRESH_HINT}
    try:
        answer = requests.call("POST", endpoint, *_authenticated(registration, secret, form))
    except JobError as exc:
        raise UnavailableError(f"the revocation request failed: {exc}") from None
    if answer.status == 200:
        return _named(job, Revoked(outcome="revoked"))
    if answer.status >= 500:
        raise UnavailableError(f"the revocation endpoint answered HTTP {answer.status}")
    said = Revoked(outcome="failed", reason=f"the revocation endpoint answered {_refusal(answer)}")
    return _named(job, said)


def _named(job: Revoke, said: Revoked) -> Revoked:
    """``said``, naming the retired grant it is of (``Revoke.retired``)."""
    if not job.retired or job.refresh is None:
        return said
    return said.model_copy(update={"retired": job.refresh.write})


def _unrefreshed(job: Watched, failure: RefreshFailure, reason: str) -> tuple[Refreshed, bool]:
    return Refreshed(
        outcome="failed", failure=failure, spent=job.refresh.write, reason=reason[:2000]
    ), False


def _secret(
    server: str, registration: Registration, sealed: Envelope | None, key: RegistrarKey
) -> str | None:
    """A confidential client's secret, opened for its registration alone."""
    if sealed is None or registration.secret is None:
        return None
    bound = registration.bound(
        key.deployment, server, registration.secret, "client_secret", sealed.sealed_at
    )
    return open_value(key, sealed, bound)


def _grant(
    server: str, registration: Registration, sealed: Envelope | None, key: RegistrarKey
) -> str | None:
    """A grant's refresh token, opened for the registration it was issued under alone."""
    if sealed is None:
        return None
    bound = registration.bound(
        key.deployment, server, sealed.write, "refresh_token", sealed.sealed_at
    )
    return open_value(key, sealed, bound)


def _bound(
    job: ExchangeJob, key: RegistrarKey, kind: Literal["verifier", "code"], sealed: Envelope
) -> OAuthBound:
    """What the attempt's verifier or code was sealed for: its registration, as the job
    names it, which opens nothing if control changed it."""
    return job.registration.bound(key.deployment, job.server, job.attempt, kind, sealed.sealed_at)


def _authenticated(
    registration: Registration, secret: str | None, form: Mapping[str, str]
) -> tuple[dict[str, str], str]:
    """A token endpoint request's headers and form body with the client's authentication
    (RFC 6749, 2.3.1): its ID in the form for ``none``, with its secret for
    ``client_secret_post``, or both in a Basic header, form-encoded first."""
    headers = {**_JSON, "Content-Type": "application/x-www-form-urlencoded"}
    fields = dict(form)
    if registration.auth_method == "client_secret_basic" and secret is not None:
        pair = f"{quote(registration.client_id, safe='')}:{quote(secret, safe='')}"
        headers["Authorization"] = "Basic " + base64.b64encode(pair.encode("ascii")).decode()
    else:
        fields["client_id"] = registration.client_id
        if registration.auth_method == "client_secret_post" and secret is not None:
            fields["client_secret"] = secret
    return headers, urlencode(fields)


def _sealed_grant(
    answer: Answer, server: str, registration: Registration, key: RegistrarKey
) -> tuple[Envelope | None, str | None]:
    """A token response's refresh token sealed for control, whatever else of the answer is
    wrong, or why it cannot be kept; neither when the answer holds none."""
    try:
        issued = answer.json().get("refresh_token")
    except JobError:
        return None, None
    if issued is None:
        return None, None
    try:
        value = checked_value(issued, "refresh token")
        bound = registration.bound(
            key.deployment, server, new_write(), "refresh_token", sealed_now()
        )
        return seal_value(public(key), bound, value), None
    except SealingError as exc:
        return None, f"its {exc}"


def _unkept(answer: Answer) -> list[str]:
    """A refresh token too long to keep, as text, to revoke all the same: what the server
    issued, never kept."""
    try:
        issued = answer.json().get("refresh_token")
    except JobError:
        return []
    return [issued] if isinstance(issued, str) and MAX_VALUE < len(issued) <= _UNKEPT else []


def _tokens(answer: Answer, asked: tuple[str, ...] | None, *, refresh: bool) -> Tokens:
    """The token response's tokens (RFC 6749, 5.1): a bearer access token (a response that
    names no type is taken as one), a refresh token (required of a code's exchange,
    optional of a refresh, which may keep the old), its lifetime (seconds, as a number or
    as digits, as some servers send it) and the scopes granted (those asked when it names
    none)."""
    found = answer.json()
    named = found.get("token_type")
    if named is not None and str(named).lower() != "bearer":
        raise JobError("the token response is not a bearer token")
    try:
        access = checked_value(found.get("access_token"), "access token")
        issued = found.get("refresh_token")
        if issued is None and refresh:
            raise SealingError("refresh token is missing")
        kept = checked_value(issued, "refresh token") if issued is not None else None
    except SealingError as exc:
        raise JobError(f"the token response's {exc}") from None
    lifetime = _seconds(found.get("expires_in"))
    expires_at = None
    if lifetime is not None:
        expires_at = int(datetime.now(UTC).timestamp() * 1000) + lifetime * 1000
    scope = found.get("scope")
    scopes = scopes_of(scope) if isinstance(scope, str) else asked
    return Tokens(access, kept, expires_at, scopes)


def _seconds(value: object) -> int | None:
    """A token response's ``expires_in``: an integer, a finite number or a string of digits
    of seconds, at most 10**8; none when it names none."""
    if value is None:
        return None
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 9:
        value = int(value)
    if isinstance(value, float) and math.isfinite(value):
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= 10**8:
        raise JobError("the token response's lifetime is not a number of seconds")
    return value


def _maybe_tokens(answer: Answer) -> list[str]:
    """The tokens a response that was refused holds, to revoke: what is a string of a value's
    shape, never kept."""
    try:
        found = answer.json()
    except JobError:
        return []
    kept: list[str] = []
    for name in ("refresh_token", "access_token"):
        value = found.get(name)
        if isinstance(value, str) and 0 < len(value) <= MAX_VALUE:
            kept.append(value)
    return kept


def _installed(
    provider: str,
    openshell: OpenShell,
    tokens: Tokens,
    exists: bool,
    wanted: Mapping[str, object] | None,
) -> None:
    """The access token installed in the provider, its value in the command's environment
    alone: a new provider created from the generated profile, or, for one that exists, its
    one credential updated with its expiry, which its stable placeholder keeps for the
    running processes (OpenShell's "Keep an Externally Updated Placeholder Stable"). The
    update's ``--wait`` returns once the sandboxes have applied it, 0.03 to 0.21 s after
    their apply in lab F22, which closed the connections that carried the old value: the
    calls the registrar paused may go on then. The create names no expiry: lab F22 gave
    one to ``update`` alone, so the first refresh's update sets it."""
    access = tokens.access
    if exists:
        expiry = (
            ["--credential-expires-at", f"{ACCESS_KEY}={_instant(tokens.expires_at)}"]
            if tokens.expires_at is not None
            else []
        )
        openshell.registered(
            ["provider", "update", provider, "--credential", ACCESS_KEY, *expiry, "--wait"],
            {ACCESS_KEY: access},
        )
        return
    assert wanted is not None  # noqa: S101 - a new provider's profile
    if not has_profile(openshell.json("provider", "profile", "list"), str(wanted["id"])):
        with tempfile.TemporaryDirectory(prefix="ss-profile-") as folder:
            path = Path(folder) / f"{wanted['id']}.yaml"
            path.write_text(yaml.safe_dump(dict(wanted), sort_keys=False), encoding="utf-8")
            openshell.checked("provider", "profile", "lint", "-f", str(path))
            openshell.checked("provider", "profile", "import", "-f", str(path))
    openshell.registered(
        ["provider", "create", "--name", provider, "--type", str(wanted["id"]),
         "--credential", ACCESS_KEY],
        {ACCESS_KEY: access},
    )  # fmt: skip


def _instant(milliseconds: int) -> str:
    """An expiry as ``--credential-expires-at`` takes it (RFC 3339, UTC, lab F22), the
    second it falls in: never later than the token's own."""
    return datetime.fromtimestamp(milliseconds // 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _revoke(
    registration: Registration,
    requests: Requests,
    secret: str | None,
    tokens: Sequence[str | None],
) -> Revocation:
    """Revoke tokens that are not kept (RFC 7009), the refresh token first, with its hint:
    ``not_named`` when the metadata names no revocation endpoint this may reach."""
    endpoint = registration.revocation_endpoint
    if endpoint is None or not requests.allowed(endpoint):
        return "not_named"
    outcome: Revocation = "revoked"
    for index, token in enumerate(token for token in tokens if token is not None):
        form = {"token": token}
        if index == 0:
            form["token_type_hint"] = REFRESH_HINT
        try:
            answer = requests.call("POST", endpoint, *_authenticated(registration, secret, form))
        except JobError:
            outcome = "failed"
            continue
        if answer.status != 200:
            outcome = "failed"
    return outcome


def _failed(
    job: ExchangeJob,
    reason: str,
    refused: bool = False,
    revoked: Revocation | None = None,
    refresh: Envelope | None = None,
) -> Exchanged:
    return Exchanged(
        attempt=job.attempt,
        outcome="failed",
        reason=reason[:2000],
        refused_client=refused,
        revoked=revoked,
        refresh=refresh,
    )


JOBS: Final = {
    "discover": DiscoveryJob,
    "exchange": ExchangeJob,
    "refresh": Watched,
    "revoke": Revoke,
}
"""The jobs control gives, by the key of the one each standard input names."""


def run(
    raw: bytes,
    *,
    key_file: Path,
    cli: str,
    hosts: frozenset[str],
    sandbox: str | None,
    python: str | None,
    private: frozenset[str] = frozenset(),
    spend: Callable[[str], bool] = lambda _: True,
    keep: Callable[[dict[str, object]], bool] = lambda _: True,
) -> dict[str, object]:
    """One job, as its standard input gives it: what it came to. ``spend`` asks the
    registrar, just before an exchange's code is spent, whether it may be; ``keep`` hands
    it the report to tell control should the job go no further, once a refresh token is
    issued, and says whether the registrar kept it."""
    check_environment(dict(os.environ))
    try:
        asked = cast(dict[str, object], json.loads(raw))
        (kind,) = [name for name in JOBS if asked.get(name) is not None]
        job = JOBS[kind].model_validate(asked[kind])
    except (ValueError, AttributeError):
        return {"refused": "the job is not one control gives"}
    try:
        key = read_key(key_file)
        matched(key_file, key)
    except RegistrationError as exc:
        raise UnavailableError(str(exc)) from None
    installs = isinstance(job, ExchangeJob | Watched)
    openshell = OpenShell(check_cli(cli)) if sandbox is not None or installs else None
    requests = Requests(
        hosts,
        cli=openshell.cli if openshell else None,
        sandbox=sandbox,
        python=python,
        private=private,
    )
    try:
        if isinstance(job, DiscoveryJob):
            return discover(job, requests, key).model_dump(mode="json")
        if isinstance(job, Revoke):
            return revoke(job, requests, key).model_dump(mode="json")
        assert openshell is not None  # noqa: S101 - made for an exchange or a refresh
        if isinstance(job, Watched):
            said, updated = refresh(
                job, requests, key, openshell, lambda kept: keep(kept.model_dump(mode="json"))
            )
            return {**said.model_dump(mode="json"), "updated": updated}
        attempt = job.attempt
        report, updated = exchange(
            job, requests, key, openshell, lambda: spend(attempt),
            lambda kept: keep(kept.model_dump(mode="json")),
        )  # fmt: skip
        return {**report.model_dump(mode="json"), "updated": updated}
    finally:
        requests.close()


def _asked_to_spend(attempt: str) -> bool:
    """Ask the registrar, on standard output, whether the attempt's code may be spent now,
    and read its answer on standard input: one line each, ``{"spend": attempt}`` and
    ``{"go": true}``. Anything else is no."""
    return _asked({"spend": attempt})


def _asked_to_keep(report: dict[str, object]) -> bool:
    """Hand the registrar the report to tell control should the job go no further, with
    the refresh token just issued sealed in it, and read whether it kept it:
    ``{"keep": report}`` and ``{"go": true}``. Anything else, the registrar gone among
    them, is no."""
    return _asked({"keep": report})


def _asked(question: dict[str, object]) -> bool:
    """Whether the registrar answers ``go`` to ``question``: a registrar gone, its end of
    the pipes closed (a launcher that stopped, on a host where the job runs in a session of
    its own), is no, and nothing more is written where none reads."""
    try:
        sys.stdout.write(json.dumps(question) + "\n")
        sys.stdout.flush()
        line = sys.stdin.buffer.readline(256)
    except OSError:
        _unheard()
        return False
    try:
        answer = json.loads(line)
    except ValueError:
        return False
    return isinstance(answer, dict) and cast(dict[str, object], answer).get("go") is True


def _unheard() -> None:
    """Standard output sent nowhere from now on: its reader is gone, and what is left to
    print, or flush at the exit, would fail again."""
    with contextlib.suppress(OSError, ValueError):
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        os.close(devnull)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -I -m sandbox_science.launcher.oauth_job",
        description="One auth job of a managed oauth server: a discovery or an exchange.",
    )
    parser.add_argument("--key", type=Path, required=True, help="the registrar's key file")
    parser.add_argument("--openshell", required=True, help="the OpenShell CLI's absolute path")
    parser.add_argument("--sandbox", help="the auth sandbox the requests go through")
    parser.add_argument("--python", help="the auth sandbox's Python")
    parser.add_argument("--host", action="append", default=[], help="an auth host it may reach")
    parser.add_argument(
        "--private-host",
        action="append",
        default=[],
        help="an auth host that may resolve to an address that is not public",
    )
    args = parser.parse_args(argv)
    try:
        harden()
        raw = sys.stdin.buffer.readline(_STDIN_BYTES + 1)
        if len(raw) > _STDIN_BYTES:
            raise UnavailableError("the job is over its byte bound")
        done = run(
            raw,
            key_file=args.key,
            cli=args.openshell,
            hosts=frozenset(host.lower() for host in args.host),
            sandbox=args.sandbox,
            python=args.python,
            private=frozenset(host.lower() for host in args.private_host),
            spend=_asked_to_spend,
            keep=_asked_to_keep,
        )
    except (UnavailableError, RegistrationError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return WAIT
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"error: {type(exc).__name__} in the auth job", file=sys.stderr)
        return WAIT
    try:
        print(json.dumps(done), flush=True)
    except OSError:
        _unheard()  # the registrar gone: what it would have been told is lost with it
        return WAIT
    return 0


if __name__ == "__main__":
    sys.exit(main())
