# SPDX-License-Identifier: MIT
"""Login through Authentik's forward auth (D104): only a token the provider's key signed,
for the configured issuer, audience and user group, opens a session; the plain headers
never do, and the login link keeps working as the operator's own login."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, make_mocked_request
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from jwt.algorithms import ECAlgorithm

from sandbox_science.contracts.permission_requests import AnsweredBy
from sandbox_science.orchestrator.documents import USER, Author
from sandbox_science.workspace import forward_auth
from sandbox_science.workspace.app import (
    MAX_SESSIONS,
    SESSION_COOKIE,
    SESSION_IDLE,
    SESSION_LIFETIME,
    SESSIONS,
    Sessions,
)
from sandbox_science.workspace.forward_auth import (
    ForwardAuthSettings,
    KeySet,
    SharedSecret,
    TokenRefusedError,
    parse_keys,
)
from sandbox_science.workspace.identity import (
    IDENTITY,
    OPERATOR,
    Identity,
    answered_by,
    author,
    operator,
)

from .authentik_support import (
    ADMINS,
    AUDIENCE,
    ISSUER,
    JWKS_URL,
    SECRET,
    USERS,
    Authentik,
    as_user,
    secret_file,
)
from .route_support import TOKEN, log_in, origin, workspace

ClientFactory = Callable[..., Awaitable[TestClient[Any, Any]]]
PROJECTS = "/api/v0/projects"


@pytest.fixture
def authentik() -> Authentik:
    return Authentik()


async def forwarded(
    aiohttp_client: ClientFactory,
    state_dir: Path,
    static_dir: Path,
    authentik: Authentik,
    admin_group: str | None = None,
) -> TestClient[Any, Any]:
    return await workspace(
        aiohttp_client,
        state_dir,
        static_dir,
        login=False,
        forward_auth=authentik.verifier(admin_group),
    )


def cookie(client: TestClient[Any, Any]) -> str:
    return f"{SESSION_COOKIE}-{client.port}"


async def me(client: TestClient[Any, Any], headers: dict[str, str] | None = None) -> Any:
    response = await client.get("/api/v0/me", headers=headers or {})
    assert response.status == 200, await response.text()
    assert response.headers["Cache-Control"] == "no-store"
    return await response.json()


@pytest.mark.asyncio
async def test_a_valid_token_opens_a_session_named_by_its_user(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, authentik: Authentik
) -> None:
    client = await forwarded(aiohttp_client, state_dir, static_dir, authentik)
    token = authentik.token("alice")
    response = await client.get(PROJECTS, headers=as_user(token))
    assert response.status == 200, await response.text()
    session = response.cookies[cookie(client)]
    assert session["httponly"] is True
    assert session["samesite"] == "Strict"
    assert session["path"] == "/"
    assert token not in session.value
    # Without an admin group every admitted user is an admin, as every login was.
    assert await me(client, as_user(token)) == {
        "user": "alice",
        "login": "forward",
        "admin": True,
        "admin_group": None,
    }
    # The session stands for that token: the same token opens no other.
    again = await client.get(PROJECTS, headers=as_user(token))
    assert again.status == 200
    assert cookie(client) not in again.cookies
    # Without the token, the cookie alone is the session (a port-forward, say).
    assert (await client.get(PROJECTS)).status == 200
    assert authentik.fetches == 1


@pytest.mark.asyncio
async def test_the_admin_group_decides_admin(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, authentik: Authentik
) -> None:
    client = await forwarded(aiohttp_client, state_dir, static_dir, authentik, ADMINS)
    member = await me(client, as_user(authentik.token("bob")))
    assert (member["user"], member["admin"], member["admin_group"]) == ("bob", False, ADMINS)
    admin = await me(client, as_user(authentik.token("carol", (USERS, ADMINS))))
    assert (admin["user"], admin["admin"]) == ("carol", True)


@pytest.mark.asyncio
async def test_another_token_replaces_the_session(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, authentik: Authentik
) -> None:
    client = await forwarded(aiohttp_client, state_dir, static_dir, authentik, ADMINS)
    first = await client.get(PROJECTS, headers=as_user(authentik.token("bob")))
    old = first.cookies[cookie(client)].value
    # Another login in the same browser: the session is the new token's, not bob's.
    carol = authentik.token("carol", (USERS, ADMINS))
    assert (await me(client, as_user(carol)))["user"] == "carol"
    assert (await client.get(PROJECTS, cookies={cookie(client): old})).status == 401
    # A new token that is refused ends the session it would have replaced.
    refused = await client.get(PROJECTS, headers=as_user(authentik.token("dave", ())))
    assert refused.status == 401
    assert (await client.get(PROJECTS)).status == 401


@pytest.mark.asyncio
async def test_a_session_lasts_exactly_as_long_as_its_token_is_believed(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, authentik: Authentik
) -> None:
    """A token past ``exp`` but within the leeway is still believed; its session lasts as
    long, so requests then reuse it rather than open one each (the 64-session cap)."""
    exp = int(time.time()) - 5
    claimed = await authentik.verifier().verify(authentik.token(exp=exp))
    assert claimed.expires == exp + forward_auth.LEEWAY_SECONDS
    client = await forwarded(aiohttp_client, state_dir, static_dir, authentik)
    token = authentik.token(exp=exp)
    first = await client.get(PROJECTS, headers=as_user(token))
    assert first.status == 200
    assert cookie(client) in first.cookies
    for _ in range(3):
        again = await client.get(PROJECTS, headers=as_user(token))
        assert again.status == 200
        assert cookie(client) not in again.cookies
    # Past the leeway, the session has ended with the token.
    sessions = Sessions(TOKEN, clock=lambda: now[0])
    now = [1000.0]
    opened = sessions.open(Identity("alice", "forward", True, expires=1030.0, token=b"t"))
    now[0] = 1029.9
    assert sessions.valid(opened)
    now[0] = 1030.0
    assert not sessions.valid(opened)


def test_a_forward_session_ends_at_the_earliest_of_its_three_limits() -> None:
    """The token's expiry, the idle limit and the lifetime: whichever comes first."""
    now = [0.0]
    sessions = Sessions(TOKEN, clock=lambda: now[0])

    def alice(expires: float) -> str:
        return sessions.open(Identity("alice", "forward", True, expires=expires, token=b"t"))

    soon = alice(SESSION_IDLE / 2)  # the token expires first
    idle = alice(2 * SESSION_LIFETIME)  # no request: the idle limit
    busy = alice(2 * SESSION_LIFETIME)  # a request each hour: the lifetime
    while now[0] < SESSION_LIFETIME - 3600:
        now[0] += 3600
        assert sessions.valid(busy)
    assert [sessions.valid(soon), sessions.valid(idle)] == [False, False]
    now[0] = SESSION_LIFETIME
    assert not sessions.valid(busy)


@pytest.mark.asyncio
async def test_after_an_idle_timeout_a_believed_token_opens_a_new_session(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, authentik: Authentik
) -> None:
    """A timed-out session is answered as no session: behind Authentik, the outpost's
    token, while it is believed, opens a new one."""
    client = await forwarded(aiohttp_client, state_dir, static_dir, authentik)
    app = client.app
    assert app is not None
    shift = [0.0]
    app[SESSIONS]._clock = lambda: time.time() + shift[0]  # the sessions' clock, for the test
    token = authentik.token(exp=int(time.time()) + 3 * SESSION_IDLE)
    first = await client.get(PROJECTS, headers=as_user(token))
    assert first.status == 200
    opened = first.cookies[cookie(client)].value
    shift[0] = SESSION_IDLE + 1
    again = await client.get(PROJECTS, headers=as_user(token))
    assert again.status == 200
    assert again.cookies[cookie(client)].value not in ("", opened)
    # Without the token, the timed-out session is simply gone.
    shift[0] = 2 * SESSION_IDLE + 2
    assert (await client.get(PROJECTS)).status == 401


def test_an_authentik_user_is_never_recorded_as_the_operator() -> None:
    """D104: a record's author for an Authentik user is ``authentik:<name>``, whatever the
    name; only the login link's session is ``USER``."""
    request = make_mocked_request("GET", "/api/v0/me")
    request[IDENTITY] = Identity("user", "forward", True, sub="sub-user")
    assert author(request) == Author(kind="user", user="authentik:user")
    assert author(request) != USER
    assert operator(request) == "authentik:user"
    # An answer to a permission request names the user with the token's ``sub``.
    assert answered_by(request) == AnsweredBy(user="authentik:user", sub="sub-user")
    request = make_mocked_request("GET", "/api/v0/me")
    request[IDENTITY] = OPERATOR
    assert author(request) == USER
    assert operator(request) == "user"
    assert answered_by(request) == AnsweredBy(user="user", sub=None)


@pytest.mark.asyncio
async def test_a_session_carries_its_tokens_sub(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, authentik: Authentik
) -> None:
    client = await forwarded(aiohttp_client, state_dir, static_dir, authentik)
    seen: list[Identity] = []
    sessions = client.app[SESSIONS]
    opened = sessions.open

    def keep(identity: Identity) -> str:
        seen.append(identity)
        return opened(identity)

    sessions.open = keep  # type: ignore[method-assign]
    response = await client.get(PROJECTS, headers=as_user(authentik.token("alice")))
    assert response.status == 200, await response.text()
    assert [(found.user, found.sub) for found in seen] == [("alice", "sub-alice")]


def _other_rsa() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.mark.parametrize(
    ("make", "reason"),
    [
        (lambda a: a.token(key=_other_rsa()), "signature"),
        (lambda a: a.token(iss="https://auth.example.org/application/o/other/"), "issuer"),
        (lambda a: a.token(aud="another-client"), "audience"),
        (lambda a: a.token(exp=int(time.time()) - 120), "expired"),
        (lambda a: a.token(groups=("someone-else",)), "not in the group"),
        (lambda a: a.token(groups=()), "not in the group"),
        (lambda a: a.token(kid="rotated-away"), "signing key is not one"),
        (lambda a: a.token(kid=None), "names no signing key"),
        (
            lambda a: a.token(key="test-secret-client-secret-0123456789abcdef", algorithm="HS256"),
            "configured RS256",
        ),
        (lambda a: "unsigned", "configured RS256"),
        (lambda a: a.token(preferred_username=""), "username"),
        (lambda a: a.token(preferred_username="eve\nadmin"), "username"),
        # Short enough for Authentik, too long in UTF-8 for its author in the records.
        (lambda a: a.token(preferred_username="é" * 60), "username"),
        # A separator the records do not take in a name (review of M6).
        (lambda a: a.token(preferred_username="eve\u00a0admin"), "no-break space"),
        (lambda a: a.token(preferred_username="eve\u2028admin"), "no-break space"),
        (lambda a: a.token(sub=""), "subject (sub)"),
        (lambda a: a.token(sub="sub-eve\x00"), "subject (sub)"),
        (lambda a: a.token(sub="s" * (forward_auth.MAX_SUB + 1)), "subject (sub)"),
        (lambda a: a.token(groups="atlas-users"), "groups"),
        (lambda a: "not.a.jwt", "not a JWT"),
        (lambda a: "x" * (forward_auth.MAX_TOKEN + 1), "too long"),
    ],
    ids=[
        "bad-signature",
        "wrong-issuer",
        "wrong-audience",
        "expired",
        "missing-group",
        "no-groups",
        "unknown-kid",
        "no-kid",
        "hs256",
        "alg-none",
        "empty-user",
        "control-char-user",
        "long-user",
        "nbsp-user",
        "line-separator-user",
        "empty-sub",
        "control-char-sub",
        "long-sub",
        "groups-not-a-list",
        "garbage",
        "huge",
    ],
)
@pytest.mark.asyncio
async def test_a_token_that_is_not_believed_opens_nothing(
    aiohttp_client: ClientFactory,
    state_dir: Path,
    static_dir: Path,
    authentik: Authentik,
    make: Callable[[Authentik], str],
    reason: str,
) -> None:
    client = await forwarded(aiohttp_client, state_dir, static_dir, authentik)
    token = make(authentik)
    token = _none_token() if token == "unsigned" else token
    response = await client.get(PROJECTS, headers=as_user(token))
    assert response.status == 401
    assert not response.cookies
    body = await response.json()
    assert body["error"]["kind"] == "policy_denied"
    assert reason in body["error"]["message"]
    assert token not in body["error"]["message"]


def _none_token() -> str:
    """An unsigned token (``alg: none``), which PyJWT will not make."""

    def part(value: object) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    claims = {"iss": ISSUER, "aud": AUDIENCE, "preferred_username": "mallory", "groups": [USERS]}
    return f"{part({'alg': 'none', 'kid': 'test-kid-provider'})}.{part(claims)}."


@pytest.mark.asyncio
async def test_unreachable_keys_refuse(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, authentik: Authentik
) -> None:
    authentik.down = True
    client = await forwarded(aiohttp_client, state_dir, static_dir, authentik)
    response = await client.get(PROJECTS, headers=as_user(authentik.token()))
    assert response.status == 401
    assert "could not be fetched" in (await response.json())["error"]["message"]
    assert not response.cookies


@pytest.mark.asyncio
async def test_the_plain_authentik_headers_open_nothing(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, authentik: Authentik
) -> None:
    client = await forwarded(aiohttp_client, state_dir, static_dir, authentik)
    forged = {
        "X-authentik-username": "alice",
        "X-authentik-groups": f"{USERS}|{ADMINS}",
        "X-authentik-uid": "sub-alice",
        "X-authentik-meta-jwks": "https://attacker.invalid/jwks/",
    }
    response = await client.get(PROJECTS, headers=forged)
    assert response.status == 401
    assert not response.cookies
    assert authentik.fetches == 0


@pytest.mark.asyncio
async def test_two_tokens_in_one_request_open_nothing(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, authentik: Authentik
) -> None:
    client = await forwarded(aiohttp_client, state_dir, static_dir, authentik)
    token = authentik.token()
    response = await client.get(
        PROJECTS, headers=[("X-authentik-jwt", token), ("X-authentik-jwt", token)]
    )
    assert response.status == 401


@pytest.mark.asyncio
async def test_the_login_link_still_works_and_is_the_operators(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, authentik: Authentik
) -> None:
    client = await forwarded(aiohttp_client, state_dir, static_dir, authentik, ADMINS)
    assert (await client.get(PROJECTS)).status == 401
    await log_in(client)
    assert await me(client) == {
        "user": "user",
        "login": "token",
        "admin": True,
        "admin_group": ADMINS,
    }
    # An Authentik token in the same browser leaves the operator's session as it is.
    response = await client.get("/api/v0/me", headers=as_user(authentik.token("bob")))
    assert (await response.json())["login"] == "token"
    assert cookie(client) not in response.cookies


@pytest.mark.asyncio
async def test_logging_out_ends_an_authentik_session(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, authentik: Authentik
) -> None:
    client = await forwarded(aiohttp_client, state_dir, static_dir, authentik)
    token = authentik.token()
    assert (await client.get(PROJECTS, headers=as_user(token))).status == 200
    response = await client.post("/api/v0/logout", headers=origin(client))
    # The answer names Authentik's own sign-out, on the issuer's host.
    assert response.status == 200
    sign_out = "https://auth.example.org/outpost.goauthentik.io/sign_out"
    assert await response.json() == {"sign_out": sign_out}
    assert response.headers["Cache-Control"] == "no-store"
    assert (await client.get(PROJECTS)).status == 401
    # The outpost sends the same token with the next request: it opens no session again,
    # and the refusal says how to log in again.
    again = await client.get(PROJECTS, headers=as_user(token))
    assert again.status == 401
    assert f"sign out of Authentik ({sign_out})" in (await again.json())["error"]["message"]
    assert cookie(client) not in again.cookies
    # An unrelated token, such as the one Authentik signs after a new login, does.
    other = authentik.token("bob")
    assert (await client.get(PROJECTS, headers=as_user(other))).status == 200
    # Logging out with the token on the request opens nothing that outlives the answer,
    # and that token is refused after it too.
    response = await client.post("/api/v0/logout", headers={**origin(client), **as_user(other)})
    assert response.status == 200
    assert cookie(client) not in response.cookies or not response.cookies[cookie(client)].value
    assert (await client.get(PROJECTS, headers=as_user(other))).status == 401
    # Changes still need the workspace's own Origin, whatever the token.
    refused = await client.post("/api/v0/logout", headers=as_user(authentik.token("carol")))
    assert refused.status == 403


def test_a_logged_out_token_is_refused_until_it_expires() -> None:
    now = [1000.0]
    sessions = Sessions(TOKEN, clock=lambda: now[0])
    alice = Identity("alice", "forward", True, expires=1600.0, token=b"a" * 32, sub="s-a")
    first, second = sessions.open(alice), sessions.open(alice)
    # Alice's other token, under the name she changed to: hers by its ``sub``.
    renamed = Identity("alicia", "forward", True, expires=1600.0, token=b"c" * 32, sub="s-a")
    third = sessions.open(renamed)
    bob = sessions.open(
        Identity("bob", "forward", True, expires=1600.0, token=b"b" * 32, sub="s-b")
    )
    # Bob's token claims Alice's old name: the name is not who he is.
    impostor = sessions.open(
        Identity("alice", "forward", True, expires=1600.0, token=b"d" * 32, sub="s-d")
    )
    operator_session = sessions.open(OPERATOR)
    sessions.log_out(alice)
    # Every session of that user ends; another user's, and the operator's, stay.
    assert [sessions.valid(first), sessions.valid(second), sessions.valid(third)] == [
        False, False, False,
    ]  # fmt: skip
    assert [sessions.valid(bob), sessions.valid(impostor)] == [True, True]
    assert sessions.valid(operator_session)
    assert sessions.logged_out(b"a" * 32)
    assert not sessions.logged_out(b"b" * 32)
    now[0] = 1600.0  # past its expiry nothing believes the token: it need not be kept
    assert not sessions.logged_out(b"a" * 32)
    sessions.log_out(OPERATOR)  # the login link's session names no token to refuse
    assert sessions.valid(operator_session)


def test_past_the_limit_a_user_ends_their_own_oldest_session_first() -> None:
    sessions = Sessions(TOKEN, clock=lambda: 1000.0)

    def user(name: str, sub: str, token: bytes) -> Identity:
        return Identity(name, "forward", True, expires=1600.0, token=token, sub=sub)

    bob = sessions.open(user("bob", "s-b", b"b" * 32))
    first = sessions.open(user("mallory", "s-m", b"m" * 32))
    others = [sessions.open(OPERATOR) for _ in range(MAX_SESSIONS - 2)]
    # Mallory's new session, under another name: her own oldest ends, not Bob's.
    newest = sessions.open(user("bob", "s-m", b"n" * 32))
    assert [sessions.valid(bob), sessions.valid(first), sessions.valid(newest)] == [
        True, False, True,
    ]  # fmt: skip
    assert all(sessions.valid(kept) for kept in others)
    # A user with no other session ends the oldest Authentik session, as before.
    sessions.open(user("carol", "s-c", b"c" * 32))
    assert not sessions.valid(bob)
    assert sessions.valid(newest)


@pytest.mark.asyncio
async def test_keys_refresh_within_bounds() -> None:
    authentik = Authentik()
    now = [1000.0]
    keys = KeySet(JWKS_URL, fetch=authentik.fetch, clock=lambda: now[0])
    assert (await keys.key(authentik.kid)).algorithm == "RS256"
    assert authentik.fetches == 1
    # An unknown kid asks for the keys again, at most once per retry interval.
    for _ in range(5):
        with pytest.raises(TokenRefusedError, match="not one of the provider's"):
            await keys.key("unknown")
    assert authentik.fetches == 1
    now[0] += forward_auth.RETRY_SECONDS
    for _ in range(5):
        with pytest.raises(TokenRefusedError):
            await keys.key("unknown")
    assert authentik.fetches == 2
    # Fresh keys outlive a failed fetch; stale ones do not.
    authentik.down = True
    now[0] += forward_auth.RETRY_SECONDS
    with pytest.raises(TokenRefusedError, match="not one of the provider's"):
        await keys.key("unknown")
    await keys.key(authentik.kid)
    now[0] += forward_auth.REFRESH_SECONDS
    with pytest.raises(TokenRefusedError, match="could not be fetched"):
        await keys.key(authentik.kid)
    # Back up: the next fetch, after the retry interval, brings them back.
    authentik.down = False
    with pytest.raises(TokenRefusedError, match="could not be fetched"):
        await keys.key(authentik.kid)  # within the retry interval of the failed fetch
    now[0] += forward_auth.RETRY_SECONDS
    await keys.key(authentik.kid)


def test_the_jwks_keeps_only_signing_keys() -> None:
    authentik = Authentik()
    rsa_key = authentik.jwks()["keys"][0]
    ec_key = ECAlgorithm.to_jwk(ec.generate_private_key(ec.SECP256R1()).public_key(), as_dict=True)
    body = {
        "keys": [
            rsa_key,
            {**ec_key, "kid": "ec", "alg": "ES256"},
            {**rsa_key, "kid": "enc", "use": "enc"},
            {**rsa_key, "kid": "hmac", "alg": "HS256"},
            {"kty": "oct", "kid": "secret", "k": "c2VjcmV0"},
            {**rsa_key, "kid": ""},
            "not a key",
        ]
    }
    assert sorted(parse_keys(json.dumps(body).encode())) == ["ec", authentik.kid]
    for bad in (b"[]", b"{}", b"not json", b'{"keys": {}}'):
        with pytest.raises(ValueError, match="JWKS"):
            parse_keys(bad)


def test_settings_are_checked() -> None:
    good: dict[str, Any] = {
        "algorithm": "RS256",
        "jwks_url": JWKS_URL,
        "issuer": ISSUER,
        "audience": AUDIENCE,
        "user_group": USERS,
    }
    ForwardAuthSettings(**good)
    ForwardAuthSettings(
        **{**good, "algorithm": "HS256", "jwks_url": None, "secret_file": Path("s")}
    )
    for bad, reason in (
        ({"algorithm": "HS256"}, "HS256 takes the secret file"),
        ({"algorithm": "HS256", "jwks_url": None}, "HS256 takes the secret file"),
        ({"secret_file": Path("s")}, "RS256 takes the JWKS URL"),
        ({"jwks_url": None}, "RS256 takes the JWKS URL"),
        ({"algorithm": "none"}, "HS256 or RS256"),
        ({"jwks_url": "file:///etc/keys"}, "http or https"),
        ({"jwks_url": "https://user:pass@auth.example.org/jwks/"}, "credentials"),
        ({"issuer": ""}, "issuer"),
        ({"audience": ""}, "audience"),
        ({"user_group": ""}, "group"),
        ({"admin_group": " padded "}, "group"),
        ({"header": "X-Bad Header"}, "header"),
    ):
        with pytest.raises(ValueError, match=reason):
            ForwardAuthSettings(**{**good, **bad})


# HS256: the provider's client secret (Authentik 2026.8's proxy providers, D104).


@pytest.mark.asyncio
async def test_an_hs256_token_under_the_secret_opens_a_session(
    aiohttp_client: ClientFactory,
    state_dir: Path,
    static_dir: Path,
    authentik: Authentik,
    tmp_path: Path,
) -> None:
    client = await workspace(
        aiohttp_client,
        state_dir,
        static_dir,
        login=False,
        forward_auth=authentik.verifier(ADMINS, secret_file=secret_file(tmp_path)),
    )
    token = authentik.token("carol", (USERS, ADMINS), algorithm="HS256", kid=None)
    response = await client.get(PROJECTS, headers=as_user(token))
    assert response.status == 200, await response.text()
    assert cookie(client) in response.cookies
    viewer = await me(client, as_user(token))
    assert (viewer["user"], viewer["login"], viewer["admin"]) == ("carol", "forward", True)
    assert authentik.fetches == 0  # no JWKS: nothing is fetched


def _rsa_public_pem(authentik: Authentik) -> bytes:
    return authentik.key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )


@pytest.mark.parametrize(
    ("make", "reason"),
    [
        (lambda a: a.token(key="test-secret-another-client-secret-0123456789abcdef",
                           algorithm="HS256"), "signature"),
        (lambda a: a.token(), "configured HS256"),  # RS256, by the provider's key
        (lambda a: _hmac_by_public_key(a), "signature"),  # the classic alg swap
        (lambda a: _none_token(), "configured HS256"),
        (lambda a: a.token(algorithm="HS384", key=SECRET), "configured HS256"),
        (lambda a: a.token(algorithm="HS256", groups=("someone-else",)), "not in the group"),
        (lambda a: a.token(algorithm="HS256", iss="https://other.example/"), "issuer"),
        (lambda a: a.token(algorithm="HS256", aud="another-client"), "audience"),
        (lambda a: a.token(algorithm="HS256", exp=int(time.time()) - 120), "expired"),
        (lambda a: a.token(algorithm="HS256", preferred_username=""), "username"),
    ],
    ids=[
        "wrong-secret", "rs256-header", "hmac-by-public-key", "alg-none", "hs384",
        "missing-group", "wrong-issuer", "wrong-audience", "expired", "no-username",
    ],
)  # fmt: skip
@pytest.mark.asyncio
async def test_with_hs256_any_other_token_opens_nothing(
    aiohttp_client: ClientFactory,
    state_dir: Path,
    static_dir: Path,
    authentik: Authentik,
    tmp_path: Path,
    make: Callable[[Authentik], str],
    reason: str,
) -> None:
    client = await workspace(
        aiohttp_client,
        state_dir,
        static_dir,
        login=False,
        forward_auth=authentik.verifier(secret_file=secret_file(tmp_path)),
    )
    response = await client.get(PROJECTS, headers=as_user(make(authentik)))
    assert response.status == 401
    assert not response.cookies
    message = (await response.json())["error"]["message"]
    assert reason in message
    assert SECRET not in message


def _hmac_by_public_key(authentik: Authentik) -> str:
    """An HS256 token whose MAC key is the provider's public key, which anyone has."""
    now = int(time.time())
    claims = {
        "iss": ISSUER, "aud": AUDIENCE, "sub": "s", "iat": now, "exp": now + 600,
        "preferred_username": "mallory", "groups": [USERS],
    }  # fmt: skip

    def part(value: object) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    signed = f"{part({'alg': 'HS256', 'typ': 'JWT'})}.{part(claims)}"
    mac = hmac.new(_rsa_public_pem(authentik), signed.encode(), hashlib.sha256).digest()
    return f"{signed}.{base64.urlsafe_b64encode(mac).rstrip(b'=').decode()}"


@pytest.mark.parametrize(
    ("write", "reason"),
    [
        (None, "cannot read"),
        ("", "empty"),
        ("\n", "empty"),
        ("short-secret", "shorter than 32"),
        (SECRET, "open to others"),
    ],
    ids=["missing", "empty", "newline", "short", "world-readable"],
)
def test_an_unusable_secret_file_stops_the_verifier(
    tmp_path: Path, write: str | None, reason: str
) -> None:
    path = tmp_path / "authentik-client-secret"
    if write is not None:
        secret_file(tmp_path, write, 0o644 if reason == "open to others" else 0o600)
    with pytest.raises(ValueError, match=reason) as refused:
        Authentik().verifier(secret_file=path)
    assert SECRET not in str(refused.value)


def test_a_group_readable_secret_file_is_accepted(tmp_path: Path) -> None:
    Authentik().verifier(secret_file=secret_file(tmp_path, mode=0o640))
    with pytest.raises(ValueError, match="open to others"):
        Authentik().verifier(secret_file=secret_file(tmp_path, mode=0o660))


@pytest.mark.asyncio
async def test_a_changed_secret_file_is_read_again(tmp_path: Path) -> None:
    now = [0.0]
    path = secret_file(tmp_path)
    secret = SharedSecret(path, clock=lambda: now[0])
    assert secret.value() == SECRET.encode()
    replacement = "test-secret-rotated-client-secret-0123456789abcdefghij"
    secret_file(tmp_path, replacement)
    assert secret.value() == SECRET.encode()  # looked at no more than every few seconds
    now[0] += forward_auth.SECRET_CHECK_SECONDS
    assert secret.value() == replacement.encode()
    path.chmod(0o644)  # now open to others: no secret, every token refused
    os.utime(path, ns=(1, 1))
    now[0] += forward_auth.SECRET_CHECK_SECONDS
    with pytest.raises(TokenRefusedError, match="not usable"):
        secret.value()
