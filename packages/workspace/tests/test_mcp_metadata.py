# SPDX-License-Identifier: MIT
"""The user's availability check asks the control service, with the workspace's token, for
one listing by the project's own client, in the project's name (D98, CS-20), and keeps
nothing but the status; control's status of each project's connector is read with the
same token, shared within its interval, and says why when it cannot be read."""

from __future__ import annotations

import asyncio
import datetime
import ssl
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from sandbox_science.workspace.mcp_metadata import (
    CHECK_INTERVAL,
    CHECK_SECONDS,
    MAX_DRAINING,
    MAX_STATUS_BYTES,
    STATUS_INTERVAL,
    AvailabilityClient,
)

ClientFactory = Callable[..., Awaitable[TestClient[Any, Any]]]
TOKEN = "test-secret-workspace-check-0123456789abcdef"


async def test_a_check_asks_the_control_service_and_keeps_the_status(
    aiohttp_client: ClientFactory,
) -> None:
    asked: list[dict[str, Any]] = []
    answer: dict[str, Any] = {
        "status": "listed",
        "tool_count": 12,
        "digest": "d" * 64,
        "error_kind": None,
    }

    async def check(request: web.Request) -> web.Response:
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        asked.append(await request.json())
        return web.json_response(answer)

    app = web.Application()
    app.router.add_post("/mcp-check", check)
    control = await aiohttp_client(app)
    client = AvailabilityClient(str(control.make_url("")), TOKEN)
    found = await client.check("p1", "papers")
    assert (found.status, found.tool_count) == ("listed", 12)
    assert asked == [{"server": "papers", "project": "p1"}]  # the check names its project
    assert client.checks == {("p1", "papers"): found}
    assert "digest" not in found.model_dump()  # only the status and the count are kept
    answer = {"status": "timeout", "tool_count": None, "digest": None, "error_kind": "timeout"}
    assert (await client.check("p1", "papers")).status == "listed"  # within 30 s: the kept one
    assert len(asked) == 1


async def test_a_server_is_checked_at_most_once_in_the_interval(
    aiohttp_client: ClientFactory,
) -> None:
    asked: list[str] = []

    async def check(request: web.Request) -> web.Response:
        body = await request.json()
        asked.append(f"{body['project']}/{body['server']}")
        return web.json_response({"status": "listed", "tool_count": len(asked)})

    app = web.Application()
    app.router.add_post("/mcp-check", check)
    control = await aiohttp_client(app)
    now = [1000.0]
    client = AvailabilityClient(str(control.make_url("")), TOKEN, clock=lambda: now[0])
    first = await client.check("p1", "papers")
    now[0] += CHECK_INTERVAL - 1
    assert await client.check("p1", "papers") == first  # too soon: nothing is asked
    assert (await client.check("p1", "notes")).tool_count == 2  # another server is its own
    # Another project's check of the same server is its own, and never answers p1's.
    assert (await client.check("p2", "papers")).tool_count == 3
    now[0] += 1
    assert (await client.check("p1", "papers")).tool_count == 4
    assert asked == ["p1/papers", "p1/notes", "p2/papers", "p1/papers"]
    assert client.checks[("p2", "papers")].tool_count == 3


@pytest.mark.parametrize(
    "reply",
    [
        web.Response(status=404),
        web.Response(status=500),
        web.Response(body=b"not json"),
        web.json_response({"status": "everything is fine"}),
        web.Response(body=b"{" + b" " * (64 * 1024 + 1) + b"}", content_type="application/json"),
    ],
)
async def test_anything_but_a_listing_outcome_is_unavailable(
    aiohttp_client: ClientFactory, reply: web.Response
) -> None:
    async def check(request: web.Request) -> web.Response:
        return reply

    app = web.Application()
    app.router.add_post("/mcp-check", check)
    control = await aiohttp_client(app)
    found = await AvailabilityClient(str(control.make_url("")), TOKEN).check("p1", "papers")
    assert found.status == "unavailable"


async def test_an_absent_control_service_is_unavailable() -> None:
    found = await AvailabilityClient("http://127.0.0.1:9", TOKEN).check("p1", "papers")
    assert found.status == "unavailable"


async def test_one_check_at_a_time_for_each_project(aiohttp_client: ClientFactory) -> None:
    """As control runs them: a project's checks one after another, while another project's
    slow connector holds up none of its."""
    running: dict[str, int] = {}
    most: dict[str, int] = {}
    both = asyncio.Event()

    async def check(request: web.Request) -> web.Response:
        project = (await request.json())["project"]
        running[project] = running.get(project, 0) + 1
        most[project] = max(most.get(project, 0), running[project])
        if set(running) == {"p1", "p2"}:
            both.set()
        await asyncio.wait_for(both.wait(), 5)  # each project's first waits for the other's
        running[project] -= 1
        return web.json_response({"status": "listed", "tool_count": 1})

    app = web.Application()
    app.router.add_post("/mcp-check", check)
    control = await aiohttp_client(app)
    client = AvailabilityClient(str(control.make_url("")), TOKEN)
    found = await asyncio.gather(
        client.check("p1", "a"), client.check("p1", "b"), client.check("p2", "a")
    )
    # One lock for every project would leave p1's first waiting for p2's, which it holds up.
    assert [item.status for item in found] == ["listed"] * 3
    assert most == {"p1": 1, "p2": 1}


@pytest.mark.parametrize(
    ("url", "token"),
    [
        ("http://control.example.org:8202", TOKEN),  # plain http off loopback
        ("https://user:pw@control.example.org", TOKEN),
        ("ftp://127.0.0.1", TOKEN),
        ("http://127.0.0.1:8202", "test-secret-line1\ntest-secret-line2-0123456789"),
        ("http://127.0.0.1:8202", "short"),
    ],
)
def test_an_address_or_token_the_client_should_not_use_is_refused(url: str, token: str) -> None:
    with pytest.raises(ValueError, match=r"control service|token") as refused:
        AvailabilityClient(url, token)
    assert "test-secret" not in str(refused.value)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8202",
        "http://127.0.0.2:8202",
        "http://127.9.9.9:8202",
        "http://[::1]:8202",
    ],
)
def test_plain_http_reaches_control_on_any_loopback_address(url: str) -> None:
    """The launcher lets control listen on any loopback address (127.0.0.0/8), so the
    workspace starts with any of them."""
    assert AvailabilityClient(url, TOKEN).url == url


def test_a_check_outlasts_controls_longest():
    """On connector sandboxes control waits up to ``LIST_SECONDS`` for a slot of the
    project's connector, then the listing's ``LIST_SECONDS`` and ``MARGIN``: the
    workspace's bound on a check is longer, so it never gives up before control answers."""
    from sandbox_science.orchestrator.confinement.canaries import MARGIN
    from sandbox_science.orchestrator.mcp_canaries import LIST_SECONDS

    assert CHECK_SECONDS > LIST_SECONDS + LIST_SECONDS + MARGIN


def _private_ca(directory: Path) -> tuple[ssl.SSLContext, Path]:
    """A test-only self-signed certificate for localhost, and the server context with it."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), False)
        .sign(key, hashes.SHA256())
    )
    cert_file, key_file = directory / "control.crt", directory / "control.key"
    cert_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(cert_file, key_file)
    return context, cert_file


async def test_an_https_control_service_is_checked_with_its_private_ca(tmp_path: Path) -> None:
    """The Kubernetes bundle's control service is https, signed by the site's private CA."""

    async def check(request: web.Request) -> web.Response:
        return web.json_response({"status": "listed", "tool_count": 2})

    app = web.Application()
    app.router.add_post("/mcp-check", check)
    context, ca = _private_ca(tmp_path)
    server = TestServer(app, host="localhost")
    await server.start_server(ssl=context)
    try:
        url = f"https://localhost:{server.port}"
        found = await AvailabilityClient(url, TOKEN, ca_file=ca).check("p1", "papers")
        assert (found.status, found.tool_count) == ("listed", 2)
        # Without the CA the certificate is not trusted: unavailable, never an error.
        assert (await AvailabilityClient(url, TOKEN).check("p1", "papers")).status == (
            "unavailable"
        )
    finally:
        await server.close()
    with pytest.raises(ValueError, match="https"):
        AvailabilityClient("http://127.0.0.1:8202", TOKEN, ca_file=ca)


STATUS: dict[str, Any] = {
    "projects": {
        "crypto": {
            "connector": {
                "connected": True,
                "since": "2026-11-29T10:00:00Z",
                "draining": [{"since": "2026-11-29T09:59:00Z", "requests": 2}],
            },
            "servers": {
                "papers": {"state": "served", "since": "2026-11-29T10:00:00Z", "canary": None},
                "web": {"state": "not_in_policy", "since": None, "canary": None},
            },
        },
        "lattice": {
            "connector": {"connected": False, "since": "2026-11-29T09:00:00Z", "draining": []},
            "servers": {
                "papers": {"state": "connector_unavailable", "since": "2026-11-29T09:00:00Z"}
            },
        },
    }
}
"""Control's ``GET /mcp-status`` for two projects in different states."""


async def test_controls_status_is_read_with_the_token_and_shared_within_its_interval(
    aiohttp_client: ClientFactory,
) -> None:
    asked: list[str] = []

    async def status(request: web.Request) -> web.Response:
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        asked.append(request.path)
        return web.json_response(STATUS)

    app = web.Application()
    app.router.add_get("/mcp-status", status)
    control = await aiohttp_client(app)
    now = [1000.0]
    client = AvailabilityClient(str(control.make_url("")), TOKEN, clock=lambda: now[0])
    read = await client.status()
    assert read.unavailable is None
    assert read.status is not None
    crypto = read.status.projects["crypto"]
    assert crypto.connector.connected
    assert [item.requests for item in crypto.connector.draining] == [2]
    assert {name: server.state for name, server in crypto.servers.items()} == {
        "papers": "served",
        "web": "not_in_policy",
    }
    lattice = read.status.projects["lattice"]
    assert (lattice.connector.connected, lattice.servers["papers"].state) == (
        False,
        "connector_unavailable",
    )
    now[0] += STATUS_INTERVAL - 0.5
    assert await client.status() is read  # within the interval: the same read, and its time
    assert asked == ["/mcp-status"]
    now[0] += 0.5
    again = await client.status()
    assert again is not read
    assert again.at >= read.at
    assert asked == ["/mcp-status"] * 2


@pytest.mark.parametrize(
    ("reply", "said"),
    [
        (web.Response(status=404), "control refused it (HTTP 404)"),
        (web.Response(status=503), "control refused it (HTTP 503)"),
        (web.Response(body=b"not json"), "not a status"),
        (web.json_response({"projects": ["crypto"]}), "not a status"),
        (
            web.Response(
                body=b"{" + b" " * MAX_STATUS_BYTES + b"}", content_type="application/json"
            ),
            "exceeds its bound",
        ),
    ],
)
async def test_a_status_control_does_not_give_is_none_and_says_why(
    aiohttp_client: ClientFactory, reply: web.Response, said: str
) -> None:
    async def status(request: web.Request) -> web.Response:
        return reply

    app = web.Application()
    app.router.add_get("/mcp-status", status)
    control = await aiohttp_client(app)
    read = await AvailabilityClient(str(control.make_url("")), TOKEN).status()
    assert read.status is None
    assert read.unavailable is not None
    assert said in read.unavailable


async def test_an_absent_control_services_status_cannot_be_reached() -> None:
    client = AvailabilityClient("http://127.0.0.1:9", TOKEN)
    read = await client.status()
    assert (read.status, read.unavailable) == (None, "control cannot be reached")
    assert await client.status() is read  # a failed read answers its interval too


async def test_one_projects_unreadable_entry_leaves_the_others_readable(
    aiohttp_client: ClientFactory,
) -> None:
    """Each project's entry is read apart: one the workspace cannot read is that project's
    alone, and one with more superseded connections than it lists still reads, the rest
    counted, so that no project blanks another's page."""
    many = [{"since": "2026-11-29T09:00:00Z", "requests": 1}] * (MAX_DRAINING + 3)
    answer = {
        "projects": {
            "crypto": STATUS["projects"]["crypto"],
            "lattice": {"connector": {"connected": True}, "servers": {"papers": {"state": "?"}}},
            "quantum": {"servers": {}},
            "busy": {
                "connector": {"connected": True, "since": "2026-11-29T10:00:00Z", "draining": many},
                "servers": {"papers": {"state": "served", "since": "2026-11-29T10:00:00Z"}},
            },
        }
    }

    async def status(request: web.Request) -> web.Response:
        return web.json_response(answer)

    app = web.Application()
    app.router.add_get("/mcp-status", status)
    control = await aiohttp_client(app)
    read = await AvailabilityClient(str(control.make_url("")), TOKEN).status()
    assert read.unavailable is None
    assert read.status is not None
    assert set(read.status.projects) == {"crypto", "busy"}
    assert read.status.unreadable == {"lattice", "quantum"}
    busy = read.status.projects["busy"].connector
    assert (len(busy.draining), busy.more_draining) == (MAX_DRAINING, 3)
    assert read.status.projects["crypto"].connector.more_draining == 0


async def test_status_reads_are_shared_and_bounded(aiohttp_server: Any) -> None:
    """Ten views at once share one read; a control that never answers is said to be
    unreachable once the read's bound has passed."""
    reads = 0
    release = asyncio.Event()

    async def status(request: web.Request) -> web.Response:
        nonlocal reads
        reads += 1
        await release.wait()
        return web.json_response({"projects": {}})

    app = web.Application()
    app.router.add_get("/mcp-status", status)
    server = await aiohttp_server(app)
    client = AvailabilityClient(str(server.make_url("")).rstrip("/"), TOKEN, status_seconds=0.5)
    started = time.monotonic()
    found = await asyncio.gather(*(client.status() for _ in range(10)))
    elapsed = time.monotonic() - started
    release.set()
    assert reads == 1
    assert {item.unavailable for item in found} == {"control cannot be reached"}
    assert 0.4 <= elapsed < 4
