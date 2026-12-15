# SPDX-License-Identifier: MIT
"""A fake OAuth world for the tests of managed ``oauth`` connections
(docs/specs/managed-connectors-and-skills.md, MC-51 to MC-60): an authorization server at
``https://auth.example.test`` with dynamic client registration, PKCE, ``resource``,
``iss`` in its answers, refresh and revocation, and the protected MCP server it guards at
``https://mcp.example.test/mcp``, both served from one TLS listener on loopback; and an
HTTPS proxy (``CONNECT``) that takes each name on port 443 to that listener, so that the
code under test reaches them by name, as it would the real ones, with the test's CA in
``SSL_CERT_FILE``. Every token is synthetic (``test-secret-…``).

The fake records what it was asked, values included, so that a test can check what was
sent; it is the authorization server's own record, never ours.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import secrets
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from aiohttp import web

from .mcp import Tls, make_tls

AUTH_HOST = "auth.example.test"
SERVER_HOST = "mcp.example.test"
ISSUER = f"https://{AUTH_HOST}"
SERVER_URL = f"https://{SERVER_HOST}/mcp"
METADATA = f"https://{SERVER_HOST}/.well-known/oauth-protected-resource/mcp"


@dataclass
class Grant:
    client: str
    scopes: tuple[str, ...]
    resource: str | None
    revoked: bool = False


@dataclass
class FakeAuthority:
    """The fake authorization server and the MCP server it guards, with switches a test
    turns: ``methods`` its client authentications, ``iss`` whether it names itself in its
    answers, ``revocation`` whether it names a revocation endpoint, ``issuer`` the issuer its
    metadata names (another than its own for a mix-up), ``registration`` whether it registers
    clients, ``write_scope`` the scope ``write_note`` needs, ``refuse_code`` an error its
    token endpoint answers a code with, ``rotate_refresh`` whether a refresh issues a new
    refresh token in place of the old, ``refresh_error`` how its token endpoint answers a
    refresh (``transient``: 503, ``invalid_grant``: refused), and ``revoke_status`` how its
    revocation endpoint answers."""

    methods: tuple[str, ...] = ("none",)
    iss: bool = True
    revocation: bool = True
    issuer: str = ISSUER
    registration: bool = True
    write_scope: str = "notes:write"
    scopes: tuple[str, ...] = ("notes:read",)
    refuse_code: str | None = None
    rotate_refresh: bool = True
    refresh_error: str | None = None
    revoke_status: int = 200
    lifetime: int = 3600
    clients: dict[str, dict[str, Any]] = field(default_factory=dict[str, dict[str, Any]])
    codes: dict[str, dict[str, Any]] = field(default_factory=dict[str, dict[str, Any]])
    access: dict[str, Grant] = field(default_factory=dict[str, Grant])
    refresh: dict[str, Grant] = field(default_factory=dict[str, Grant])
    seen: list[tuple[str, str, dict[str, Any]]] = field(
        default_factory=list[tuple[str, str, dict[str, Any]]]
    )
    """Each request: its method, path and what it carried (form, JSON, query, headers)."""
    revoked: list[str] = field(default_factory=list[str])

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_post("/mcp", self.mcp)
        app.router.add_get("/.well-known/oauth-protected-resource/mcp", self.resource)
        app.router.add_get("/.well-known/oauth-authorization-server", self.metadata)
        app.router.add_post("/register", self.register)
        app.router.add_get("/authorize", self.authorize)
        app.router.add_post("/token", self.token)
        app.router.add_post("/revoke", self.revoke)
        return app

    def paths(self, path: str) -> list[dict[str, Any]]:
        return [seen for _, at, seen in self.seen if at == path]

    async def _seen(self, request: web.Request) -> dict[str, Any]:
        body = await request.text()
        kind = request.headers.get("Content-Type", "")
        carried: dict[str, Any] = {
            "headers": dict(request.headers),
            "query": {k: v[0] for k, v in parse_qs(request.query_string).items()},
        }
        if "json" in kind and body:
            carried["json"] = json.loads(body)
        elif body:
            carried["form"] = {k: v[0] for k, v in parse_qs(body, keep_blank_values=True).items()}
        self.seen.append((request.method, request.path, carried))
        return carried

    async def mcp(self, request: web.Request) -> web.Response:
        await self._seen(request)
        given = request.headers.get("Authorization", "")
        token = given.removeprefix("Bearer ") if given.startswith("Bearer ") else None
        grant = self.access.get(token) if token else None
        if grant is None or grant.revoked:
            said = f'Bearer resource_metadata="{METADATA}", scope="{" ".join(self.scopes)}"'
            if token:
                said = f'Bearer error="invalid_token", resource_metadata="{METADATA}"'
            return web.json_response(
                {"error": "unauthorized"}, status=401, headers={"WWW-Authenticate": said}
            )
        message = json.loads(await request.text())
        method, ident = message.get("method"), message.get("id")
        if method == "notifications/initialized":
            return web.Response(status=202)
        if method == "initialize":
            result: dict[str, Any] = {"protocolVersion": "2025-11-25", "capabilities": {}}
            return web.json_response(
                {"jsonrpc": "2.0", "id": ident, "result": result},
                headers={"Mcp-Session-Id": "session-1"},
            )
        if (
            method == "tools/call"
            and message["params"]["name"] == "write_note"
            and self.write_scope not in grant.scopes
        ):
            needed = " ".join((*grant.scopes, self.write_scope))
            return web.json_response(
                {"error": "insufficient_scope"},
                status=403,
                headers={
                    "WWW-Authenticate": f'Bearer error="insufficient_scope", scope="{needed}"'
                },
            )
        text = {"content": [{"type": "text", "text": "done"}]}
        return web.json_response({"jsonrpc": "2.0", "id": ident, "result": text})

    async def resource(self, request: web.Request) -> web.Response:
        await self._seen(request)
        return web.json_response(
            {
                "resource": SERVER_URL,
                "authorization_servers": [ISSUER],
                "scopes_supported": [*self.scopes, self.write_scope],
            }
        )

    async def metadata(self, request: web.Request) -> web.Response:
        await self._seen(request)
        found: dict[str, Any] = {
            "issuer": self.issuer,
            "authorization_endpoint": f"{ISSUER}/authorize",
            "token_endpoint": f"{ISSUER}/token",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": list(self.methods),
            "authorization_response_iss_parameter_supported": self.iss,
        }
        if self.registration:
            found["registration_endpoint"] = f"{ISSUER}/register"
        if self.revocation:
            found["revocation_endpoint"] = f"{ISSUER}/revoke"
        return web.json_response(found)

    async def register(self, request: web.Request) -> web.Response:
        asked = (await self._seen(request))["json"]
        method = asked.get("token_endpoint_auth_method", "client_secret_basic")
        if method not in self.methods:
            method = self.methods[0]
        client = "client-" + secrets.token_hex(4)
        made: dict[str, Any] = {
            "client_id": client,
            "redirect_uris": asked["redirect_uris"],
            "token_endpoint_auth_method": method,
            "registration_access_token": "test-secret-registration-" + secrets.token_hex(4),
        }
        if method != "none":
            made["client_secret"] = "test-secret-client-" + secrets.token_hex(8)
        self.clients[client] = {**made, "asked": asked}
        return web.json_response(made, status=201)

    async def authorize(self, request: web.Request) -> web.Response:
        """The admin's sign-in and consent, given at once: a code for the redirect URI."""
        query = (await self._seen(request))["query"]
        client = self.clients.get(query.get("client_id", ""))
        uri = query.get("redirect_uri")
        if client is None or uri not in client["redirect_uris"]:
            return web.json_response({"error": "invalid_request"}, status=400)
        if query.get("code_challenge_method") != "S256" or not query.get("code_challenge"):
            return web.json_response({"error": "invalid_request"}, status=400)
        code = "test-secret-code-" + secrets.token_hex(8)
        self.codes[code] = {
            "client": query["client_id"],
            "redirect_uri": uri,
            "challenge": query["code_challenge"],
            "resource": query.get("resource"),
            "scopes": tuple(query.get("scope", "").split()),
            "used": False,
        }
        answer = {"code": code, "state": query.get("state", "")}
        if self.iss:
            answer["iss"] = self.issuer
        return web.Response(status=302, headers={"Location": f"{uri}?{urlencode(answer)}"})

    def _client(self, request: web.Request, form: dict[str, str]) -> str | None:
        """The client the request authenticates as, by its registered method."""
        given = request.headers.get("Authorization", "")
        if given.startswith("Basic "):
            ident, _, secret = base64.b64decode(given[6:]).decode().partition(":")
        else:
            ident, secret = form.get("client_id", ""), form.get("client_secret", "")
        client = self.clients.get(ident)
        if client is None:
            return None
        method = client["token_endpoint_auth_method"]
        if method != "none" and secret != client.get("client_secret"):
            return None
        if method == "client_secret_basic" and not given.startswith("Basic "):
            return None
        return ident

    async def token(self, request: web.Request) -> web.Response:
        form = (await self._seen(request))["form"]
        client = self._client(request, form)
        if client is None:
            return web.json_response({"error": "invalid_client"}, status=401)
        if form.get("grant_type") == "refresh_token":
            if self.refresh_error == "transient":
                return web.json_response({"error": "temporarily_unavailable"}, status=503)
            given = form.get("refresh_token", "")
            grant = self.refresh.get(given)
            if (
                self.refresh_error == "invalid_grant"
                or grant is None
                or grant.revoked
                or grant.client != client
                or form.get("resource") not in (None, grant.resource)
            ):
                return web.json_response({"error": "invalid_grant"}, status=400)
            if not self.rotate_refresh:
                return self._issued(grant, keep=given)
            del self.refresh[given]
            return self._issued(grant)
        code = self.codes.get(form.get("code", ""))
        if self.refuse_code is not None:
            return web.json_response({"error": self.refuse_code}, status=400)
        if code is None or code["used"] or code["client"] != client:
            return web.json_response({"error": "invalid_grant"}, status=400)
        code["used"] = True
        verifier = form.get("code_verifier", "")
        made = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
        if made.decode() != code["challenge"] or form.get("redirect_uri") != code["redirect_uri"]:
            return web.json_response({"error": "invalid_grant"}, status=400)
        if form.get("resource") != code["resource"]:
            return web.json_response({"error": "invalid_target"}, status=400)
        return self._issued(Grant(client, code["scopes"], code["resource"]))

    def _issued(self, grant: Grant, keep: str | None = None) -> web.Response:
        """New tokens of ``grant``: a refresh token too, but when a refresh keeps ``keep``,
        which its answer then names none of (RFC 6749, 6)."""
        access = "test-secret-access-" + secrets.token_hex(8)
        self.access[access] = grant
        issued: dict[str, Any] = {
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": self.lifetime,
            "scope": " ".join(grant.scopes),
        }
        if keep is None:
            refresh = "test-secret-refresh-" + secrets.token_hex(8)
            self.refresh[refresh] = grant
            issued["refresh_token"] = refresh
        return web.json_response(issued)

    async def revoke(self, request: web.Request) -> web.Response:
        form = (await self._seen(request))["form"]
        if self._client(request, form) is None:
            return web.json_response({"error": "invalid_client"}, status=401)
        if self.revoke_status != 200:
            return web.json_response({"error": "unsupported_token_type"}, status=self.revoke_status)
        token = form.get("token", "")
        for kept in (self.access, self.refresh):
            if token in kept:
                kept[token].revoked = True
        self.revoked.append(token)
        return web.Response(status=200)


@dataclass
class World:
    """The fake's listener, the proxy that takes its names to it, and the files a process
    under test needs to trust it (``SSL_CERT_FILE``) and reach it (``HTTPS_PROXY``)."""

    authority: FakeAuthority
    tls: Tls
    ca: Path
    port: int
    proxy: int
    reached: list[str]
    """Each ``host:port`` the proxy was asked for, allowed or not."""

    @property
    def env(self) -> dict[str, str]:
        proxy = f"http://127.0.0.1:{self.proxy}"
        return {"HTTPS_PROXY": proxy, "https_proxy": proxy, "SSL_CERT_FILE": str(self.ca)}

    async def sign_in(self, url: str) -> dict[str, str]:
        """The admin's browser at the authorization URL, consent given: the redirect's
        parameters (``code``, ``state``, ``iss``)."""
        parts = urlsplit(url)
        assert parts.hostname == AUTH_HOST, url  # noqa: S101 - a test's own check
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", self.port, ssl=self.tls.client, server_hostname=AUTH_HOST
        )
        target = parts.path + ("?" + parts.query if parts.query else "")
        writer.write(
            f"GET {target} HTTP/1.1\r\nHost: {AUTH_HOST}\r\nConnection: close\r\n\r\n".encode()
        )
        await writer.drain()
        answer = (await reader.read()).decode()
        writer.close()
        location = next(
            line.split(":", 1)[1].strip()
            for line in answer.split("\r\n")
            if line.lower().startswith("location:")
        )
        return {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}


@contextlib.asynccontextmanager
async def world(directory: Path, authority: FakeAuthority | None = None) -> AsyncGenerator[World]:
    """The fake OAuth world, served until the block ends."""
    found = authority or FakeAuthority()
    directory.mkdir(parents=True, exist_ok=True)
    tls = make_tls(directory, (AUTH_HOST, SERVER_HOST))
    runner = web.AppRunner(found.app(), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=tls.server)
    await site.start()
    port = runner.addresses[0][1]
    reached: list[str] = []
    routes = {AUTH_HOST: port, SERVER_HOST: port}

    async def tunnel(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
            method, target, _ = head.split("\r\n", 1)[0].split(" ", 2)
            host, _, port_text = target.rpartition(":")
            reached.append(target)
            if method != "CONNECT" or port_text != "443" or host not in routes:
                writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                await writer.drain()
                return
            upstream_reader, upstream_writer = await asyncio.open_connection(
                "127.0.0.1", routes[host]
            )
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()

            async def pipe(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
                with contextlib.suppress(ConnectionError, OSError):
                    while data := await source.read(65536):
                        sink.write(data)
                        await sink.drain()
                with contextlib.suppress(ConnectionError, OSError, RuntimeError):
                    sink.close()

            await asyncio.gather(pipe(reader, upstream_writer), pipe(upstream_reader, writer))
        except (ConnectionError, OSError, ValueError, asyncio.IncompleteReadError):
            pass
        finally:
            with contextlib.suppress(ConnectionError, OSError, RuntimeError):
                writer.close()

    proxy = await asyncio.start_server(tunnel, "127.0.0.1", 0)
    proxy_port = proxy.sockets[0].getsockname()[1]
    try:
        yield World(found, tls, directory / "ca.pem", port, proxy_port, reached)
    finally:
        proxy.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proxy.wait_closed(), 5)
        await runner.cleanup()
