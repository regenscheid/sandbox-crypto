# SPDX-License-Identifier: MIT
"""A managed ``oauth`` server's connection (docs/specs/managed-connectors-and-skills.md,
MC-51 to MC-60): what is sealed for it, what control gives the registrar to do, and what
the registrar reports back.

- **Sealed.** A connection attempt's PKCE verifier and, once its callback arrives, its
  authorization code, a client secret registration issued, and the grant's refresh token
  (the owner's decision of 2026-12-15: the registrar refreshes and revokes), are each
  sealed to the registrar's key (``seal_value``) with the construction of ``sealing``,
  under a label of their own (``LABEL``), so that no such envelope opens as a credential's
  or the other way round. The associated data (``OAuthBound.associated_data``) binds the
  deployment, the server, the attempt's, the registration's or the grant's ID, what it is
  (``kind``), when it was sealed, and the authorization server's issuer, token and
  revocation endpoints, the client ID, the redirect URI and the resource the value is for:
  a control that hands the registrar another token or revocation endpoint, client or
  redirect URI than the one the value was sealed for gets nothing opened, so that no value
  or token goes where its registration did not say. The plaintext is the value as UTF-8,
  a printable ASCII string.
- **Asked** (``GET /managed/connections``, ``ManagedConnections``): discoveries and
  registrations (``DiscoveryJob``), exchanges of an attempt whose callback arrived
  (``ExchangeJob``), the revocations of grants (``Revoke``): a disconnected server's, and
  each grant the connection no longer holds (``retired``: a reconnect's old one, or one an
  exchange got that control could not take as the connection's), and the connected
  servers the registrar refreshes (``Watched``), each with its sealed refresh token.
- **Reported** (``POST /managed/connections/{server}``, ``ConnectionReport``): what
  discovery found (``Discovered``), the exchange's outcome (``Exchanged``), a refresh's
  (``Refreshed``), and a revocation's (``Revoked``). No report holds a token, a code, a
  verifier or a client secret but sealed; a reason names none.
- **Calls** (``POST /managed/connections/{server}/calls``): the registrar's pause of new
  calls to a server's connectors for a quiet-moment refresh or a revocation (MC-57), and
  its end.
"""

from __future__ import annotations

import ipaddress
import json
import re
from typing import Annotated, Final, Literal, Self
from urllib.parse import urlsplit

from pydantic import AfterValidator, Field, StringConstraints, model_validator

from .managed_connectors import SERVER_NAME, ProviderName, ServerName
from .model import Contract
from .sealing import (
    VERSION,
    Envelope,
    RegistrarKey,
    SealedAt,
    SealingError,
    SealingKey,
    WriteId,
    open_bytes,
    seal_bytes,
)

LABEL: Final = b"sandbox-science managed oauth v1"
"""HKDF's ``info`` for what a connection seals: never a credential's ``sealing.LABEL``."""
ACCESS_KEY: Final = "OAUTH_ACCESS_TOKEN"
"""The provider key of an ``oauth`` server's access token: its connectors send it as
``Authorization: Bearer <placeholder>`` (MC-56)."""
CALLBACK_PATH: Final = "/oauth/callback"
"""The redirect URIs' path on the workspace's origin, each server's
``/oauth/callback/<server>/<segment>`` (MC-52): one a server, so that an authorization
server's answer for one server's client is never taken as another's (RFC 9700, 4.4.2), and
a segment of 22 random characters made at each registration (``SEGMENT``), so that no
server's is a prefix of another's, for an authorization server that matches redirect URIs
by prefix, and none is guessed."""
SEGMENT: Final = r"[A-Za-z0-9_-]{22}"
"""A redirect URI's random segment: 16 random bytes as base64url, unpadded."""
ATTEMPT_SECONDS: Final = 600
"""How long an attempt waits for its callback, and then its exchange (MC-1: 10 minutes)."""
PAUSE_MOST: Final = 90.0
"""The longest one pause of a server's calls, in seconds: a registrar that stops in the
middle of a rotation holds no call longer, and every call waits within ``CONNECTOR_WAIT``
(120 s, CS-34)."""
MAX_VALUE: Final = 8192
"""A token, code, verifier or client secret, in characters at most."""
MAX_JOBS: Final = 64
_REASON: Final = 2000

Millis = Annotated[int, Field(strict=True, ge=0, lt=2**53)]
"""A time in milliseconds since the Unix epoch."""
_HOST: Final = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")
"""A host name as the auth hosts list one: what ``Host`` takes, and every host an https URL
of a connection may name."""
_CALLBACK: Final = re.compile(rf"{re.escape(CALLBACK_PATH)}/({SERVER_NAME})/({SEGMENT})")
Segment = Annotated[str, StringConstraints(pattern=rf"^{SEGMENT}$")]


def https_url(value: str) -> str:
    """An ``https://`` URL with a host name, no user, no fragment and no space, printable
    ASCII of at most 2,048 characters: what every endpoint of a connection must be (MC-53).
    A host that is an IP address is refused: every host the auth jobs reach is a name the
    operator lists (MC-35)."""
    if not 0 < len(value) <= 2048 or not value.isascii() or not value.isprintable():
        raise ValueError("not a printable ASCII URL of at most 2048 characters")
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname or " " in value or "#" in value:
        raise ValueError("not an https:// URL with a host and no fragment")
    if "@" in parts.netloc:
        raise ValueError("an https URL with a user name or password is refused")
    try:
        parts.port  # noqa: B018 - raises for a port that is no number
    except ValueError:
        raise ValueError("not an https:// URL with a valid port") from None
    if _address(parts.hostname):
        raise ValueError("an https URL whose host is an IP address is refused")
    if _HOST.fullmatch(parts.hostname) is None:
        raise ValueError("an https URL whose host is not a host name the auth hosts may list")
    return value


def _address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


LOOPBACK: Final = frozenset({"127.0.0.1", "localhost", "::1"})


def redirect_uri(value: str) -> str:
    """A server's callback on the workspace:
    ``https://HOST[:PORT]/oauth/callback/<server>/<segment>``, or on a host its loopback
    address over plain HTTP with its port, which MCP allows without TLS."""
    if not 0 < len(value) <= 2048 or not value.isascii() or not value.isprintable():
        raise ValueError("not a printable ASCII URL")
    parts = urlsplit(value)
    if (
        _CALLBACK.fullmatch(parts.path) is None
        or parts.query
        or "#" in value
        or "@" in parts.netloc
    ):
        raise ValueError(
            f"a redirect URI is the workspace's {CALLBACK_PATH}/<server>/<22 random "
            "characters>, and nothing more"
        )
    try:
        port = parts.port
    except ValueError:
        raise ValueError("not a redirect URI with a valid port") from None
    if parts.scheme == "https" and parts.hostname and not _address(parts.hostname):
        return value
    if parts.scheme == "http" and parts.hostname in LOOPBACK and port is not None:
        return value
    raise ValueError("a redirect URI is https://, or http:// on a loopback address and port")


def callback_of(origin: str, server: str, segment: str) -> str:
    """``server``'s redirect URI on the workspace at ``origin``, with its random
    ``segment``; a ValueError when that is not one a redirect URI may be."""
    return redirect_uri(f"{origin.rstrip('/')}{CALLBACK_PATH}/{server}/{segment}")


def callback_parts(uri: str) -> tuple[str, str]:
    """The server a redirect URI is for, and its random segment."""
    found = _CALLBACK.fullmatch(urlsplit(redirect_uri(uri)).path)
    assert found is not None  # noqa: S101 - redirect_uri checked it
    return found.group(1), found.group(2)


def server_of(uri: str) -> str:
    """The server a redirect URI is for."""
    return callback_parts(uri)[0]


def origin_of(uri: str) -> str:
    """A redirect URI's origin: its scheme, host and port."""
    parts = urlsplit(redirect_uri(uri))
    return f"{parts.scheme}://{parts.netloc}"


def same_host(url: str, other: str) -> bool:
    """Whether two https URLs name the same host and port."""
    first, second = urlsplit(url), urlsplit(other)
    return (first.hostname, first.port or 443) == (second.hostname, second.port or 443)


HttpsUrl = Annotated[str, AfterValidator(https_url)]
RedirectUri = Annotated[str, AfterValidator(redirect_uri)]
Scope = Annotated[str, StringConstraints(pattern=r"^[\x21\x23-\x5B\x5D-\x7E]{1,128}$")]
"""An OAuth scope token (RFC 6749, 3.3)."""
Scopes = Annotated[tuple[Scope, ...], Field(max_length=32)]
ClientId = Annotated[str, StringConstraints(pattern=r"^[\x21-\x7e]{1,256}$")]
AuthMethod = Literal["none", "client_secret_basic", "client_secret_post"]
"""How the client authenticates at the token endpoint (RFC 7591, ``none`` preferred)."""
Host = Annotated[str, StringConstraints(pattern=r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$")]
Reason = Annotated[str, StringConstraints(max_length=_REASON)]
Kind = Literal["verifier", "code", "client_secret", "refresh_token"]


class OAuthBound(Contract):
    """What a connection's sealed value is for, its associated data: the deployment, the
    server, the attempt's (or the registration's) ID, what the value is, when it was
    sealed, and the authorization server, client and redirect URI it may be used with, and
    where its tokens may be revoked (none: nowhere)."""

    deployment: Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9.:/-]{0,126}$")]
    server: ServerName
    write: WriteId
    kind: Kind
    sealed_at: SealedAt
    issuer: HttpsUrl
    token_endpoint: HttpsUrl
    revocation_endpoint: HttpsUrl | None
    client_id: ClientId
    redirect_uri: RedirectUri
    resource: HttpsUrl

    def associated_data(self, key: str) -> bytes:
        """The AEAD's associated data for the sealing key ``key`` (its ID): JSON with its
        keys sorted, no spaces, ASCII only."""
        document = {**self.model_dump(mode="json"), "key": key, "version": VERSION}
        return json.dumps(document, sort_keys=True, separators=(",", ":")).encode("ascii")


def checked_value(value: object, kind: str) -> str:
    """A sealed value as it may be: 1 to ``MAX_VALUE`` printable ASCII characters, no
    space; a ``SealingError`` naming ``kind``, never the value, otherwise."""
    if (
        not isinstance(value, str)
        or not 0 < len(value) <= MAX_VALUE
        or not value.isascii()
        or not value.isprintable()
        or " " in value
    ):
        raise SealingError(f"the {kind} is not 1 to {MAX_VALUE} printable ASCII characters")
    return value


def seal_value(key: SealingKey, bound: OAuthBound, value: str) -> Envelope:
    """``value`` sealed to ``key`` for ``bound``."""
    if key.deployment != bound.deployment:
        raise SealingError(f"the key is {key.deployment}'s, not {bound.deployment}'s")
    data = checked_value(value, bound.kind).encode("ascii")
    return seal_bytes(
        key,
        data,
        bound.associated_data(key.id),
        label=LABEL,
        write=bound.write,
        sealed_at=bound.sealed_at,
    )


def open_value(key: RegistrarKey, envelope: Envelope, bound: OAuthBound) -> str:
    """The value ``envelope`` holds, once it opens with ``key`` for ``bound``."""
    if (
        envelope.write != bound.write
        or envelope.sealed_at != bound.sealed_at
        or key.deployment != bound.deployment
    ):
        raise SealingError(f"the {bound.kind} was not sealed for this attempt")
    opened = open_bytes(
        key,
        envelope,
        bound.associated_data,
        label=LABEL,
        refused=f"the {bound.kind} does not open for this server, authorization server and client",
        other_key=f"the {bound.kind} was sealed to another key",
    )
    try:
        text = opened.decode("ascii")
    except UnicodeDecodeError:
        raise SealingError(f"the {bound.kind} is not ASCII") from None
    return checked_value(text, bound.kind)


class Registration(Contract):
    """What discovery found of a server and the client it registered (MC-53): never a
    secret. ``secret`` names the registration whose sealed client secret control keeps,
    for a confidential client."""

    issuer: HttpsUrl
    authorization_endpoint: HttpsUrl
    token_endpoint: HttpsUrl
    revocation_endpoint: HttpsUrl | None = None
    resource: HttpsUrl
    scopes: Scopes = ()
    """The scopes the server asks: ``WWW-Authenticate``'s ``scope``, else its metadata's
    ``scopes_supported``; none, and no ``scope`` is sent."""
    supported: Scopes | None = None
    """Its protected resource metadata's ``scopes_supported``, when it lists them: what an
    attempt may ask when no project's policy names the scopes (MC-58)."""
    iss_required: bool = False
    """The authorization server says it sends ``iss`` with its answer (RFC 9207)."""
    auth_method: AuthMethod
    client_id: ClientId
    redirect_uri: RedirectUri
    secret: WriteId | None = None

    def bound(
        self, deployment: str, server: str, write: str, kind: Kind, sealed_at: int
    ) -> OAuthBound:
        """What a value sealed for this registration is bound to."""
        return OAuthBound(
            deployment=deployment,
            server=server,
            write=write,
            kind=kind,
            sealed_at=sealed_at,
            issuer=self.issuer,
            token_endpoint=self.token_endpoint,
            revocation_endpoint=self.revocation_endpoint,
            client_id=self.client_id,
            redirect_uri=self.redirect_uri,
            resource=self.resource,
        )

    def pinned(self) -> str | None:
        """Why its endpoints are not all on its issuer's own host, or None: no endpoint is
        taken on another host, so that no server's metadata names another authorization
        server's endpoints as its own (RFC 9700, 4.4)."""
        for name in ("authorization_endpoint", "token_endpoint", "revocation_endpoint"):
            value = getattr(self, name)
            if value is not None and not same_host(value, self.issuer):
                return f"its {name} is not on its issuer's host"
        return None


class DiscoveryJob(Contract):
    """A discovery and registration to make (MC-53): the server's URL, the redirect URI
    to register, and the scopes the record lists, if any."""

    server: ServerName
    write: WriteId
    """This discovery's ID, which a client secret it gets is sealed under."""
    url: HttpsUrl
    redirect_uri: RedirectUri
    scopes: Scopes = ()


class ExchangeJob(Contract):
    """An attempt's exchange (MC-54): its sealed verifier and code, and, for a
    confidential client, the client secret sealed at its registration; the registration
    each was sealed for, which opens nothing if it is not the one they name; and until
    when control takes its outcome, past which no code is spent."""

    server: ServerName
    provider: ProviderName
    attempt: WriteId
    registration: Registration
    scopes: Scopes = ()
    """The scopes the attempt asked."""
    verifier: Envelope
    code: Envelope
    secret: Envelope | None = None
    until: Millis
    refresh: Envelope | None = None
    """For a reconnect, the live grant's sealed refresh token, which control queues for
    revocation once the new grant is installed: the registrar checks it has told control
    of every refresh made with it first; the job does not open it."""

    @model_validator(mode="after")
    def _secret(self) -> Self:
        if (self.secret is None) != (self.registration.secret is None):
            raise ValueError("a confidential client's exchange has its sealed client secret")
        return self


class Revoke(Contract):
    """A grant to revoke (MC-59), its sealed refresh token with the registration and client
    secret it was issued under: a disconnected server's, none when it holds no grant (an
    exchange that never stored one), which is said so; or, ``retired``, one the connection
    no longer holds, queued until it is revoked or its revocation reported failed: a
    reconnect's old grant, or one an exchange got that control could not take as the
    connection's (a disconnect that came during it)."""

    server: ServerName
    provider: ProviderName
    registration: Registration | None = None
    refresh: Envelope | None = None
    secret: Envelope | None = None
    retired: bool = False

    @model_validator(mode="after")
    def _queued(self) -> Self:
        if self.retired and (self.registration is None or self.refresh is None):
            raise ValueError("a retired grant's revocation has its registration and token")
        return self


class Watched(Contract):
    """A connected server whose access token the registrar refreshes (MC-57, MC-58): the
    grant's sealed refresh token, with the registration and client secret it was issued
    under, the access token's expiry, and ``rotate`` when a call was answered 401 since its
    last refresh."""

    server: ServerName
    provider: ProviderName
    rotate: bool = False
    registration: Registration
    refresh: Envelope
    secret: Envelope | None = None
    expires_at: Millis | None = None
    obtained_at: Millis | None = None
    """When the access token was obtained (its exchange or last refresh): a token whose
    response named no lifetime is refreshed by it (``oauth_registrar.UNTIMED``)."""


class ManagedConnections(Contract):
    """``GET /managed/connections``: what the registrar has to do."""

    discover: tuple[DiscoveryJob, ...] = Field(default=(), max_length=MAX_JOBS)
    exchange: tuple[ExchangeJob, ...] = Field(default=(), max_length=MAX_JOBS)
    revoke: tuple[Revoke, ...] = Field(default=(), max_length=MAX_JOBS)
    watch: tuple[Watched, ...] = Field(default=(), max_length=MAX_JOBS)


class Discovered(Contract):
    """A discovery's outcome: the registration made, with its client secret sealed when
    one was issued; the host the helper policy lacks; or why it failed."""

    kind: Literal["discovered"] = "discovered"
    write: WriteId
    outcome: Literal["registered", "awaiting_auth_hosts", "failed"]
    registration: Registration | None = None
    secret: Envelope | None = None
    host: Host | None = None
    reason: Reason = ""

    @model_validator(mode="after")
    def _shape(self) -> Self:
        registered = self.outcome == "registered"
        if registered != (self.registration is not None):
            raise ValueError("a registered discovery, and only one, names its registration")
        if (self.outcome == "awaiting_auth_hosts") != (self.host is not None):
            raise ValueError("a discovery awaiting the auth hosts, and only one, names its host")
        named = self.registration is not None and self.registration.secret is not None
        if named != (self.secret is not None):
            raise ValueError("a confidential client's registration has its sealed secret")
        return self


Revocation = Literal["revoked", "failed", "not_named"]
"""What came of an RFC 7009 revocation: done, refused or unreached, or not made since the
authorization server names no revocation endpoint this may reach."""


class Exchanged(Contract):
    """An exchange's outcome: connected, with the scopes granted, the access token's
    expiry and the new grant's refresh token sealed in the job (``refresh``); or failed,
    with why, whether the client was refused (``invalid_client``: the next connect
    registers anew), the grant's refresh token sealed when one was issued that could not be
    installed, which control queues for revocation, and, when tokens were issued that could
    not be sealed, whether they were revoked. A report of an attempt control no longer has
    exchanging is never the connection's: a grant it holds is queued for revocation."""

    kind: Literal["exchanged"] = "exchanged"
    attempt: WriteId
    outcome: Literal["connected", "failed"]
    scopes: Scopes = ()
    expires_at: Millis | None = None
    reason: Reason = ""
    refused_client: bool = False
    revoked: Revocation | None = None
    refresh: Envelope | None = None

    @model_validator(mode="after")
    def _grant(self) -> Self:
        if self.outcome == "connected" and self.refresh is None:
            raise ValueError("a connected exchange holds its sealed refresh token")
        return self


RefreshFailure = Literal["invalid_grant", "invalid_client", "transient", "provider_missing"]
"""Why a refresh failed: the grant refused (revoked, expired: a reconnect), the client
refused (a reconnect, registering anew), trouble that passes (tried again in the window),
or the server's provider gone from the gateway, or of another profile than the
registrar's, onto whose ordinary credential no token is pushed (a reconnect)."""


class Refreshed(Contract):
    """The registrar's refresh of a connected server's access token (MC-57): refreshed,
    with the new token's expiry, the scopes the answer names, and the refresh token it
    issued in place of the old, sealed in the job (``refresh``; none when it kept the old);
    or failed, with why. ``spent`` names the sealed refresh token it was made with (its
    write), which control checks is the one it holds. Never a token."""

    kind: Literal["refresh"] = "refresh"
    outcome: Literal["refreshed", "failed"]
    spent: WriteId
    failure: RefreshFailure | None = None
    refresh: Envelope | None = None
    expires_at: Millis | None = None
    scopes: Scopes | None = None
    reason: Reason = ""

    @model_validator(mode="after")
    def _shape(self) -> Self:
        if (self.outcome == "failed") != (self.failure is not None):
            raise ValueError("a failed refresh, and only one, says why")
        return self


class Revoked(Contract):
    """What came of a revocation (MC-59): its grant revoked, the revocation refused or
    unreached, none made since the authorization server names no revocation endpoint, or
    none to make (``none``: it held no grant); ``retired`` names the queued grant it was
    (``Revoke.retired``), by its sealed refresh token's write; and ``orphan`` one the
    registrar revoked itself, as control never took a report of it (refused, or not taken
    in time), for control to show."""

    kind: Literal["revoked"] = "revoked"
    outcome: Literal["revoked", "failed", "not_named", "none"]
    reason: Reason = ""
    retired: WriteId | None = None
    orphan: bool = False

    @model_validator(mode="after")
    def _named(self) -> Self:
        if self.orphan and self.retired is None:
            raise ValueError("a grant the registrar revoked itself is named (retired)")
        return self


type ConnectionReport = Annotated[
    Discovered | Exchanged | Refreshed | Revoked, Field(discriminator="kind")
]


class Reported(Contract):
    """``POST /managed/connections/{server}``'s body."""

    report: ConnectionReport


class CallsAsked(Contract):
    """``POST /managed/connections/{server}/calls``: pause new calls to the server's
    connectors for at most ``pause`` seconds, or end the pause."""

    pause: Annotated[float, Field(gt=0, le=PAUSE_MOST)] | None = None
    resume: bool = False

    @model_validator(mode="after")
    def _one(self) -> Self:
        if (self.pause is None) == (not self.resume):
            raise ValueError("ask a pause or its end")
        return self


class CallsAnswer(Contract):
    """The server's requests in flight at its connectors, and whether its calls are
    paused."""

    in_flight: Annotated[int, Field(ge=0)]
    paused: bool


_PARAMETER: Final = re.compile(r'([A-Za-z0-9_-]+)\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^\s,"]+))')
_SCOPE_TOKEN: Final = re.compile(r"[\x21\x23-\x5B\x5D-\x7E]{1,128}")
MAX_CHALLENGE: Final = 8192


def challenge(header: str) -> dict[str, str]:
    """The parameters of a ``WWW-Authenticate`` header's ``Bearer`` challenge (RFC 6750 3,
    RFC 9728 5.1): ``error``, ``scope``, ``resource_metadata`` and the others, each once,
    the first kept; none for a header past ``MAX_CHALLENGE`` characters or without a
    ``Bearer`` challenge. What a server says there is its word alone."""
    if len(header) > MAX_CHALLENGE:
        return {}
    found = re.search(r"(?i)(?:^|,)\s*Bearer(?:\s+|$)", header)
    if found is None:
        return {}
    rest = header[found.end() :]
    following = re.search(r",\s*[A-Za-z][A-Za-z0-9!#$%&'*+.^_`|~-]*\s+[A-Za-z0-9_-]+\s*=", rest)
    params: dict[str, str] = {}
    for name, quoted, bare in _PARAMETER.findall(rest[: following.start()] if following else rest):
        value = re.sub(r"\\(.)", r"\1", quoted) if quoted else bare
        params.setdefault(name.lower(), value)
    return params


def scopes_of(text: str) -> tuple[str, ...]:
    """The scope tokens of a space-separated ``scope`` value, each once, at most 32; any
    that is not a scope token is left out."""
    tokens = [token for token in text.split(" ") if _SCOPE_TOKEN.fullmatch(token)]
    return tuple(dict.fromkeys(tokens))[:32]
