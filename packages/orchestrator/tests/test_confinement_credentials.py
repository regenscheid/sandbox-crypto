# SPDX-License-Identifier: MIT
"""Control-issued runtime credentials and the runtime manager's listener (KRB-6, KRB-7)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import BaseTestServer, TestServer
from pydantic import ValidationError

from sandbox_science.contracts.managed_connectors import Reason
from sandbox_science.orchestrator.confinement.connector_access import ConnectorAccess
from sandbox_science.orchestrator.confinement.connector_hub import ConnectorHub
from sandbox_science.orchestrator.confinement.credentials import (
    CONNECTOR_JOURNAL,
    JOURNAL,
    KEPT_ISSUES,
    ConnectorCredentials,
    ConnectorFiles,
    ConnectorIssued,
    CredentialsError,
    Issued,
    RuntimeCredentials,
)
from sandbox_science.orchestrator.confinement.server import (
    ConnectorAccessSettings,
    ControlSettings,
    create_app,
    private_token,
)
from sandbox_science.orchestrator.confinement.transport import (
    CONTROL_HEADER,
    CONTROL_PROTOCOL,
    Capability,
    Reply,
    Request,
)
from sandbox_science.testing import eventually

from .managed_support import assign, managed
from .test_confinement_control import TOKEN, private
from .test_confinement_tls import certificates, settings, worker_ready

MANAGER = "test-secret-manager-capability-0123456789abcdef"
FIRST, SECOND = "a" * 32, "b" * 32


def credentials(
    directory: Path, entropy: Callable[[int], bytes] = secrets.token_bytes
) -> RuntimeCredentials:
    """A started instance; a second call on the same directory is a control restart."""
    issuer = RuntimeCredentials(
        directory / "state" / JOURNAL,
        directory / "runtime.token",
        directory / "state" / "generation",
        placeholder="runtime-test",
        entropy=entropy,
    )
    issuer.start()
    return issuer


def files(directory: Path) -> Issued:
    return Issued(
        generation=(directory / "state" / "generation").read_text().strip(),
        token=private_token(directory / "runtime.token"),
    )


def test_latest_request_replays_the_same_values(tmp_path: Path) -> None:
    issuer = credentials(tmp_path)
    issued = issuer.issue(FIRST, occupied=False)
    assert issued.generation.startswith("runtime-")
    assert len(issued.generation) == len("runtime-") + 24
    assert files(tmp_path) == issued
    # A replay while the runtime is connected still gets the same values.
    assert issuer.issue(FIRST, occupied=True) == issued
    journal = (tmp_path / "state" / JOURNAL).read_text()
    assert issued.token not in journal
    assert hashlib.sha256(issued.token.encode()).hexdigest() in journal
    assert (tmp_path / "state" / JOURNAL).stat().st_mode & 0o777 == 0o600
    assert (tmp_path / "state" / "generation").stat().st_mode & 0o777 == 0o600


def test_older_and_superseded_requests_get_no_token(tmp_path: Path) -> None:
    issuer = credentials(tmp_path)
    first = issuer.issue(FIRST, occupied=False)
    second = issuer.issue(SECOND, occupied=False)
    assert second.generation != first.generation
    assert second.token != first.token
    with pytest.raises(CredentialsError) as older:
        issuer.issue(FIRST, occupied=False)
    assert older.value.kind == "superseded"
    assert files(tmp_path) == second
    restarted = credentials(tmp_path)
    with pytest.raises(CredentialsError) as superseded:
        restarted.issue(SECOND, occupied=False)
    assert superseded.value.kind == "superseded"
    with pytest.raises(CredentialsError):
        restarted.issue(FIRST, occupied=False)


def test_start_revokes_the_issued_token(tmp_path: Path) -> None:
    issued = credentials(tmp_path).issue(FIRST, occupied=False)
    credentials(tmp_path)
    assert private_token(tmp_path / "runtime.token") != issued.token
    states = [
        issue["state"] for issue in json.loads((tmp_path / "state" / JOURNAL).read_text())["issues"]
    ]
    assert states == ["superseded"]


def test_a_new_request_revokes_before_refusing_an_occupied_connection(tmp_path: Path) -> None:
    issuer = credentials(tmp_path)
    first = issuer.issue(FIRST, occupied=False)
    with pytest.raises(CredentialsError) as occupied:
        issuer.issue(SECOND, occupied=True)
    assert occupied.value.kind == "occupied"
    assert private_token(tmp_path / "runtime.token") != first.token
    with pytest.raises(CredentialsError):
        issuer.issue(FIRST, occupied=False)
    # The manager retries the same request once the runtime has drained.
    second = issuer.issue(SECOND, occupied=False)
    assert second.generation != first.generation
    assert issuer.issue(SECOND, occupied=False) == second


def test_crash_between_token_and_journal_yields_fresh_values(tmp_path: Path) -> None:
    issuer = credentials(tmp_path)
    with pytest.raises(CredentialsError):
        issuer.issue(FIRST, occupied=True)
    # Step 4 wrote generation and token, then the process died before the journal.
    stray = Issued(generation="runtime-" + "c" * 24, token="d" * 64)
    private(tmp_path / "state" / "generation", stray.generation)
    private(tmp_path / "runtime.token", stray.token)
    restarted = credentials(tmp_path)
    assert private_token(tmp_path / "runtime.token") != stray.token
    retried = restarted.issue(FIRST, occupied=False)
    assert retried.token != stray.token
    assert retried.generation != stray.generation
    assert files(tmp_path) == retried


def test_no_generation_is_ever_reissued(tmp_path: Path) -> None:
    generations = [b"\x01" * 12, b"\x01" * 12, b"\x02" * 12, b"\x02" * 12, b"\x03" * 12]

    def entropy(size: int) -> bytes:
        return generations.pop(0) if size == 12 else secrets.token_bytes(size)

    issuer = credentials(tmp_path, entropy)
    assert issuer.issue(FIRST, occupied=False).generation == "runtime-" + "01" * 12
    assert issuer.issue(SECOND, occupied=False).generation == "runtime-" + "02" * 12
    assert credentials(tmp_path, entropy).issue("e" * 32, occupied=False).generation == (
        "runtime-" + "03" * 12
    )
    assert generations == []


def test_the_journal_keeps_a_bounded_window_of_issues(tmp_path: Path) -> None:
    issuer = credentials(tmp_path)
    requests = [f"{number:032x}" for number in range(KEPT_ISSUES + 44)]
    issued = [issuer.issue(request, occupied=False) for request in requests][-1]
    journal = json.loads((tmp_path / "state" / JOURNAL).read_text())["issues"]
    assert len(journal) == KEPT_ISSUES
    assert [issue["request"] for issue in journal] == requests[-KEPT_ISSUES:]
    assert issuer.issue(requests[-1], occupied=False) == issued  # the latest still replays
    with pytest.raises(CredentialsError) as older:
        issuer.issue(requests[-KEPT_ISSUES], occupied=False)  # still in the window
    assert older.value.kind == "superseded"
    restarted = credentials(tmp_path)
    assert len(json.loads((tmp_path / "state" / JOURNAL).read_text())["issues"]) == KEPT_ISSUES
    fresh = restarted.issue(requests[0], occupied=False)  # beyond it: fresh values only
    assert fresh.generation not in {issue["generation"] for issue in journal}
    assert fresh.token != issued.token


def test_the_configured_placeholder_generation_is_never_issued(tmp_path: Path) -> None:
    generations = [b"\x00" * 12, b"\x04" * 12]

    def entropy(size: int) -> bytes:
        return generations.pop(0) if size == 12 else secrets.token_bytes(size)

    issuer = RuntimeCredentials(
        tmp_path / "state" / JOURNAL,
        tmp_path / "runtime.token",
        tmp_path / "state" / "generation",
        placeholder="runtime-" + "00" * 12,
        entropy=entropy,
    )
    issuer.start()
    assert issuer.issue(FIRST, occupied=False).generation == "runtime-" + "04" * 12


def configured(directory: Path, worker: str, port: int, **fields: object) -> ControlSettings:
    digest = hashlib.sha256(MANAGER.encode()).hexdigest()
    return settings(
        directory,
        worker,
        **{
            "manager_listen": f"127.0.0.1:{port}",
            "manager_token_sha256_file": private(directory / "manager.sha256", digest),
            "generation_file": directory / "state" / "generation",
            **fields,
        },
    )


@asynccontextmanager
async def control(
    directory: Path, port: int, worker: web.Application | None = None
) -> AsyncIterator[tuple[BaseTestServer, aiohttp.ClientSession, str]]:
    backend_app = worker or web.Application()
    if worker is None:
        backend_app.router.add_get("/v1/ready", worker_ready)
    async with TestServer(backend_app) as backend:
        app = create_app(configured(directory, str(backend.make_url("")), port))
        async with TestServer(app) as server, aiohttp.ClientSession() as client:
            yield server, client, f"http://127.0.0.1:{port}"


async def ask(
    client: aiohttp.ClientSession,
    manager: str,
    body: bytes | str,
    token: str | None = MANAGER,
) -> tuple[int, dict[str, object] | None]:
    headers = {"Authorization": "Bearer " + token} if token is not None else {}
    data = body.encode() if isinstance(body, str) else body
    async with client.post(manager + "/runtime/credentials", data=data, headers=headers) as reply:
        parsed = await reply.json() if reply.content_type == "application/json" else None
        return reply.status, parsed


def request(identity: str) -> str:
    return json.dumps({"request": identity})


@pytest.mark.parametrize(
    "header",
    [None, "Bearer test-secret-wrong-manager-token-0123456789", "Basic " + MANAGER, MANAGER],
)
async def test_manager_token_is_checked_by_digest_and_failure_answers_404(
    tmp_path: Path, unused_tcp_port: int, header: str | None
) -> None:
    async with control(tmp_path, unused_tcp_port) as (_, client, manager):
        headers = {"Authorization": header} if header is not None else {}
        async with client.post(
            manager + "/runtime/credentials", data=request(FIRST), headers=headers
        ) as refused:
            assert refused.status == 404
        status, issued = await ask(client, manager, request(FIRST))
        assert status == 200
        assert issued is not None
        assert set(issued) == {"generation", "token"}


@pytest.mark.parametrize(
    "body",
    [
        "",
        "not json",
        '{"request": "' + "A" * 32 + '"}',
        '{"request": "' + "a" * 31 + '"}',
        '{"request": 1}',
        '{"request": "' + "a" * 32 + '", "generation": "runtime-chosen"}',
        "x" * 4096,
    ],
)
async def test_credentials_requests_are_strict_and_bounded(
    tmp_path: Path, unused_tcp_port: int, body: str
) -> None:
    async with control(tmp_path, unused_tcp_port) as (_, client, manager):
        status, refused = await ask(client, manager, body)
        assert status == (413 if len(body) > 1024 else 400)
        assert refused is not None
        assert refused["error"] == "invalid_request"
        assert not (tmp_path / "state" / "generation").exists()


async def test_listeners_are_separate_and_health_names_the_control_instance(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    async with control(tmp_path, unused_tcp_port) as (server, client, manager):
        runtime = str(server.make_url("")).rstrip("/")
        async with client.post(
            runtime + "/runtime/credentials",
            data=request(FIRST),
            headers={"Authorization": "Bearer " + MANAGER},
        ) as missing:
            assert missing.status in (404, 405)
        for route in ("/control", "/ready", "/live"):
            async with client.get(manager + route) as absent:
                assert absent.status == 404
        async with client.get(manager + "/health") as health:
            status = await health.json()
        async with client.get(runtime + "/health") as same:
            assert (await same.json())["control_instance"] == status["control_instance"]
        assert len(status["control_instance"]) == 32
        assert not status["runtime_connected"]
        assert not status["runtime_draining"]
    async with (
        control(tmp_path, unused_tcp_port) as (_, client, manager),
        client.get(manager + "/health") as restarted,
    ):
        assert (await restarted.json())["control_instance"] != status["control_instance"]


async def test_control_start_revokes_the_runtime_token(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    async with control(tmp_path, unused_tcp_port) as (server, client, _):
        assert private_token(tmp_path / "runtime.token") != TOKEN
        with pytest.raises(aiohttp.WSServerHandshakeError) as revoked:
            await client.ws_connect(
                server.make_url("/control"),
                headers={"Authorization": "Bearer " + TOKEN, CONTROL_HEADER: str(CONTROL_PROTOCOL)},
            )
        assert revoked.value.status == 404


async def test_new_request_revokes_then_answers_409_while_connected_or_draining(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    async def retained(request: web.Request) -> web.Response:
        entered.set()
        await release.wait()
        return await worker_ready(request)

    worker = web.Application()
    worker.router.add_get("/v1/ready", retained)
    async with control(tmp_path, unused_tcp_port, worker) as (server, client, manager):
        status, first = await ask(client, manager, request(FIRST))
        assert status == 200
        assert first is not None
        headers = {
            "Authorization": f"Bearer {first['token']}",
            CONTROL_HEADER: str(CONTROL_PROTOCOL),
        }
        socket = await client.ws_connect(server.make_url("/control"), headers=headers)
        try:
            await socket.send_str(
                Request(
                    id=1, capability=Capability.HANDSHAKE, payload={"image_revision": "a" * 40}
                ).model_dump_json()
            )
            await asyncio.wait_for(entered.wait(), 5)
            status, refused = await ask(client, manager, request(SECOND))
            assert (status, refused) == (
                409,
                {"error": "occupied", "message": "a runtime is connected or draining"},
            )
            assert private_token(tmp_path / "runtime.token") != first["token"]
            # The connected runtime is refused at its next frame.
            await socket.send_str(
                Request(id=2, capability=Capability.QUEUE, payload=None).model_dump_json()
            )
            denied = Reply.model_validate_json((await socket.receive(timeout=5)).data)
            assert (denied.id, denied.error) == (2, "denied")
            await socket.close()

            async def draining() -> bool:
                async with client.get(manager + "/health") as health:
                    return (await health.json())["runtime_draining"]

            await eventually(draining, timeout=5)
            status, _ = await ask(client, manager, request(SECOND))
            assert status == 409
        finally:
            release.set()
            await socket.close()

        async def idle() -> bool:
            async with client.get(manager + "/health") as health:
                current = await health.json()
                return not current["runtime_connected"] and not current["runtime_draining"]

        await eventually(idle, timeout=5)
        status, second = await ask(client, manager, request(SECOND))
        assert status == 200
        assert second is not None
        assert second["generation"] != first["generation"]
        status, older = await ask(client, manager, request(FIRST))
        assert (status, older) == (
            410,
            {"error": "superseded", "message": "the request was superseded"},
        )


async def test_issued_generation_reaches_the_runtime_handshake(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    async with control(tmp_path, unused_tcp_port) as (server, client, manager):
        status, issued = await ask(client, manager, request(FIRST))
        assert status == 200
        assert issued is not None
        headers = {
            "Authorization": f"Bearer {issued['token']}",
            CONTROL_HEADER: str(CONTROL_PROTOCOL),
        }
        async with client.ws_connect(server.make_url("/control"), headers=headers) as socket:
            await socket.send_str(
                Request(
                    id=1, capability=Capability.HANDSHAKE, payload={"image_revision": "a" * 40}
                ).model_dump_json()
            )
            ready = Reply.model_validate_json((await socket.receive(timeout=5)).data)
            assert ready.error is None
            assert isinstance(ready.payload, dict)
            assert ready.payload["generation"] == issued["generation"]


def test_manager_settings_are_off_unless_configured(tmp_path: Path) -> None:
    host = settings(tmp_path, "http://unused.invalid")
    assert host.manager_token_sha256_file is None
    # A serialized host configuration names the default listener but enables nothing.
    assert ControlSettings.model_validate_json(host.model_dump_json()) == host
    with pytest.raises(ValidationError, match="require generation_file"):
        settings(
            tmp_path,
            "http://unused.invalid",
            manager_token_sha256_file=private(tmp_path / "manager.sha256", "0" * 64),
        )
    with pytest.raises(ValidationError, match="non-loopback manager bind requires TLS"):
        configured(tmp_path, "http://unused.invalid", 8444, manager_listen="0.0.0.0:8444")
    with pytest.raises(ValidationError, match="port of its own"):
        configured(tmp_path, "http://unused.invalid", 8202)
    tls, _ = certificates(tmp_path)
    remote = configured(
        tmp_path,
        "http://unused.invalid",
        8444,
        manager_listen="0.0.0.0:8444",
        listen="0.0.0.0:8443",
        tls=tls,
    )
    assert remote.manager_listen == "0.0.0.0:8444"


async def test_host_control_without_manager_settings_is_unchanged(tmp_path: Path) -> None:
    worker = web.Application()
    worker.router.add_get("/v1/ready", worker_ready)
    async with TestServer(worker) as backend:
        app = create_app(settings(tmp_path, str(backend.make_url(""))))
        async with TestServer(app) as server, aiohttp.ClientSession() as client:
            async with client.get(server.make_url("/health")) as health:
                assert "control_instance" not in await health.json()
            async with client.post(server.make_url("/runtime/credentials")) as missing:
                assert missing.status in (404, 405)
    assert private_token(tmp_path / "runtime.token") == TOKEN
    assert not (tmp_path / "state" / JOURNAL).exists()


async def test_unreadable_manager_digest_prevents_startup(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    configured_settings = configured(tmp_path, "http://unused.invalid", unused_tcp_port)
    private(tmp_path / "manager.sha256", "not-a-digest")
    with pytest.raises(ValueError, match="invalid shape"):
        async with TestServer(create_app(configured_settings)):
            pass


# Connector tokens (docs/specs/connector-sandboxes.md, CS-10): issued to the runtime manager
# per project, never refused while a connector is connected or draining.

CONNECTOR_PROJECTS = ("crypto", "lattice")
SERVERS = ("papers", "eprint")
THIRD = "c" * 32


def connector_files(directory: Path) -> dict[str, ConnectorFiles]:
    return {
        project: ConnectorFiles.of(directory / "memory", project) for project in CONNECTOR_PROJECTS
    }


def assigned(project: str) -> tuple[str, ...] | None:
    """The servers the managed records give each connector project: both of them."""
    return SERVERS if project in CONNECTOR_PROJECTS else None


def connector_credentials(directory: Path) -> ConnectorCredentials:
    """A started issuer; a second call on the same directory is a control restart."""
    issuer = ConnectorCredentials(
        directory / "state" / CONNECTOR_JOURNAL,
        directory / "memory",
        (*CONNECTOR_PROJECTS, "unnamed"),
        assigned,
    )
    issuer.start()
    return issuer


def registered(directory: Path, project: str) -> dict[str, object] | None:
    """The project's registration, its token's digest and servers."""
    path = connector_files(directory)[project].registration
    if not path.exists():
        return None
    found = json.loads(path.read_text())
    return {key: found[key] for key in ("token_sha256", "servers")}


def digest(token: str | None) -> str | None:
    return hashlib.sha256(token.encode()).hexdigest() if token is not None else None


def test_a_connector_token_is_registered_by_its_digest_and_its_request_replays(
    tmp_path: Path,
) -> None:
    issuer = connector_credentials(tmp_path)
    issued = issuer.issue(FIRST, "crypto", ("papers",))
    assert issued.project == "crypto"
    assert issued.token is not None
    assert len(issued.token) == 64
    assert registered(tmp_path, "crypto") == {
        "token_sha256": digest(issued.token),
        "servers": ["papers"],
    }
    files = connector_files(tmp_path)["crypto"]
    assert private_token(files.token) == issued.token
    for path in (files.registration, files.token, tmp_path / "state" / CONNECTOR_JOURNAL):
        assert path.stat().st_mode & 0o777 == 0o600
    journal = (tmp_path / "state" / CONNECTOR_JOURNAL).read_text()
    assert issued.token not in journal
    assert hashlib.sha256(issued.token.encode()).hexdigest() in journal
    # A retry of the latest request, its values unused, gets the same token.
    assert issuer.issue(FIRST, "crypto", ("papers",)) == issued
    with pytest.raises(CredentialsError) as other:
        issuer.issue(FIRST, "crypto", ("eprint",))
    assert other.value.kind == "invalid_request"


def test_one_projects_connector_issue_never_touches_anothers(tmp_path: Path) -> None:
    issuer = connector_credentials(tmp_path)
    crypto = issuer.issue(FIRST, "crypto", ("papers",))
    lattice = issuer.issue(SECOND, "lattice", SERVERS)
    following = issuer.issue(THIRD, "crypto", ("papers",))
    assert following.token not in (crypto.token, lattice.token)
    assert registered(tmp_path, "crypto") == {
        "token_sha256": digest(following.token),
        "servers": ["papers"],
    }
    # Lattice's registration, and its replay, are its own.
    assert registered(tmp_path, "lattice") == {
        "token_sha256": digest(lattice.token),
        "servers": list(SERVERS),
    }
    assert issuer.issue(SECOND, "lattice", SERVERS) == lattice
    with pytest.raises(CredentialsError) as older:
        issuer.issue(FIRST, "crypto", ("papers",))
    assert older.value.kind == "superseded"


def test_a_project_left_with_no_server_is_registered_with_none_and_no_token(
    tmp_path: Path,
) -> None:
    issuer = connector_credentials(tmp_path)
    issuer.issue(FIRST, "crypto", ("papers",))
    none = issuer.issue(SECOND, "crypto", ())
    assert none.token is None
    assert registered(tmp_path, "crypto") == {"token_sha256": None, "servers": []}
    assert not connector_files(tmp_path)["crypto"].token.exists()
    assert issuer.issue(SECOND, "crypto", ()) == none


def test_an_unregister_removes_the_registration_and_supersedes_every_earlier_request(
    tmp_path: Path,
) -> None:
    """The fence: the project's registration and token go at once, the request replays,
    and no replay or late request of an earlier one registers anything again; the other
    project's are untouched, and the manager's next request registers it again."""
    issuer = connector_credentials(tmp_path)
    crypto = issuer.issue(FIRST, "crypto", ("papers",))
    lattice = issuer.issue(SECOND, "lattice", SERVERS)
    files = connector_files(tmp_path)["crypto"]
    issuer.unregister(THIRD, "crypto")
    assert registered(tmp_path, "crypto") is None
    assert not files.token.exists()
    issuer.unregister(THIRD, "crypto")  # a replay
    assert registered(tmp_path, "crypto") is None
    with pytest.raises(CredentialsError) as replayed:
        issuer.issue(FIRST, "crypto", ("papers",))
    assert replayed.value.kind == "superseded"
    assert registered(tmp_path, "crypto") is None
    with pytest.raises(CredentialsError) as reused:
        issuer.issue(THIRD, "crypto", ("papers",))
    assert reused.value.kind == "superseded"
    assert registered(tmp_path, "lattice") == {
        "token_sha256": digest(lattice.token),
        "servers": list(SERVERS),
    }
    following = issuer.issue("d" * 32, "crypto", ("papers",))
    assert following.token not in (None, crypto.token)
    assert registered(tmp_path, "crypto") == {
        "token_sha256": digest(following.token),
        "servers": ["papers"],
    }
    with pytest.raises(CredentialsError) as late:
        issuer.unregister(THIRD, "crypto")
    assert late.value.kind == "superseded"
    assert registered(tmp_path, "crypto") is not None
    with pytest.raises(CredentialsError) as unknown:
        issuer.unregister("e" * 32, "other")
    assert unknown.value.kind == "invalid_request"
    # Its journal reads again at control's restart, the project unregistered until asked.
    issuer.unregister("f" * 32, "crypto")
    restarted = connector_credentials(tmp_path)
    assert registered(tmp_path, "crypto") is None
    with pytest.raises(CredentialsError) as fenced:
        restarted.issue("d" * 32, "crypto", ("papers",))
    assert fenced.value.kind == "superseded"
    assert restarted.issue("0" * 32, "crypto", ("papers",)).token is not None


def test_a_fenced_project_is_one_whose_connector_is_down(tmp_path: Path) -> None:
    """A run that starts while its project's connector is fenced is offered the project's
    own servers, which wait for its connector (CS-34), never told its policy leaves every
    server out."""
    issuer = connector_credentials(tmp_path)
    files = connector_files(tmp_path)["crypto"]
    issuer.issue(FIRST, "crypto", ("papers",))  # the connector's token
    issuer.unregister(SECOND, "crypto")  # the fence
    hub = ConnectorHub({"crypto": files.registration}, image_revision="r")
    access = ConnectorAccess(cast(Any, None), hub, managed(SERVERS, {"crypto": ("papers",)}))
    assert access.served("crypto") == ("papers",), access.withheld("crypto")
    assert access.withheld("crypto") is None
    # Left out by its policy, registered with no server: told so.
    issuer.issue(THIRD, "crypto", ())
    assert access.served("crypto") is None
    assert access.withheld("crypto") == {"offered": False, "reason": "policy"}


def test_control_start_unregisters_every_connector_project(tmp_path: Path) -> None:
    issued = connector_credentials(tmp_path).issue(FIRST, "crypto", ("papers",))
    restarted = connector_credentials(tmp_path)
    files = connector_files(tmp_path)["crypto"]
    # Down until the manager asks again: its connector's token is revoked with the runtime's.
    assert not files.registration.exists()
    assert not files.token.exists()
    with pytest.raises(CredentialsError) as superseded:
        restarted.issue(FIRST, "crypto", ("papers",))
    assert superseded.value.kind == "superseded"
    fresh = restarted.issue(SECOND, "crypto", ("papers",))
    assert fresh.token != issued.token
    assert registered(tmp_path, "crypto") == {
        "token_sha256": digest(fresh.token),
        "servers": ["papers"],
    }


def test_a_registration_says_why_the_owner_left_each_other_server_out(tmp_path: Path) -> None:
    """MC-15: the manager's request names, beside the servers it serves, why it left out
    each other server the records assign to the project, and the policy revision it
    compiled against; control keeps them in the registration, and refuses a request that
    names a server the records do not assign, or one both served and left out."""
    issuer = connector_credentials(tmp_path)
    revision = "sha256:" + "1" * 64
    issued = issuer.issue(FIRST, "crypto", ("papers",), {"eprint": "awaiting_policy"}, revision)
    path = connector_files(tmp_path)["crypto"].registration
    found = json.loads(path.read_text())
    assert (found["left_out"], found["policy"]) == ({"eprint": "awaiting_policy"}, revision)
    again = issuer.issue(FIRST, "crypto", ("papers",), {"eprint": "awaiting_policy"}, revision)
    assert again == issued
    lefts: tuple[dict[str, Reason], ...] = (
        {"elsewhere": "awaiting_ceiling"},
        {"papers": "awaiting_policy"},
    )
    for left in lefts:
        with pytest.raises(CredentialsError) as refused:
            issuer.issue(SECOND, "crypto", ("papers",), left, revision)
        assert refused.value.kind == "invalid_request"
    # A replay that names other reasons is another request.
    with pytest.raises(CredentialsError) as other:
        issuer.issue(FIRST, "crypto", ("papers",), {"eprint": "refused_floor"}, revision)
    assert other.value.kind == "invalid_request"


def test_a_server_held_for_listings_only_is_registered_served_and_left_out(
    tmp_path: Path,
) -> None:
    """MC-31 in Kubernetes: the manager names a server awaiting its classification both
    among the servers its connector holds and among those left out, which control
    registers, its token issued; its runs are offered none of it. A server named in both
    for any other reason, or one awaiting its classification the connector does not hold,
    is refused."""
    issuer = connector_credentials(tmp_path)
    listed: dict[str, Reason] = {"papers": "awaiting_classification"}
    issued = issuer.issue(FIRST, "crypto", ("papers",), listed)
    assert issued.token is not None
    path = connector_files(tmp_path)["crypto"].registration
    assert json.loads(path.read_text())["servers"] == ["papers"]
    access = ConnectorAccess(
        cast(Any, None),
        ConnectorHub({"crypto": path}, image_revision="r"),
        managed(SERVERS, {"crypto": SERVERS}),
    )
    assert access.served("crypto") is None
    assert access.withheld("crypto") == {"offered": False, "reason": "awaiting_classification"}
    wrong: tuple[tuple[tuple[str, ...], dict[str, Reason]], ...] = (
        (("papers",), {"papers": "awaiting_policy"}),
        ((), {"papers": "awaiting_classification"}),
    )
    for servers, left in wrong:
        with pytest.raises(CredentialsError) as refused:
            issuer.issue(SECOND, "crypto", servers, left)
        assert refused.value.kind == "invalid_request"


def test_a_changed_registration_ends_the_replay_of_its_token(tmp_path: Path) -> None:
    issuer = connector_credentials(tmp_path)
    issuer.issue(FIRST, "crypto", ("papers",))
    connector_files(tmp_path)["crypto"].registration.unlink()
    with pytest.raises(CredentialsError) as superseded:
        issuer.issue(FIRST, "crypto", ("papers",))
    assert superseded.value.kind == "superseded"


@pytest.mark.parametrize(
    ("project", "servers"),
    [("other", ()), ("unnamed", ()), ("crypto", ("elsewhere",)), ("crypto", ("papers",) * 2)],
)
def test_a_connector_request_names_a_project_and_servers_control_issues_for(
    tmp_path: Path, project: str, servers: tuple[str, ...]
) -> None:
    issuer = connector_credentials(tmp_path)
    with pytest.raises(CredentialsError) as refused:
        issuer.issue(FIRST, project, servers)
    assert refused.value.kind == "invalid_request"
    assert registered(tmp_path, "crypto") is None


def connector_control(
    directory: Path,
    worker: str,
    port: int,
    listen: int,
    servers: tuple[str, ...] = SERVERS,
    projects: tuple[str, ...] = CONNECTOR_PROJECTS,
) -> ControlSettings:
    """Control issuing connector tokens, the managed records in its store giving each
    project ``servers`` (MC-25)."""
    assign(directory / "state", dict.fromkeys(projects, servers))
    return configured(
        directory,
        worker,
        port,
        projects=projects,
        connectors=ConnectorAccessSettings(
            listen=f"127.0.0.1:{listen}", directory=directory / "memory", issued=True
        ),
    )


async def ask_connector(
    client: aiohttp.ClientSession, manager: str, body: object, token: str = MANAGER
) -> tuple[int, dict[str, object] | None]:
    async with client.post(
        manager + "/connectors/credentials",
        data=body if isinstance(body, str) else json.dumps(body),
        headers={"Authorization": "Bearer " + token},
    ) as reply:
        parsed = await reply.json() if reply.content_type == "application/json" else None
        return reply.status, parsed


async def test_the_manager_listener_issues_connector_tokens_never_409(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    """CS-10 over the real control service: a project's token opens its connection, the
    next one is issued while that connection holds the last, which then opens nothing new,
    and the other project's is untouched; each is the manager's alone to ask for."""
    from .test_confinement_connectors import open_connector

    port, listen = unused_tcp_port_factory(), unused_tcp_port_factory()
    worker = web.Application()
    worker.router.add_get("/v1/ready", worker_ready)
    async with TestServer(worker) as backend:
        configured_settings = connector_control(tmp_path, str(backend.make_url("")), port, listen)
        stale = connector_files(tmp_path)["crypto"]
        stale.registration.parent.mkdir(mode=0o700, parents=True)
        private(stale.registration, json.dumps({"token_sha256": "0" * 64, "servers": ["papers"]}))
        app = create_app(configured_settings)
        async with TestServer(app), aiohttp.ClientSession() as client:
            # Control's start unregistered what an earlier process left.
            assert not stale.registration.exists()
            manager = f"http://127.0.0.1:{port}"
            url = f"http://127.0.0.1:{listen}/connector"
            body = {"request": FIRST, "project": "crypto", "servers": ["papers"]}
            assert (await ask_connector(client, manager, body, token="test-secret-wrong"))[0] == 404
            status, first = await ask_connector(client, manager, body)
            assert status == 200
            assert first is not None
            assert first["project"] == "crypto"
            assert await ask_connector(client, manager, body) == (200, first)
            lattice = {"request": SECOND, "project": "lattice", "servers": list(SERVERS)}
            status, other = await ask_connector(client, manager, lattice)
            assert status == 200
            assert other is not None
            connector = await open_connector(client, url, "crypto", token=str(first["token"]))
            try:
                await connector.hello(servers=("papers",))
                # While it is connected, the next token is issued all the same.
                following = {"request": THIRD, "project": "crypto", "servers": ["papers"]}
                status, second = await ask_connector(client, manager, following)
                assert status == 200
                assert second is not None
                assert second["token"] != first["token"]
                with pytest.raises(aiohttp.WSServerHandshakeError) as old:
                    await open_connector(client, url, "crypto", token=str(first["token"]))
                assert old.value.status == 404
                fresh = await open_connector(client, url, "crypto", token=str(second["token"]))
                await fresh.close()
                assert registered(tmp_path, "lattice") == {
                    "token_sha256": digest(str(other["token"])),
                    "servers": list(SERVERS),
                }
            finally:
                await connector.close()
            refusals = (
                ({"request": FIRST, "project": "crypto", "servers": ["papers"]}, 410),
                ({"request": "d" * 32, "project": "other", "servers": []}, 400),
                ({"request": "d" * 32, "project": "crypto", "servers": ["elsewhere"]}, 400),
                ({"request": "d" * 32, "project": "crypto"}, 200),
                ("not json", 400),
            )
            for refused, expected in refusals:
                assert (await ask_connector(client, manager, refused))[0] == expected


async def test_the_manager_listener_unregisters_a_project_at_once(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    """The fence over the real control service: the project's connection closes at once,
    idle as it is, without waiting for a call, a canary or a check to ask for it, and its
    token opens no connection from then on; the request replays, an earlier one is
    superseded, and it is the manager's alone to ask for."""
    from .test_confinement_connectors import open_connector

    port, listen = unused_tcp_port_factory(), unused_tcp_port_factory()
    worker = web.Application()
    worker.router.add_get("/v1/ready", worker_ready)
    async with TestServer(worker) as backend:
        app = create_app(connector_control(tmp_path, str(backend.make_url("")), port, listen))
        async with TestServer(app), aiohttp.ClientSession() as client:
            manager = f"http://127.0.0.1:{port}"
            url = f"http://127.0.0.1:{listen}/connector"
            body = {"request": FIRST, "project": "crypto", "servers": ["papers"]}
            status, issued = await ask_connector(client, manager, body)
            assert status == 200
            assert issued is not None
            fence = {"request": SECOND, "project": "crypto"}

            async def unregister(
                asked: object, token: str = MANAGER
            ) -> tuple[int, dict[str, object] | None]:
                async with client.post(
                    manager + "/connectors/unregister",
                    data=asked if isinstance(asked, str) else json.dumps(asked),
                    headers={"Authorization": "Bearer " + token},
                ) as reply:
                    parsed = (
                        await reply.json() if reply.content_type == "application/json" else None
                    )
                    return reply.status, parsed

            connector = await open_connector(client, url, "crypto", token=str(issued["token"]))
            await connector.hello(servers=("papers",))
            assert (await unregister(fence, token="test-secret-wrong"))[0] == 404
            assert registered(tmp_path, "crypto") is not None
            assert await unregister(fence) == (200, {"project": "crypto"})
            assert registered(tmp_path, "crypto") is None
            await eventually(lambda: connector.closed, timeout=5.0, describe="its close")
            with pytest.raises(aiohttp.WSServerHandshakeError) as refused:
                await open_connector(client, url, "crypto", token=str(issued["token"]))
            assert refused.value.status == 404
            assert await unregister(fence) == (200, {"project": "crypto"})
            assert (await ask_connector(client, manager, body))[0] == 410
            assert registered(tmp_path, "crypto") is None
            for asked, expected in (
                ({"request": "d" * 32, "project": "other"}, 400),
                ({"request": "d" * 32}, 400),
                ("not json", 400),
            ):
                assert (await unregister(asked))[0] == expected


async def test_without_connector_token_files_control_issues_no_connector_token(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    async with control(tmp_path, unused_tcp_port) as (_, client, manager):
        body = {"request": FIRST, "project": "p", "servers": []}
        assert (await ask_connector(client, manager, body))[0] in (404, 405)


def test_control_issues_connector_tokens_through_the_manager_listener_alone(
    tmp_path: Path,
) -> None:
    issued = ConnectorAccessSettings(
        listen="127.0.0.1:8445", directory=tmp_path / "memory", issued=True
    )
    with pytest.raises(ValidationError, match="manager_token_sha256_file"):
        settings(tmp_path, "http://unused.invalid", projects=CONNECTOR_PROJECTS, connectors=issued)
    fence = private(tmp_path / "fence.sha256", "0" * 64)
    with pytest.raises(ValidationError, match="registers its connectors"):
        configured(
            tmp_path,
            "http://unused.invalid",
            8444,
            projects=CONNECTOR_PROJECTS,
            connectors=issued,
            fence_token_sha256_file=fence,
        )


MANY_SERVERS = tuple(f"server-{index:02d}-" + "x" * 46 for index in range(20))
"""Twenty servers of 56 characters: within the records' bounds (64 servers, names of up to
56 characters), and past the runtime's route's byte bound once named in one request."""


async def test_a_project_with_many_servers_gets_its_connector_token(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    """The connector route's byte bound is sized from the config's: a request naming as
    many servers as a project may have is answered, where the runtime's route keeps its
    own bound."""
    port, listen = unused_tcp_port_factory(), unused_tcp_port_factory()
    worker = web.Application()
    worker.router.add_get("/v1/ready", worker_ready)
    async with TestServer(worker) as backend:
        configured_settings = connector_control(
            tmp_path, str(backend.make_url("")), port, listen, MANY_SERVERS, ("crypto",)
        )
        async with TestServer(create_app(configured_settings)), aiohttp.ClientSession() as client:
            manager = f"http://127.0.0.1:{port}"
            body = {"request": FIRST, "project": "crypto", "servers": list(MANY_SERVERS)}
            status, answer = await ask_connector(client, manager, body)
            assert status == 200, (status, answer)
            # The runtime's request is held to its own bound.
            async with client.post(
                manager + "/runtime/credentials",
                data=json.dumps({"request": SECOND, "pad": "x" * 2048}),
                headers={"Authorization": "Bearer " + MANAGER},
            ) as reply:
                assert reply.status == 413


def test_issued_tokens_are_left_out_of_their_reprs() -> None:
    token = "f" * 64
    issued = ConnectorIssued(project="crypto", token=token)
    assert token not in repr(issued)
    assert token not in repr(Issued(generation="runtime-0123456789abcdef01234567", token=token))


async def test_the_fetch_routes_need_the_managers_token_and_only_the_result_reads_a_pack(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    """MC-36: the managed fetches' routes answer the manager's token alone; a fetch's state
    keeps a small bound, and only a result reads up to a pack's size."""
    async with control(tmp_path, unused_tcp_port) as (_, client, manager):
        async with client.get(manager + "/managed/fetches") as refused:
            assert refused.status == 404
        headers = {"Authorization": "Bearer " + MANAGER}
        async with client.get(manager + "/managed/fetches", headers=headers) as listed:
            assert (listed.status, await listed.json()) == (200, [])
        state = manager + "/managed/fetches/1/state"
        async with client.post(state, data="x" * 5000, headers=headers) as large:
            assert large.status == 413
        result = manager + "/managed/fetches/1/result"
        async with client.post(result, data=b"x" * 2_000_000, headers=headers) as read:
            assert (read.status, (await read.json())["message"]) == (409, "fetch 1 is not open")
