# SPDX-License-Identifier: MIT
"""The command line: where it listens, what it refuses, and a real server end to end."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import signal
import socket
import sqlite3
import stat
import sys
import threading
import time
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web

from sandbox_science.orchestrator.control import STARTUP_PATIENCE, ControlStore, migrations
from sandbox_science.orchestrator.documents import DocumentStore, store_path
from sandbox_science.workspace import app, cli
from sandbox_science.workspace.forward_auth import ForwardAuthSettings, Verifier
from sandbox_science.workspace.mcp_services import CONFIGURATION, Configuration
from sandbox_science.workspace.project_settings import MODEL_CONFIGURATION, ModelConfiguration
from sandbox_science.workspace.proxy import Exposure, PublicOrigin

COMMAND = Path(sys.executable).parent / "sandbox-science-workspace"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("127.0.0.1:8200", ("127.0.0.1", 8200)),
        ("localhost:0", ("localhost", 0)),
        ("[::1]:8200", ("::1", 8200)),
        ("0.0.0.0:65535", ("0.0.0.0", 65535)),  # noqa: S104 - parsing only
    ],
)
def test_listen_addresses(text: str, expected: tuple[str, int]) -> None:
    assert cli.parse_listen(text) == expected


@pytest.mark.parametrize("text", ["8200", ":8200", "127.0.0.1:", "127.0.0.1:x", "h:65536", ""])
def test_malformed_listen_addresses_are_refused(text: str) -> None:
    with pytest.raises(ValueError, match="not host:port"):
        cli.parse_listen(text)


@pytest.mark.parametrize(
    ("host", "loopback"),
    [
        ("127.0.0.1", True),
        ("127.8.9.10", True),
        ("::1", True),
        ("localhost", True),
        ("0.0.0.0", False),  # noqa: S104 - classifying only
        ("::", False),
        ("192.168.1.5", False),
        ("babbage", False),
        ("localhost.example", False),
    ],
)
def test_only_loopback_counts_as_loopback(host: str, loopback: bool) -> None:
    assert cli.is_loopback(host) is loopback


@pytest.mark.parametrize(
    ("host", "preview_host", "given", "name"),
    [
        # By default the viewer on 127.0.0.1 is given by localhost: another site (FG-17).
        ("127.0.0.1", "127.0.0.1", None, "localhost"),
        # A workspace named localhost keeps the address, which is then the other site.
        ("localhost", "127.0.0.1", None, "127.0.0.1"),
        ("localhost", "localhost", None, "localhost"),
        ("127.0.0.1", "127.0.0.2", None, "127.0.0.2"),
        ("::1", "::1", None, "::1"),
        # Configurable: the listen address itself, as before.
        ("127.0.0.1", "127.0.0.1", "127.0.0.1", "127.0.0.1"),
    ],
)
def test_the_preview_origin_is_given_by_localhost_by_default(
    host: str, preview_host: str, given: str | None, name: str
) -> None:
    assert cli.preview_name(host, preview_host, given) == name
    cli.check_preview_name(name, preview_host)


@pytest.mark.parametrize(
    ("name", "preview_host"),
    [
        ("127.0.0.2", "127.0.0.1"),  # not where the viewer listens
        ("viewer.example", "127.0.0.1"),  # the host check would refuse it
        ("[::1]", "::1"),
        ("bad name", "0.0.0.0"),  # noqa: S104 - checking only
        ("http://viewer.example", "0.0.0.0"),  # noqa: S104 - checking only
    ],
)
def test_a_preview_name_the_listener_would_not_answer_to_is_refused(
    name: str, preview_host: str
) -> None:
    with pytest.raises(ValueError, match="--preview-name"):
        cli.check_preview_name(name, preview_host)


@pytest.mark.parametrize(
    ("listen", "name", "warned"),
    [
        (["--listen", "127.0.0.1:8200"], "localhost", None),
        (["--listen", "localhost:8200"], "localhost", "listen on 127.0.0.1"),
        (["--preview-name", "127.0.0.1"], "127.0.0.1", "drop --preview-name, or give "
         "--preview-name localhost"),
        (["--preview-listen", "127.0.0.2:8201"], "127.0.0.2", None),
    ],
)  # fmt: skip
def test_serve_warns_only_when_the_preview_origin_shares_the_site(
    state_dir: Path,
    static_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    listen: list[str],
    name: str,
    warned: str | None,
) -> None:
    given: list[object] = []

    async def serve(*args: object) -> None:
        preview = args[3]
        assert isinstance(preview, tuple)
        given.append(preview[-1])

    monkeypatch.setattr(cli, "serve", serve)
    args = ["serve", "--state-dir", str(state_dir), "--static", str(static_dir), *listen]
    assert cli.main(args) == 0
    assert given == [name]
    assert ("shares the workspace's host" in caplog.text) is (warned is not None)
    assert warned is None or warned in caplog.text


def test_an_mcp_service_leaves_the_preview_origin_localhost(
    state_dir: Path, static_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The services' loop once reused the viewer's host name variable, so with an MCP
    # service configured the viewer's origin became http://<service>:8201 (Mac, 2026-10-21).
    given: list[object] = []

    async def serve(*args: object) -> None:
        preview = args[3]
        assert isinstance(preview, tuple)
        given.append(preview[-1])

    monkeypatch.setattr(cli, "serve", serve)
    args = ["serve", "--state-dir", str(state_dir), "--static", str(static_dir)]
    args += ["--mcp-project", "p1", "--mcp-service", "crypto-research-mcp=research papers"]
    assert cli.main(args) == 0
    assert given == ["localhost"]


def test_without_the_direct_paths_project_controls_status_names_each_projects_services(
    state_dir: Path,
    static_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """On connector sandboxes the services are the deployment's and control's status names
    each project's (CS-20): --mcp-service then needs --mcp-check with its token, and the
    workspace serves no one project."""
    served: list[Configuration] = []

    async def serve(given: web.Application, *_: object, **__: object) -> None:
        served.append(given[CONFIGURATION])

    monkeypatch.setattr(cli, "serve", serve)
    token = tmp_path / "check.token"
    token.write_text("test-secret-workspace-check-0123456789abcdef\n")
    base = ["serve", "--state-dir", str(state_dir), "--static", str(static_dir)]
    base += ["--mcp-service", "papers=Find papers", "--mcp-service", "web=Fetch pages"]
    check = ["--mcp-check", "http://127.0.0.1:8202", "--mcp-check-token-file", str(token)]
    assert cli.main([*base, *check]) == 0
    (configured,) = served
    assert configured.project is None
    assert [item.name for item in configured.services] == ["papers", "web"]
    assert configured.checks is not None
    for wrong, said in (
        ([], "--mcp-service needs --mcp-project (the direct path) or --mcp-check"),
        (check[:2], "--mcp-check and --mcp-check-token-file must be given together"),
    ):
        with pytest.raises(SystemExit) as refused:
            cli.main([*base, *wrong])
        assert refused.value.code == 2
        assert said in capsys.readouterr().err


def test_every_agent_alias_takes_an_effort_whatever_its_api(
    state_dir: Path, static_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every adapter takes an effort (docs/specs/context-management.md, CM-41): a Messages
    alias accepts one, the reviewer defaults to medium on every API, and an alias with no
    API named is the run service's choice, shown as none."""
    served: list[ModelConfiguration] = []

    async def serve(given: web.Application, *_: object, **__: object) -> None:
        served.append(given[MODEL_CONFIGURATION])

    monkeypatch.setattr(cli, "serve", serve)
    args = [
        "serve",
        "--state-dir",
        str(state_dir),
        "--static",
        str(static_dir),
        "--agent-model",
        "main=claude",
        "--agent-model",
        "delegated=sol",
        "--agent-model",
        "reviewer=claude",
        "--agent-api",
        "claude=messages",
        "--agent-effort",
        "main=high",
    ]
    assert cli.main(args) == 0
    (configured,) = served
    assert configured.available == {"claude": "messages", "sol": None}
    assert configured.defaults["main"].reasoning_effort == "high"
    assert configured.defaults["reviewer"].reasoning_effort == "medium"
    assert configured.defaults["delegated"].reasoning_effort is None


def test_another_address_needs_allow_remote(tmp_path: Path, static_dir: Path) -> None:
    with pytest.raises(SystemExit) as refused:
        cli.main(
            ["serve", "--state-dir", str(tmp_path), "--static", str(static_dir),
             "--listen", "0.0.0.0:8200"]
        )  # fmt: skip
    assert refused.value.code == 2


def test_a_missing_build_or_state_directory_is_an_error(
    tmp_path: Path, static_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    common = ["serve", "--listen", "127.0.0.1:0"]
    no_state = cli.main([*common, "--state-dir", str(tmp_path / "missing"), "--static", "x"])
    assert no_state == 1
    assert "no state directory" in capsys.readouterr().err
    no_build = cli.main([*common, "--state-dir", str(tmp_path), "--static", str(tmp_path)])
    assert no_build == 1
    assert "npm run build" in capsys.readouterr().err


def test_the_server_brings_the_control_store_up_to_date_or_says_why_not(
    state_dir: Path,
    static_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    served: list[bool] = []

    async def serve(*_: object) -> None:
        served.append(True)

    monkeypatch.setattr(cli, "serve", serve)
    args = ["serve", "--state-dir", str(state_dir), "--static", str(static_dir)]
    store = DocumentStore(store_path(state_dir))
    store.initialize()
    store.close()

    def add_notes(schema: migrations.Schema) -> None:
        schema.execute("CREATE TABLE notes (text TEXT NOT NULL) STRICT")

    # A later version adds a step: the server's writer runs it before the views read.
    with monkeypatch.context() as later:
        later.setattr(migrations, "MIGRATIONS", (*migrations.MIGRATIONS, add_notes))
        later.setattr(migrations, "VERSION", migrations.VERSION + 1)
        assert cli.main(args) == 0
        reader = DocumentStore(store_path(state_dir), readonly=True)
        assert reader.documents("p1") == []
        reader.close()
    assert served == [True]
    # This version cannot use a newer store: the server does not start, and says why.
    assert cli.main(args) == 1
    assert served == [True]
    assert "newer than this version's" in capsys.readouterr().err


@pytest.mark.parametrize("worker", [False, True], ids=["alone", "with a worker"])
def test_every_open_of_the_control_store_at_the_start_waits_for_another_process(
    state_dir: Path,
    static_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    worker: bool,
) -> None:
    """At an upgrade control may hold the store for minutes while it migrates it: each of
    the workspace's opens at its start waits for it, the job state's (with ``--worker``, as
    the Kubernetes bundle always gives) as the writer's, rather than failing after a
    change's ten seconds and being started again for as long as the migration runs."""
    asked: list[float] = []
    opened = ControlStore.initialize

    def initialize(store: ControlStore, *, patience: float = 0.0) -> None:
        asked.append(patience)
        opened(store, patience=patience)

    async def serve(*_: object) -> None:
        pass

    monkeypatch.setattr(ControlStore, "initialize", initialize)
    monkeypatch.setattr(cli, "serve", serve)
    token = tmp_path / "worker.token"
    token.write_text("test-secret-worker-token")
    extra = ["--worker", "http://127.0.0.1:9", "--worker-token-file", str(token)]
    args = ["serve", "--state-dir", str(state_dir), "--static", str(static_dir)]
    assert cli.main([*args, *(extra if worker else [])]) == 0
    assert asked == [STARTUP_PATIENCE] * (2 if worker else 1)


@pytest.mark.slow
def test_with_a_worker_the_start_outwaits_a_store_held_past_a_changes_wait(
    state_dir: Path, static_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deploy of 2026-12-16 at small scale: the store held 12 s, past a change's 10 s,
    while ``serve`` starts with ``--worker``. It starts once the store is free."""
    served: list[bool] = []

    async def serve(*_: object) -> None:
        served.append(True)

    monkeypatch.setattr(cli, "serve", serve)
    token = tmp_path / "worker.token"
    token.write_text("test-secret-worker-token")
    holder = sqlite3.connect(store_path(state_dir), isolation_level=None, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")

    def release() -> None:
        holder.execute("COMMIT")
        holder.close()

    timer = threading.Timer(12.0, release)
    timer.start()
    started = time.monotonic()
    try:
        assert cli.main([
            "serve", "--state-dir", str(state_dir), "--static", str(static_dir),
            "--worker", "http://127.0.0.1:9", "--worker-token-file", str(token),
        ]) == 0  # fmt: skip
    finally:
        timer.join()
    assert time.monotonic() - started >= 11.5
    assert served == [True]


@pytest.mark.parametrize("worker", [False, True])
def test_an_old_control_store_stops_the_server_with_the_reason(
    state_dir: Path,
    static_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    worker: bool,
) -> None:
    async def serve(*_: object) -> None:
        raise AssertionError("the server must not start")

    monkeypatch.setattr(cli, "serve", serve)
    for found in state_dir.glob("control.sqlite3*"):  # in place of the new store
        found.unlink()
    database = sqlite3.connect(store_path(state_dir))
    database.execute("CREATE TABLE documents (document_id TEXT PRIMARY KEY)")
    database.execute("PRAGMA user_version = 1")
    database.commit()
    database.close()
    token = tmp_path / "worker.token"
    token.write_text("test-secret-worker-token")
    extra = ["--worker", "http://127.0.0.1:9", "--worker-token-file", str(token)]
    args = ["serve", "--state-dir", str(state_dir), "--static", str(static_dir)]
    assert cli.main([*args, *(extra if worker else [])]) == 1
    err = capsys.readouterr().err
    assert "error: control.sqlite3 is a development control store" in err
    assert "Traceback" not in err


def ipv6_loopback() -> bool:
    """Whether this computer has an IPv6 loopback to listen on."""
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
            probe.bind(("::1", 0))
    except OSError:
        return False
    return True


@pytest.mark.asyncio
async def test_another_program_on_the_viewers_ipv6_port_is_named(
    caplog: pytest.LogCaptureFixture,
) -> None:
    if not ipv6_loopback():
        pytest.skip("no IPv6 loopback here")
    runner = web.AppRunner(web.Application())
    await runner.setup()
    with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as other:
        other.bind(("::1", 0))
        other.listen()
        port = other.getsockname()[1]
        with caplog.at_level(logging.WARNING, "sandbox_science.workspace"):
            await cli._also_on_ipv6(runner, port)
    await runner.cleanup()
    assert f"another program listens on [::1]:{port}" in caplog.text


@pytest.mark.asyncio
async def test_the_server_prints_a_login_url_that_opens_a_session(
    state_dir: Path, static_dir: Path
) -> None:
    process = await asyncio.create_subprocess_exec(
        str(COMMAND),
        *("serve", "--state-dir", str(state_dir), "--static", str(static_dir)),
        *("--listen", "127.0.0.1:0"),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert process.stdout is not None
        printed = ""
        while "token=" not in printed:
            line = await asyncio.wait_for(process.stdout.readline(), 30)
            assert line, f"the server stopped; it printed {printed!r}"
            printed += line.decode()
        match = re.search(r"(http://127\.0\.0\.1:\d+)/login\?token=([A-Za-z0-9_-]{43})\n", printed)
        assert match is not None, printed
        base, token = match[1], match[2]
        # The viewer listens on 127.0.0.1 and is given by localhost, another site (FG-17).
        viewer = re.search(r"PDF viewer origin on (http://localhost:(\d+))/\n", printed)
        assert viewer is not None, printed
        origin, viewer_port = viewer[1], viewer[2]
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as session:
            async with session.get(
                f"http://127.0.0.1:{viewer_port}/viewer/",
                headers={"Host": f"localhost:{viewer_port}"},
            ) as named:
                assert named.status == 404  # answered: the stand-in build has no viewer
                assert f"frame-ancestors {base}" in named.headers["Content-Security-Policy"]
            async with session.get(f"{base}/") as page:
                assert origin in page.headers["Content-Security-Policy"]
            if ipv6_loopback():
                # Also on [::1], where a browser may try localhost first.
                async with session.get(
                    f"http://[::1]:{viewer_port}/viewer/",
                    headers={"Host": f"localhost:{viewer_port}"},
                ) as named_on_ipv6:
                    assert named_on_ipv6.status == 404
            async with session.get(f"{base}/api/v0/projects") as refused:
                assert refused.status == 401
            async with session.get(f"{base}/login?token={token}") as opened:
                assert opened.status == 200  # redirected to the app
                assert "<title>Workspace</title>" in await opened.text()
            async with session.get(f"{base}/api/v0/projects") as listed:
                assert listed.status == 200
                projects = (await listed.json())["projects"]
        assert [project["project_id"] for project in projects] == ["broken", "p1", "p2"]
    finally:
        with contextlib.suppress(ProcessLookupError):
            process.send_signal(signal.SIGTERM)
        status = await asyncio.wait_for(process.wait(), 30)
    assert status == 0
    assert process.stderr is not None
    # Two sites: no warning that the frames may share the page's thread.
    assert "shares the workspace's host" not in (await process.stderr.read()).decode()


def test_serve_sets_up_the_shared_logging(
    state_dir: Path, static_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_up: list[tuple[str, object]] = []
    monkeypatch.setattr(
        cli, "configure_logging", lambda service, **kw: set_up.append((service, kw))
    )

    async def serve(*args: object) -> None:
        return None

    monkeypatch.setattr(cli, "serve", serve)
    args = ["serve", "--state-dir", str(state_dir), "--static", str(static_dir)]
    assert cli.main([*args, "--log-level", "WARNING"]) == 0
    assert set_up == [("workspace", {"level": "WARNING"})]


# Behind a TLS-terminating proxy (docs/WORKSPACE.md, "Behind a reverse proxy").

PUBLIC = ["--public-origin", "https://workspace.research.test"]
PREVIEW_PUBLIC = ["--preview-public-origin", "https://preview.research.test"]
REMOTE = ["--allow-remote", "--listen", "0.0.0.0:8200"]  # never bound here


@pytest.mark.parametrize(
    ("flags", "reason"),
    [
        ([*PUBLIC, *PREVIEW_PUBLIC], "need --allow-remote"),
        (["--trust-proxy-from", "10.42.0.0/16"], "need --allow-remote"),
        ([*REMOTE, *PUBLIC], "given together"),
        ([*REMOTE, *PREVIEW_PUBLIC], "given together"),
        ([*REMOTE, "--public-origin", "http://workspace.research.test", *PREVIEW_PUBLIC],
         "is not an https:// origin"),
        ([*REMOTE, *PUBLIC, "--preview-public-origin", "https://preview.research.test/viewer"],
         "is not an https:// origin"),
        ([*REMOTE, *PUBLIC, "--preview-public-origin", "https://WORKSPACE.research.test:443"],
         "must differ"),
        ([*REMOTE, *PUBLIC, *PREVIEW_PUBLIC, "--preview-name", "preview.research.test"],
         "drop --preview-name"),
        ([*REMOTE, "--trust-proxy-from", "10.42.0.1/16"], "CIDR"),
        ([*REMOTE, "--trust-proxy-from", "0.0.0.0/0"], "every address"),
    ],
)  # fmt: skip
def test_proxy_settings_that_would_weaken_or_confuse_are_refused(
    state_dir: Path,
    static_dir: Path,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    reason: str,
) -> None:
    with pytest.raises(SystemExit) as refused:
        cli.main(["serve", "--state-dir", str(state_dir), "--static", str(static_dir), *flags])
    assert refused.value.code == 2
    assert reason in capsys.readouterr().err


def captured_app(monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, object], list[object]]:
    """Patches ``create_app`` and ``serve``: the app's settings and what serve was given."""
    settings: dict[str, object] = {}
    served: list[object] = []
    create = app.create_app

    def create_app(*args: object, **kwargs: object) -> web.Application:
        settings.update(kwargs)
        return create(*args, **kwargs)  # pyright: ignore[reportArgumentType]

    async def serve(*args: object) -> None:
        served.extend(args)

    monkeypatch.setattr(cli, "create_app", create_app)
    monkeypatch.setattr(cli, "serve", serve)
    return settings, served


def test_without_proxy_settings_the_loopback_server_is_unchanged(
    state_dir: Path, static_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, served = captured_app(monkeypatch)
    assert cli.main(["serve", "--state-dir", str(state_dir), "--static", str(static_dir)]) == 0
    assert settings["exposure"] is None
    assert settings["check_host"] is True
    assert served[4] is None  # no public origins: the listeners' own are announced


def test_proxy_settings_reach_the_app_and_the_announcement(
    state_dir: Path, static_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, served = captured_app(monkeypatch)
    flags = [*REMOTE, *PUBLIC, *PREVIEW_PUBLIC]
    flags += ["--trust-proxy-from", "10.42.0.0/16", "--trust-proxy-from", "fd00::/8"]
    args = ["serve", "--state-dir", str(state_dir), "--static", str(static_dir), *flags]
    assert cli.main(args) == 0
    exposure = settings["exposure"]
    assert isinstance(exposure, Exposure)
    assert exposure.public == PublicOrigin("workspace.research.test")
    assert [str(network) for network in exposure.trusted] == ["10.42.0.0/16", "fd00::/8"]
    assert settings["check_host"] is False
    assert served[4] == (
        PublicOrigin("workspace.research.test"),
        PublicOrigin("preview.research.test"),
    )


JWKS = "http://authentik-server.authentik.svc/application/o/atlas/jwks/"
RS256 = ["--forward-auth-algorithm", "RS256", "--forward-auth-jwks-url", JWKS]
FORWARD = [
    "--forward-auth-issuer",
    "https://auth.research.test/application/o/atlas/",
    "--forward-auth-audience",
    "test-client-id",
    "--forward-auth-user-group",
    "atlas-users",
]


def test_forward_auth_settings_reach_the_app(
    state_dir: Path, static_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, _ = captured_app(monkeypatch)
    flags = [*REMOTE, *PUBLIC, *PREVIEW_PUBLIC, *RS256, *FORWARD]
    flags += ["--forward-auth-admin-group", "admins"]
    args = ["serve", "--state-dir", str(state_dir), "--static", str(static_dir), *flags]
    assert cli.main(args) == 0
    verifier = settings["forward_auth"]
    assert isinstance(verifier, Verifier)
    assert verifier.settings == ForwardAuthSettings(
        algorithm="RS256",
        jwks_url=JWKS,
        issuer=FORWARD[1],
        audience="test-client-id",
        user_group="atlas-users",
        admin_group="admins",
        header="X-authentik-jwt",
    )
    settings.clear()
    assert cli.main(["serve", "--state-dir", str(state_dir), "--static", str(static_dir)]) == 0
    assert settings["forward_auth"] is None


@pytest.mark.parametrize(
    ("flags", "reason"),
    [
        ([*REMOTE, *RS256, *FORWARD], "needs --public-origin"),
        ([*REMOTE, *PUBLIC, *PREVIEW_PUBLIC, *RS256, *FORWARD[:4]], "--forward-auth-user-group"),
        (
            [*REMOTE, *PUBLIC, *PREVIEW_PUBLIC, *FORWARD, "--forward-auth-jwks-url", JWKS],
            "--forward-auth-algorithm",
        ),
        ([*REMOTE, *PUBLIC, *PREVIEW_PUBLIC, "--forward-auth-admin-group", "a"], "needs"),
        (
            [
                *REMOTE,
                *PUBLIC,
                *PREVIEW_PUBLIC,
                *FORWARD,
                *RS256[:2],
                "--forward-auth-jwks-url",
                "ftp://x",
            ],
            "http or https",
        ),
        (
            [*REMOTE, *PUBLIC, *PREVIEW_PUBLIC, *FORWARD, "--forward-auth-algorithm", "HS256"],
            "takes --forward-auth-secret-file only",
        ),
        (
            [*REMOTE, *PUBLIC, *PREVIEW_PUBLIC, *FORWARD, "--forward-auth-algorithm", "none"],
            "invalid choice",
        ),
    ],
    ids=[
        "no-public-origin",
        "incomplete",
        "no-algorithm",
        "admin-group-alone",
        "bad-jwks-url",
        "hs256-without-secret",
        "alg-none",
    ],
)
def test_incomplete_forward_auth_settings_are_refused(
    state_dir: Path,
    static_dir: Path,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    reason: str,
) -> None:
    with pytest.raises(SystemExit) as refused:
        cli.main(["serve", "--state-dir", str(state_dir), "--static", str(static_dir), *flags])
    assert refused.value.code == 2
    assert reason in capsys.readouterr().err


@pytest.mark.asyncio
async def test_behind_a_proxy_the_public_origins_are_announced_and_used(
    state_dir: Path, static_dir: Path
) -> None:
    (static_dir / "viewer").mkdir()
    (static_dir / "viewer" / "index.html").write_text("<!doctype html><title>Viewer</title>")
    process = await asyncio.create_subprocess_exec(
        str(COMMAND),
        *("serve", "--state-dir", str(state_dir), "--static", str(static_dir)),
        *("--listen", "127.0.0.1:0", "--allow-remote", *PUBLIC, *PREVIEW_PUBLIC),
        *("--trust-proxy-from", "127.0.0.0/8"),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert process.stdout is not None
        printed = ""
        while "token=" not in printed:
            line = await asyncio.wait_for(process.stdout.readline(), 30)
            assert line, f"the server stopped; it printed {printed!r}"
            printed += line.decode()
        viewer = re.search(
            r"PDF viewer origin on https://preview\.research\.test/ "
            r"\(served at http://127\.0\.0\.1:(\d+)/\)\n",
            printed,
        )
        workspace = re.search(
            r"Sandbox Science workspace on https://workspace\.research\.test/ "
            r"\(served at (http://127\.0\.0\.1:(\d+))/\)\n",
            printed,
        )
        login = re.search(
            r"\n    https://workspace\.research\.test/login\?token=([A-Za-z0-9_-]{43})\n", printed
        )
        assert viewer is not None, printed
        assert workspace is not None, printed
        assert login is not None, printed
        base, port, token = workspace[1], workspace[2], login[1]
        proxied = {"Host": f"research-workspace:{port}", "X-Forwarded-Proto": "https"}
        proxied["X-Forwarded-Host"] = "workspace.research.test"
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{base}/", headers=proxied) as page:
                policy = page.headers["Content-Security-Policy"]
                assert "frame-src https://preview.research.test" in policy
                assert "img-src 'self' https://preview.research.test" in policy
            async with session.get(f"{base}/", headers={"Host": f"127.0.0.1:{port}"}) as own:
                assert own.status == 403  # only the public host is answered
            async with session.get(
                f"http://127.0.0.1:{viewer[1]}/viewer/", headers={"Host": "preview.research.test"}
            ) as framed:
                assert framed.status == 200
                ancestors = "frame-ancestors https://workspace.research.test"
                assert ancestors in framed.headers["Content-Security-Policy"]
            async with session.get(
                f"{base}/login?token={token}", headers=proxied, allow_redirects=False
            ) as opened:
                assert opened.status == 303
                set_cookie = opened.headers["Set-Cookie"]
            name, _, rest = set_cookie.partition("=")
            assert name == f"__Host-sandbox_science_workspace-{port}"
            assert rest.endswith("; HttpOnly; Path=/; SameSite=Strict; Secure")
            cookie = {"Cookie": f"{name}={rest.partition(';')[0]}"}
            async with session.get(
                f"{base}/api/v0/projects", headers={**proxied, **cookie}
            ) as listed:
                assert listed.status == 200
            async with session.post(
                f"{base}/api/v0/logout",
                headers={**proxied, **cookie, "Origin": "http://workspace.research.test"},
            ) as refused:
                assert refused.status == 403
            async with session.post(
                f"{base}/api/v0/logout",
                headers={**proxied, **cookie, "Origin": "https://workspace.research.test"},
            ) as ended:
                assert ended.status == 204
    finally:
        with contextlib.suppress(ProcessLookupError):
            process.send_signal(signal.SIGTERM)
        status = await asyncio.wait_for(process.wait(), 30)
    assert status == 0


@pytest.mark.asyncio
async def test_with_forward_auth_the_login_url_stays_out_of_the_log(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """D104: the login link is the operator's, an admin; with forward auth it is written
    to a private file for ``login-url``, never to standard output (the Pod's log), and
    rewritten with each new token, since each link works once."""
    token = "test-secret-login-token-not-for-the-log-0123456789"
    login_file = tmp_path / cli.LOGIN_URL_FILE
    login_file.write_text("an old URL\n")
    login_file.chmod(0o644)
    served = web.Application()
    sessions = served[app.SESSIONS] = app.Sessions(token)
    server = asyncio.create_task(cli.serve(served, "127.0.0.1", 0, None, None, login_file))
    for _ in range(200):
        if "token=" in login_file.read_text():
            break
        await asyncio.sleep(0.02)
    assert stat.S_IMODE(login_file.stat().st_mode) == 0o600
    url = login_file.read_text().strip()
    assert re.fullmatch(rf"http://127\.0\.0\.1:\d+/login\?token={token}", url)
    printed = capsys.readouterr()
    assert token not in printed.out + printed.err
    assert "works once" in printed.out
    assert f"login-url --login-url-file {login_file}" in printed.out
    assert cli.main(["login-url", "--state-dir", str(tmp_path)]) == 0
    assert capsys.readouterr().out.strip() == url
    # A login replaces the token: the file, and login-url, name the new one only.
    assert sessions.login(token) is not None
    current = login_file.read_text().strip()
    assert current == url.replace(token, sessions.token)
    assert stat.S_IMODE(login_file.stat().st_mode) == 0o600
    assert cli.main(["login-url", "--state-dir", str(tmp_path)]) == 0
    printed = capsys.readouterr()
    assert printed.out.strip() == current
    assert sessions.token not in printed.err
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(server, 10)
    assert not login_file.exists()  # the token died with the server
    assert cli.main(["login-url", "--state-dir", str(tmp_path)]) == 1
    assert "not running with forward auth" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_without_forward_auth_each_new_login_url_is_printed(
    capsys: pytest.CaptureFixture[str],
) -> None:
    token = "test-secret-login-token-printed-0123456789abcdef"
    served = web.Application()
    sessions = served[app.SESSIONS] = app.Sessions(token)
    server = asyncio.create_task(cli.serve(served, "127.0.0.1", 0))
    printed = ""
    for _ in range(200):
        printed += capsys.readouterr().out
        if "token=" in printed:
            break
        await asyncio.sleep(0.02)
    assert re.search(rf"works once.*\n    http://127\.0\.0\.1:\d+/login\?token={token}\n", printed)
    sessions.rotate()  # as the operator's logout does
    again = capsys.readouterr().out
    assert re.fullmatch(
        rf"The login URL changed; the next one works once:\n"
        rf"    http://127\.0\.0\.1:\d+/login\?token={sessions.token}\n",
        again,
    )
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(server, 10)


def test_forward_auth_passes_the_login_file_to_serve(
    state_dir: Path, static_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, served = captured_app(monkeypatch)
    flags = [*REMOTE, *PUBLIC, *PREVIEW_PUBLIC, *RS256, *FORWARD]
    assert (
        cli.main(["serve", "--state-dir", str(state_dir), "--static", str(static_dir), *flags]) == 0
    )
    assert served[5] == state_dir / cli.LOGIN_URL_FILE
    served.clear()
    assert cli.main(["serve", "--state-dir", str(state_dir), "--static", str(static_dir)]) == 0
    assert served[5] is None  # without forward auth the URL is printed, as before


def test_the_login_url_file_may_be_kept_off_the_state_directory(
    state_dir: Path,
    static_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The bundle's state directory is on the backed-up PVC: the login URL, which logs in
    as the operator, goes to a file on a memory volume instead (``--login-url-file``)."""
    _, served = captured_app(monkeypatch)
    memory = tmp_path / "memory"
    memory.mkdir()
    chosen = memory / "login-url"
    base = ["serve", "--state-dir", str(state_dir), "--static", str(static_dir)]
    flags = [*REMOTE, *PUBLIC, *PREVIEW_PUBLIC, *RS256, *FORWARD]
    assert cli.main([*base, *flags, "--login-url-file", str(chosen)]) == 0
    assert served[5] == chosen
    served.clear()
    absent = tmp_path / "absent" / "login-url"
    assert cli.main([*base, *flags, "--login-url-file", str(absent)]) == 1
    assert f"no directory {absent.parent}" in capsys.readouterr().err
    assert not served
    with pytest.raises(SystemExit):
        cli.main([*base, "--login-url-file", str(chosen)])
    assert "--login-url-file needs forward auth" in capsys.readouterr().err
    chosen.write_text("http://127.0.0.1:1/login?token=test-login-token\n")
    assert cli.main(["login-url", "--login-url-file", str(chosen)]) == 0
    assert capsys.readouterr().out == "http://127.0.0.1:1/login?token=test-login-token\n"
    with pytest.raises(SystemExit):
        cli.main(["login-url", "--state-dir", str(state_dir), "--login-url-file", str(chosen)])
    with pytest.raises(SystemExit):
        cli.main(["login-url"])


SECRET = "test-secret-authentik-client-secret-0123456789abcdefghijklmnop"


def test_hs256_reads_the_secret_file_at_start(
    state_dir: Path, static_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, _ = captured_app(monkeypatch)
    secret = tmp_path / "authentik-client-secret"
    secret.write_text(SECRET + "\n")
    secret.chmod(0o600)
    flags = [*REMOTE, *PUBLIC, *PREVIEW_PUBLIC, *FORWARD]
    flags += ["--forward-auth-algorithm", "HS256", "--forward-auth-secret-file", str(secret)]
    args = ["serve", "--state-dir", str(state_dir), "--static", str(static_dir), *flags]
    assert cli.main(args) == 0
    verifier = settings["forward_auth"]
    assert isinstance(verifier, Verifier)
    assert verifier.settings.algorithm == "HS256"
    assert verifier.secret is not None
    assert verifier.secret.value() == SECRET.encode()
    assert verifier.keys is None  # nothing to fetch


@pytest.mark.parametrize(("mode", "reason"), [(None, "cannot read"), (0o644, "open to others")])
def test_hs256_without_a_private_secret_file_does_not_start(
    state_dir: Path,
    static_dir: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    mode: int | None,
    reason: str,
) -> None:
    secret = tmp_path / "authentik-client-secret"
    if mode is not None:
        secret.write_text(SECRET)
        secret.chmod(mode)
    flags = [*REMOTE, *PUBLIC, *PREVIEW_PUBLIC, *FORWARD]
    flags += ["--forward-auth-algorithm", "HS256", "--forward-auth-secret-file", str(secret)]
    with pytest.raises(SystemExit) as refused:
        cli.main(["serve", "--state-dir", str(state_dir), "--static", str(static_dir), *flags])
    assert refused.value.code == 2
    said = capsys.readouterr()
    assert reason in said.err
    assert SECRET not in said.out + said.err
