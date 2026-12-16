# SPDX-License-Identifier: MIT
"""Login through Authentik's forward auth (D104): the signed token its proxy outpost sends.

Behind Traefik with Authentik's forward auth, every request that reaches the workspace
was admitted by Authentik, and its proxy outpost adds headers that say who the user is.
``X-authentik-username`` and ``X-authentik-groups`` are plain text that anything able to
reach the workspace's port could send, so they are never read. The outpost also sends
``X-authentik-jwt``: the OAuth access token Authentik issued to the outpost for this
user, a JWT. The settings pin how it is signed (``algorithm``), exactly one of:

- ``HS256``: a MAC under the provider's client secret, which the workspace reads from
  ``secret_file``. Authentik 2026.8 signs every proxy provider's tokens so: its
  ``ProxyProvider.set_oauth_defaults`` sets the provider's ``signing_key`` to None at each
  server start, whatever an administrator chose. Whoever holds the secret can mint a
  token, so the file must be closed to other users (``SharedSecret``), and is re-read
  when it changes.
- ``RS256``: a signature by the provider's signing key, whose public half is in the
  provider's JWKS, fetched from ``jwks_url`` (``KeySet``); the token's ``kid`` names the
  key, and the key's own ``alg``, if the JWKS gives one, must be ``RS256``.

``Verifier`` believes a token only when all of these hold:

- it is at most ``MAX_TOKEN`` characters and its header names exactly the configured
  algorithm: any other, ``none`` included, is refused, so neither a MAC under a public
  key nor an unsigned token passes;
- the signature verifies, ``iss`` is exactly the configured issuer, ``aud`` names the
  configured audience (the provider's client ID), and ``exp`` has not passed, with
  ``LEEWAY_SECONDS`` of leeway (also for ``iat`` and ``nbf``);
- ``sub`` is a non-empty name without control characters, at most ``MAX_SUB``
  characters: the user's stable identifier, which names them whatever their username;
- ``preferred_username`` is a non-empty name without control characters whose author,
  ``authentik:<username>``, is a name the records keep (``contracts.model.UserName``:
  printable as Python has it, so no separator but the space, such as a no-break space or
  a line separator, and at most 128 bytes, ``MAX_USER_BYTES`` for the username): a
  session is never opened for a user the records could not name as an author, and
  ``groups`` is a list of names that contains the configured user group.

The admin group, when configured, decides ``admin``; without one every admitted user is
an admin, as every logged-in user was before (app.py). Anything else is a refusal, with a
reason the guard logs and shows; never a fallback to the plain headers. The secret is
never logged or shown.

The JWKS is fetched without redirects, proxies or cookies, at most ``MAX_JWKS_BYTES``,
within ``FETCH_SECONDS``. Keys are used for ``REFRESH_SECONDS`` after a fetch; a token
whose ``kid`` is unknown, or keys older than that, ask for a new fetch, at most once per
``RETRY_SECONDS`` however many requests ask. A failed fetch keeps keys that are still
fresh, and otherwise leaves none: a token is then refused, never accepted unchecked.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import time
import unicodedata
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal, cast
from urllib.parse import urlsplit

import aiohttp
import jwt
from jwt import PyJWK
from pydantic import TypeAdapter, ValidationError

from sandbox_science.contracts.model import UserName

_log = logging.getLogger(__name__)

HEADER: Final = "X-authentik-jwt"
"""The header Authentik's proxy outpost puts the token in."""
ALGORITHMS: Final = frozenset(
    ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512")
)
"""Signature algorithms a token may name: public-key ones only, never a MAC."""
MAX_TOKEN: Final = 8000
"""Below aiohttp's limit on a header line, which answers 400 before the guard."""
MAX_JWKS_BYTES: Final = 64 * 1024
MAX_KEYS: Final = 32
MAX_USER: Final = 150
"""Authentik's own limit on a username."""
MAX_USER_BYTES: Final = 118
"""The longest username, in UTF-8, whose author ``authentik:<username>`` fits the 128 bytes
the control store's records give a user's name."""
AUTHOR: Final = "authentik:"
"""Prefixes an Authentik user's name as a record's author (``identity.FORWARD_AUTHOR``)."""
_AUTHOR_NAME: Final = TypeAdapter(UserName)
MAX_SUB: Final = 255
"""The longest ``sub`` believed: Authentik's are a hash, an ID, a username or an email."""
MAX_GROUPS: Final = 512
LEEWAY_SECONDS: Final = 30.0
REFRESH_SECONDS: Final = 900.0
RETRY_SECONDS: Final = 10.0
FETCH_SECONDS: Final = 5.0
MIN_SECRET_BYTES: Final = 32
"""A shorter HMAC key is refused (RFC 7518, 3.2: at least the hash's 256 bits)."""
MAX_SECRET_BYTES: Final = 4096
SECRET_CHECK_SECONDS: Final = 5.0
"""How often, at most, the secret file is looked at for a change."""
Algorithm = Literal["HS256", "RS256"]

Fetch = Callable[[str], Awaitable[bytes]]


class TokenRefusedError(Exception):
    """A token that is not believed; the message says why, without the token."""


@dataclass(frozen=True, kw_only=True)
class ForwardAuthSettings:
    """``serve``'s ``--forward-auth-*`` options (cli.py): ``algorithm`` is pinned, with
    ``secret_file`` for ``HS256`` or ``jwks_url`` for ``RS256``, never both."""

    algorithm: Algorithm
    issuer: str
    audience: str
    user_group: str
    jwks_url: str | None = None
    secret_file: Path | None = None
    admin_group: str | None = None
    header: str = HEADER

    def __post_init__(self) -> None:
        if self.algorithm == "HS256":
            if self.secret_file is None or self.jwks_url is not None:
                raise ValueError("HS256 takes the secret file, and no JWKS URL")
        elif self.algorithm == "RS256":
            if self.jwks_url is None or self.secret_file is not None:
                raise ValueError("RS256 takes the JWKS URL, and no secret file")
            parts = urlsplit(self.jwks_url)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                raise ValueError("the JWKS URL must be an http or https URL")
            if parts.username is not None or parts.password is not None or parts.fragment:
                raise ValueError("the JWKS URL carries no credentials or fragment")
        else:
            raise ValueError("the algorithm is HS256 or RS256")
        if not self.issuer or not self.audience:
            raise ValueError("forward auth needs the issuer and the audience")
        for group in (self.user_group, self.admin_group):
            if group is not None and not _name(group):
                raise ValueError("a group is a non-empty name without control characters")
        if not self.header or not all(
            char.isascii() and (char.isalnum() or char == "-") for char in self.header
        ):
            raise ValueError("the header name is letters, digits and hyphens")


class SharedSecret:
    """The provider's client secret, from a file closed to other users: read at start,
    where a missing, empty, short or open file is a ``ValueError``, and again when the
    file changes, looked at no more than every ``SECRET_CHECK_SECONDS``. A change that
    leaves it unusable leaves no secret: every token is then refused."""

    def __init__(self, path: Path, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.path = path
        self._clock = clock
        self._seen, self._value = self._read()
        self._checked = clock()

    def _read(self) -> tuple[tuple[int, int, int], bytes]:
        path = self.path
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK)
        except OSError as error:
            raise ValueError(f"cannot read the secret file {path}: {error.strerror}") from None
        with os.fdopen(descriptor, "rb") as stream:
            found = os.fstat(stream.fileno())
            if not stat.S_ISREG(found.st_mode):
                raise ValueError(f"the secret file {path} is not a regular file")
            if found.st_mode & 0o037:
                raise ValueError(
                    f"the secret file {path} is open to others: chmod 600 (or 640) {path}"
                )
            value = stream.read(MAX_SECRET_BYTES + 1).rstrip(b"\r\n")
        if not value:
            raise ValueError(f"the secret file {path} is empty")
        if len(value) > MAX_SECRET_BYTES:
            raise ValueError(f"the secret file {path} is larger than a client secret")
        if len(value) < MIN_SECRET_BYTES:
            raise ValueError(f"the secret in {path} is shorter than {MIN_SECRET_BYTES} bytes")
        return (found.st_ino, found.st_mtime_ns, found.st_size), value

    def value(self) -> bytes:
        """The secret now; TokenRefusedError when the file no longer holds a usable one."""
        now = self._clock()
        if now - self._checked >= SECRET_CHECK_SECONDS:
            self._checked = now
            try:
                found = os.stat(self.path)
                seen = (found.st_ino, found.st_mtime_ns, found.st_size)
                if seen != self._seen:
                    self._seen, self._value = self._read()
                    _log.info("the forward-auth secret file changed; it was read again")
            except (OSError, ValueError) as error:
                _log.warning("the forward-auth secret is not usable: %s", error)
                self._seen, self._value = (0, 0, 0), b""
        if not self._value:
            raise TokenRefusedError("the workspace's copy of the provider's secret is not usable")
        return self._value


@dataclass(frozen=True)
class SigningKey:
    """A key from the JWKS, with the ``alg`` the JWKS gave it, if any."""

    key: PyJWK
    algorithm: str | None


@dataclass(frozen=True)
class Claimed:
    """Who a believed token names."""

    user: str
    sub: str
    """The token's ``sub``: who the user is, whatever their username."""
    admin: bool
    expires: float
    """Until when the token is believed, in seconds since the epoch: its ``exp`` with the
    leeway verification allows, so that a session opened from it lasts exactly as long."""


def _name(value: object, limit: int = MAX_USER) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= limit
        and value == value.strip()
        and not any(unicodedata.category(char).startswith("C") for char in value)
    )


def _recorded(user: str) -> bool:
    """Whether the records can name ``user``'s author, ``authentik:<user>``, as they name
    every author (``UserName``): the same rule, so that no session is opened for a user
    whose changes the records could not attribute."""
    try:
        _AUTHOR_NAME.validate_python(AUTHOR + user)
    except ValidationError:
        return False
    return True


async def fetch_url(url: str) -> bytes:
    """GET ``url`` once: no redirect, no proxy from the environment, a bounded answer."""
    timeout = aiohttp.ClientTimeout(total=FETCH_SECONDS)
    async with (
        aiohttp.ClientSession(timeout=timeout, trust_env=False) as session,
        session.get(url, allow_redirects=False, headers={"Accept": "application/json"}) as answer,
    ):
        if answer.status != 200:
            raise OSError(f"the JWKS URL answered {answer.status}")
        body = await answer.content.read(MAX_JWKS_BYTES + 1)
        if len(body) > MAX_JWKS_BYTES:
            raise OSError("the JWKS is larger than the workspace reads")
        return body


def parse_keys(body: bytes) -> dict[str, SigningKey]:
    """A JWKS's signing keys by ``kid``: RSA and EC keys only; others are skipped."""
    try:
        found = json.loads(body)
    except (ValueError, UnicodeDecodeError) as error:
        raise ValueError("the JWKS is not JSON") from error
    listed = cast(dict[str, object], found).get("keys") if isinstance(found, dict) else None
    if not isinstance(listed, list):
        raise ValueError("the JWKS has no list of keys")
    keys: dict[str, SigningKey] = {}
    for item in cast(list[object], listed)[:MAX_KEYS]:
        if not isinstance(item, dict):
            continue
        entry = cast(dict[str, object], item)
        kid = entry.get("kid")
        if not isinstance(kid, str) or not kid or kid in keys:
            continue
        if entry.get("kty") not in ("RSA", "EC") or entry.get("use", "sig") != "sig":
            continue
        named = entry.get("alg")
        if named is not None and named not in ALGORITHMS:
            continue
        try:
            keys[kid] = SigningKey(PyJWK(entry), named if isinstance(named, str) else None)
        except (jwt.PyJWKError, jwt.InvalidKeyError, ValueError, TypeError):
            continue
    return keys


class KeySet:
    """The provider's public keys, from its JWKS URL, cached with a bounded refresh."""

    def __init__(
        self, url: str, *, fetch: Fetch = fetch_url, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.url = url
        self._fetch = fetch
        self._clock = clock
        self._keys: dict[str, SigningKey] = {}
        self._fetched: float | None = None
        self._tried: float | None = None
        self._lock = asyncio.Lock()

    def _fresh(self, now: float) -> bool:
        return self._fetched is not None and now - self._fetched < REFRESH_SECONDS

    async def key(self, kid: str) -> SigningKey:
        """The key named ``kid``; TokenRefusedError when the keys are unknown or stale."""
        async with self._lock:
            now = self._clock()
            fresh = self._fresh(now)
            wanted = not fresh or kid not in self._keys
            if wanted and (self._tried is None or now - self._tried >= RETRY_SECONDS):
                self._tried = now
                try:
                    keys = parse_keys(await self._fetch(self.url))
                except (OSError, TimeoutError, ValueError, aiohttp.ClientError) as error:
                    _log.warning("Authentik's JWKS could not be fetched: %s", error)
                    if not fresh:
                        self._keys, self._fetched = {}, None
                else:
                    self._keys, self._fetched = keys, now
            if not self._fresh(self._clock()):
                raise TokenRefusedError("Authentik's signing keys could not be fetched")
            found = self._keys.get(kid)
            if found is None:
                raise TokenRefusedError("the token's signing key is not one of the provider's")
            return found


class Verifier:
    """Believes Authentik's forward-auth token only as the module's docstring says."""

    def __init__(
        self,
        settings: ForwardAuthSettings,
        *,
        keys: KeySet | None = None,
        secret: SharedSecret | None = None,
    ) -> None:
        """``ValueError`` when the HS256 secret file is missing, empty, short or open."""
        self.settings = settings
        self.keys: KeySet | None = None
        self.secret: SharedSecret | None = None
        if settings.algorithm == "HS256":
            assert settings.secret_file is not None  # noqa: S101 - the settings checked it
            self.secret = secret if secret is not None else SharedSecret(settings.secret_file)
        else:
            assert settings.jwks_url is not None  # noqa: S101 - the settings checked it
            self.keys = keys if keys is not None else KeySet(settings.jwks_url)

    @property
    def header(self) -> str:
        return self.settings.header

    @property
    def sign_out(self) -> str | None:
        """Where the user signs out of Authentik: its proxy outpost's sign-out on
        Authentik's host, the issuer's, which domain-level forward auth reaches. None when
        the issuer is not an https URL."""
        parts = urlsplit(self.settings.issuer)
        if parts.scheme != "https" or not parts.hostname or "@" in parts.netloc:
            return None
        return f"https://{parts.netloc}/outpost.goauthentik.io/sign_out"

    async def verify(self, token: str) -> Claimed:
        settings = self.settings
        if not token or len(token) > MAX_TOKEN:
            raise TokenRefusedError("the token is empty or too long")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise TokenRefusedError("the token is not a JWT") from None
        algorithm, kid = header.get("alg"), header.get("kid")
        if algorithm != settings.algorithm:
            raise TokenRefusedError(
                f"the token's algorithm is not the configured {settings.algorithm}"
            )
        key: Any
        if self.secret is not None:
            key = self.secret.value()
        else:
            assert self.keys is not None  # noqa: S101 - RS256 has its keys
            if not isinstance(kid, str) or not kid:
                raise TokenRefusedError("the token names no signing key")
            found = await self.keys.key(kid)
            if found.algorithm is not None and found.algorithm != algorithm:
                raise TokenRefusedError("the token's algorithm is not its key's")
            key = found.key.key
        try:
            claims = jwt.decode(
                token,
                key=key,
                algorithms=[settings.algorithm],
                audience=settings.audience,
                issuer=settings.issuer,
                leeway=LEEWAY_SECONDS,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except jwt.ExpiredSignatureError:
            raise TokenRefusedError("the token has expired") from None
        except jwt.InvalidIssuerError:
            raise TokenRefusedError("the token's issuer is not the configured one") from None
        except jwt.InvalidAudienceError:
            raise TokenRefusedError("the token is not for the configured audience") from None
        except (jwt.PyJWTError, ValueError, TypeError):
            raise TokenRefusedError("the token's signature or claims are not valid") from None
        return self._claimed(cast(Mapping[str, object], claims))

    def _claimed(self, claims: Mapping[str, object]) -> Claimed:
        settings = self.settings
        sub = claims.get("sub")
        if not _name(sub, MAX_SUB):
            raise TokenRefusedError("the token names no usable subject (sub)")
        user = claims.get("preferred_username")
        if not _name(user) or len(cast(str, user).encode()) > MAX_USER_BYTES:
            raise TokenRefusedError("the token names no usable username")
        if not _recorded(cast(str, user)):
            raise TokenRefusedError(
                "the token's username has a character the workspace's records do not take "
                "in a name: a separator other than the space, such as a no-break space or a "
                "line separator, or another one that is not printable; rename the user in "
                "Authentik"
            )
        groups = claims.get("groups")
        if not isinstance(groups, list):
            raise TokenRefusedError("the token lists no groups")
        names = cast(list[object], groups)
        if len(names) > MAX_GROUPS or not all(isinstance(name, str) for name in names):
            raise TokenRefusedError("the token's groups are not a list of names")
        if settings.user_group not in names:
            raise TokenRefusedError(f"the user is not in the group {settings.user_group}")
        expires = claims.get("exp")
        if not isinstance(expires, int | float) or isinstance(expires, bool):
            raise TokenRefusedError("the token's expiry is not a time")
        admin = settings.admin_group is None or settings.admin_group in names
        believed = float(expires) + LEEWAY_SECONDS
        return Claimed(user=cast(str, user), sub=cast(str, sub), admin=admin, expires=believed)
