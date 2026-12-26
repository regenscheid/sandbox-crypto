# SPDX-License-Identifier: MIT
"""Check a profile image from the inside (docs/IMAGES.md, "Tests").

images/test.sh runs this in the image as uid 1000, with a read-only root filesystem and only the
declared paths writable.

In the research profiles (minimal, crypto-base) it starts the worker's executor the way the
OpenShell backend does (``python -I /sandbox/.sandbox-science/executor.py --stdio --root
/sandbox/project``), asks it for its languages, and runs cells and shell commands through it.
Kernels therefore start through jupyter_client with the executor's environment.

In the orchestrator profile it runs the harness's command by its full path, without the image's
environment variables, as an OpenShell sandbox would: its help, a project record in the
workdir, and a scripted task against a stub of the worker API on loopback.

It prints one JSON object per check (``check``, ``ok``, ``seconds``, ``detail``) and exits 1 if
any failed. It needs only the standard library.

Usage: check_image.py --profile minimal|crypto-base|orchestrator --worker-files DIR
       [--network] [--landlock]
"""

from __future__ import annotations

import argparse
import ctypes
import errno
import hashlib
import http.client
import http.server
import importlib.util
import itertools
import json
import os
import pwd
import queue
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

PROFILES = ("minimal", "crypto-base", "orchestrator")
SERVICES = ("orchestrator",)
"""The platform services' images: no executor or kernels, and a read-only prefix. The MCP
proxy's went with the proxy (D98, 2026-10-26)."""
PREFIX = "/opt/sandbox-science"
FROZEN = Path("/opt/sandbox-science-frozen")
"""The research images' frozen trees, which the base links to (common/prefix_layout.py)."""
BASE = Path("/opt/sandbox-science-base")
"""The research images' read-only environment, under the workspace's layer, which ``PREFIX``
links to (docs/IMAGES.md, "The environment outside the workspace")."""
LAYER = Path("/sandbox/.sandbox-science-prefix")
MAX_LAYER_ENTRIES = 5000
"""Entries the image may seed into each workspace: the layer, not the environment."""
EXECUTOR_DIR = Path("/sandbox/.sandbox-science")
WORKER_FILES = (
    "executor.py",
    "executor_lifecycle.py",
    "executor_admission.py",
    "binding_inventory.py",
    "provisioning.py",
    "pdfhelper.py",
    "daemon.py",
    "request_frames.py",
    "capture.py",
    "sandbox_confine.py",
    "sandbox_files.py",
    "sandbox_processes.py",
    "sandbox_search.py",
    "sandbox_setup.py",
    "workspace_prefix.py",
)
"""The worker's files that run inside a sandbox (packages/worker/src/sandbox_science/worker)."""
PROJECT = Path("/sandbox/project")
SHIM_DIR = "/usr/local/lib/sandbox-science/shim"
SESSION = "image-check"
WORKSPACE = PROJECT / "sessions" / SESSION
LANGUAGES = {"minimal": ["python"], "crypto-base": ["python", "sage"]}
FEATURES = {"minimal": ["jobs"], "crypto-base": ["jobs", "pdf"]}
"""What the executor offers beyond kernels: ``jobs``, background shell jobs, everywhere, and
``pdf`` where the PDF helper finds pdf_oxide."""
MARKER = "Sandbox Science image check"
CPU_MAX = "/sys/fs/cgroup/cpu.max"
"""The cgroup v2 CPU limit, which joblib's loky reads to size its pool."""

HARNESS = f"{PREFIX}/bin/sandbox-science-harness"
HARNESS_PACKAGES = (
    "sandbox-science-contracts",
    "sandbox-science-policy",
    "sandbox-science-orchestrator",
)
HARNESS_DISTS = (*HARNESS_PACKAGES, "aiohttp", "pydantic", "pydantic-core")
HARNESS_MODULES = (
    "sandbox_science.orchestrator.cli",
    "sandbox_science.contracts",
    "aiohttp",
    "pydantic",
    "pydantic_core",
)
HARNESS_DIR = Path("/sandbox/harness")
"""Where the orchestrator checks keep the harness's files: in the workdir, as a deployment would."""
SERVICE_ENV = {"HOME": "/sandbox", "PATH": "/usr/local/bin:/usr/bin:/bin"}
"""The services' environment in the checks: a home and a system ``PATH``, not the image's
variables, which OpenShell's VM driver does not apply."""
KERNEL_PACKAGES = ("ipykernel", "jupyter_client", "zmq")
TEST_TOKEN = "test-secret-image-check"  # noqa: S105 - synthetic, for the stub worker

SERVICE_PACKAGES = {"orchestrator": HARNESS_PACKAGES}
"""The repository's packages each service image installs from wheels."""
PACKAGE_LICENSES = {
    "sandbox-science-contracts": "MIT",
    "sandbox-science-orchestrator": "MIT AND Apache-2.0",
    "sandbox-science-policy": "MIT",
}
"""Each of those packages' license, as its ``pyproject.toml`` declares it (a recipe test keeps
them in step): the orchestrator's holds Apache-2.0 code since b426d7df."""
Message = dict[str, Any]


class CheckError(Exception):
    """A check's expectation did not hold."""


def _differing(found: Mapping[str, object], wanted: Mapping[str, object]) -> list[str]:
    """The names the two differ on, at most eight, for a check's message."""
    names = sorted(name for name in {*found, *wanted} if found.get(name) != wanted.get(name))
    return [f"{name} {found.get(name)} not {wanted.get(name)}" for name in names[:8]]


def expect(condition: bool, message: str) -> None:
    if not condition:
        raise CheckError(message)


PROTOCOL_PROBE = (
    "from sandbox_science.contracts.worker import PROTOCOL_HEADER, PROTOCOL_VERSION; "
    "print(PROTOCOL_HEADER, PROTOCOL_VERSION)"
)
"""Prints the header and version of the worker protocol the image's harness speaks."""


def stub_worker(protocol: tuple[str, int], requests: list[str]) -> http.server.ThreadingHTTPServer:
    """A stub of the worker API on loopback, serving in a thread: ``GET /v1/capabilities``
    with ``TEST_TOKEN`` and nothing else, every response carrying ``protocol``, the worker
    protocol's header and version, as the harness refuses a worker without them. Each
    request's path goes into ``requests``."""
    header, version = protocol
    capabilities = json.dumps(
        {
            "protocol": version,
            "languages": ["python"],
            "location": {"pool_id": SESSION, "backend": "local", "hostname": "stub-worker"},
        }
    ).encode()

    class StubWorker(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append(self.path)
            authorized = self.headers.get("Authorization") == f"Bearer {TEST_TOKEN}"
            found = urlsplit(self.path).path == "/v1/capabilities"
            status = 200 if authorized and found else 404 if authorized else 401
            body = capabilities if status == 200 else b"{}"
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header(header, str(version))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            """Keep this script's output to its JSON lines."""

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StubWorker)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def harness_run_args(worker: str, directory: Path, transcript: Path) -> list[str]:
    """``sandbox-science-harness run``'s arguments for a scripted task against ``worker``,
    with its token and script written in ``directory``."""
    token, script = directory / "worker.token", directory / "script.json"
    token.write_text(TEST_TOKEN + "\n")
    script.write_text(json.dumps([{"text": MARKER}]))
    return [
        *("--worker", worker, "--token-file", str(token)),
        *("--project", SESSION, "--session", SESSION, "--environment", SESSION),
        *("--script", str(script), "--allow-unisolated"),
        *("--transcript", str(transcript)),
        "Answer with the marker.",
    ]


class Executor:
    """The worker's executor over stdin and stdout, one request at a time."""

    def __init__(
        self, script: Path, root: Path, log: Path, env: dict[str, str] | None = None
    ) -> None:
        self.log = log
        self.process = subprocess.Popen(  # noqa: S603 - as the OpenShell backend starts it
            [sys.executable, "-I", str(script), "--stdio", "--root", str(root)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=log.open("wb"),
            env=env,
        )
        self.messages: queue.Queue[Message] = queue.Queue()
        self.ids = itertools.count(1)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for line in self.process.stdout or ():
            self.messages.put(json.loads(line))
        self.messages.put({"type": "closed"})

    def _wait(self, wanted: Callable[[Message], bool], timeout: float) -> Message:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CheckError(f"no answer from the executor within {timeout:g} s")
            try:
                message = self.messages.get(timeout=remaining)
            except queue.Empty:
                continue
            if message.get("type") == "closed":
                raise CheckError(f"the executor exited: {self.stderr_tail()}")
            if wanted(message):
                return message

    def request(self, op: str, wait: float = 30, **fields: Any) -> Message:
        """Send ``op`` with ``fields``, as the executor reads them, and wait ``wait`` seconds
        at most for its reply; a ``timeout`` among the fields is the execution's own."""
        ident = next(self.ids)
        stdin = self.process.stdin
        if stdin is None:
            raise CheckError("the executor has no stdin")
        stdin.write((json.dumps({"id": ident, "op": op, **fields}) + "\n").encode())
        stdin.flush()
        reply = self._wait(lambda m: m.get("type") == "reply" and m.get("id") == ident, wait)
        expect(bool(reply.get("ok")), f"{op} refused: {reply.get('error')}")
        return reply

    def open(self) -> Message:
        """Its ``hello``, once package admission is open: the executor starts with it held
        and runs nothing until the worker opens it, as the worker's first sync of an
        environment does (generation 0, ``ready``)."""
        reply = self.request("hello", wait=60)
        self.request(
            "package_gate",
            incarnation=reply.get("package_gate"),
            generation=0,
            mode="ready",
            operation="",
            revision=None,
        )
        return reply

    def run(self, op: str, limit: float, **fields: Any) -> Message:
        """Run a shell command or cell; return its result after checking that it succeeded."""
        execution = f"check-{next(self.ids)}"
        self.request(op, execution=execution, session=SESSION, timeout=limit, **fields)
        end = self._wait(
            lambda m: m.get("execution") == execution and m.get("event") == "end", limit + 150
        )
        result: Message = end.get("result", {})
        if end.get("state") != "succeeded":
            error = result.get("error") or {}
            output = result.get("stdout", {}).get("text", "") + result.get("stderr", {}).get(
                "text", ""
            )
            traceback = "\n".join(error.get("traceback", [])[-5:])
            state, message = end.get("state"), error.get("message")
            raise CheckError(f"{op} ended {state}: {message}\n{traceback}\n{output[-1500:]}")
        return result

    def shell(self, script: str, limit: float = 120) -> str:
        result = self.run("shell", limit, script=script)
        return str(result.get("stdout", {}).get("text", ""))

    def pdf(self, operation: str, path: str, **fields: Any) -> Message:
        """A PDF operation, as the worker sends a ``PdfRequest``; the helper's JSON."""
        result = self.run("pdf", 120, operation=operation, path=path, **fields)
        return json.loads(str(result.get("stdout", {}).get("text", "")))

    def cell(self, code: str, language: str = "python", limit: float = 120) -> tuple[str, str]:
        """Run a cell; return its standard output and the text of its result, if any."""
        result = self.run("cell", limit, code=code, language=language)
        texts = [
            str(output.get("data", {}).get("text/plain", ""))
            for output in result.get("outputs", [])
            if output.get("type") == "result"
        ]
        return str(result.get("stdout", {}).get("text", "")), "\n".join(texts)

    def stderr_tail(self) -> str:
        try:
            return self.log.read_text(errors="replace")[-1500:]
        except OSError:
            return ""

    def close(self) -> None:
        if self.process.stdin is not None:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.process.kill()


class Checks:
    def __init__(self, profile: str, worker_files: Path, network: bool, landlock: bool) -> None:
        self.profile = profile
        self.network = network
        self.under_landlock = landlock
        self.worker_files = worker_files
        self.client: Executor | None = None
        self.failed = 0

    @property
    def crypto(self) -> bool:
        return self.profile == "crypto-base"

    @property
    def orchestrator(self) -> bool:
        return self.profile == "orchestrator"

    @property
    def service(self) -> bool:
        return self.profile in SERVICES

    def check(self, name: str, function: Callable[[], str]) -> None:
        started = time.monotonic()
        try:
            detail, ok = function(), True
        except Exception as error:  # every check reports, whatever went wrong
            detail, ok = f"{type(error).__name__}: {error}", False
            self.failed += 1
        line = {"check": name, "ok": ok, "seconds": round(time.monotonic() - started, 2)}
        print(json.dumps({**line, "detail": detail}), flush=True)

    # The sandbox as the executor sees it.

    def scheduler_shim(self) -> str:
        revision = hashlib.sha256((self.worker_files / "sched_self.c").read_bytes()).hexdigest()
        path = Path(SHIM_DIR) / revision / "libsandbox-science-sched.so"
        shim = ctypes.CDLL(str(path))
        source = shim.sandbox_science_sched_source_sha256
        source.restype = ctypes.c_char_p
        expect(source() == revision.encode(), "scheduler shim source revision differs")
        libc = ctypes.CDLL(None)
        libc.pthread_self.restype = ctypes.c_ulong
        thread = libc.pthread_self()
        policy, priority = ctypes.c_int(), ctypes.c_int()
        libc.pthread_getschedparam.argtypes = (
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
        )
        expect(
            libc.pthread_getschedparam(thread, ctypes.byref(policy), ctypes.byref(priority)) == 0,
            "cannot read the calling thread's scheduler",
        )
        shim.pthread_setschedparam.argtypes = (
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_int),
        )
        expect(
            shim.pthread_setschedparam(thread, policy, ctypes.byref(priority)) == 0,
            "scheduler shim refused the calling thread",
        )
        expect(
            shim.pthread_setschedparam(thread + 1, policy, ctypes.byref(priority)) == errno.EPERM,
            "scheduler shim admitted another thread",
        )
        return f"native scheduler shim, source {revision}"

    def signal_shim_path(self) -> Path:
        revision = hashlib.sha256((self.worker_files / "signal_self.c").read_bytes()).hexdigest()
        return Path(SHIM_DIR) / revision / "libsandbox-science-signal.so"

    def signal_shim(self) -> str:
        """The library a delegated run's processes preload for ``kill`` (DA-20): its
        source revision, and a signal through it to a child of this process."""
        path = self.signal_shim_path()
        revision = path.parent.name
        shim = ctypes.CDLL(str(path), use_errno=True)
        source = shim.sandbox_science_signal_source_sha256
        source.restype = ctypes.c_char_p
        expect(source() == revision.encode(), "signal shim source revision differs")
        child = subprocess.Popen(["sleep", "30"])  # noqa: S607 - the image's own sleep
        expect(shim.kill(child.pid, signal.SIGTERM) == 0, "signal shim's kill failed")
        expect(child.wait(10) == -signal.SIGTERM, "the child did not get SIGTERM")
        return f"native signal shim, source {revision}"

    def identity(self) -> str:
        entry = pwd.getpwuid(os.getuid())
        expect((os.getuid(), os.getgid()) == (1000, 1000), f"uid {os.getuid()}, gid {os.getgid()}")
        expect(entry.pw_name == "sandbox", f"uid 1000 is {entry.pw_name!r}, not 'sandbox'")
        expect(entry.pw_dir == "/sandbox", f"the sandbox account's home is {entry.pw_dir}")
        expect(os.environ.get("HOME") == "/sandbox", f"HOME is {os.environ.get('HOME')}")
        # Git finds no bare repository by itself, such as one a skill pack is shaped as.
        system = os.environ.get("GIT_CONFIG_SYSTEM")
        expect(system == "/etc/gitconfig", f"GIT_CONFIG_SYSTEM is {system}")
        config = Path("/etc/gitconfig").read_text()
        expect("bareRepository = explicit" in config, "git's safe.bareRepository is not explicit")
        return f"uid=1000({entry.pw_name}) gid=1000 home={entry.pw_dir}"

    def filesystem(self) -> str:
        def writable(directory: str) -> bool:
            path = Path(directory) / f".image-check-{os.getpid()}"
            try:
                path.write_text("x")
            except OSError:
                return False
            path.unlink()
            return True

        refused = ["/", "/usr/local", "/etc", "/opt", "/var/tmp", "/usr/share/sandbox-science"]  # noqa: S108
        allowed = ["/sandbox", "/tmp"]  # noqa: S108 - writable paths under test
        if self.service:
            # The services install nothing at runtime: their prefix is only read.
            refused.append(PREFIX)
            records = sorted(Path(PREFIX, "conda-meta").glob("*.json"))
            expect(bool(records), f"nothing readable in {PREFIX}/conda-meta")
            json.loads(records[0].read_text())
        else:
            # Runtime installs go into the workspace's layer, which the prefix links to (D48);
            # multiprocessing needs /dev/shm. The base and the frozen trees are the image's,
            # read-only (an image without them has none to write).
            allowed += ["/dev/shm", PREFIX]  # noqa: S108
            refused += [str(BASE), f"{BASE}/bin", f"{BASE}/conda-meta", str(FROZEN)]
        wrongly = [path for path in refused if writable(path)]
        missing = [path for path in allowed if not writable(path)]
        expect(not wrongly, f"writable but should not be: {wrongly}")
        expect(not missing, f"not writable: {missing}")
        detail = f"writable: {', '.join(allowed)}; read-only: {', '.join(refused)}"
        return detail + (f"; {PREFIX} readable" if self.service else "")

    def layer(self) -> str:
        """The workspace holds only the layer over the read-only base: few entries, the
        base's records without their files, and an interpreter whose prefix is the layer."""
        entries = sum(len(dirs) + len(names) for _, dirs, names in os.walk(LAYER))
        expect(entries <= MAX_LAYER_ENTRIES, f"{entries} entries in {LAYER}")
        expect(Path(PREFIX).resolve() == LAYER, f"{PREFIX} -> {Path(PREFIX).resolve()}")
        marker = json.loads((LAYER / ".sandbox-science-layer").read_text())
        expect(
            (marker["version"], marker["base"]) == (1, str(BASE))
            and re.fullmatch(r"[0-9a-f]{64}", marker["identity"]) is not None,
            f"marker {marker}",
        )
        records = sorted(path.name for path in (BASE / "conda-meta").glob("*.json"))
        slim = sorted(path.name for path in (LAYER / "conda-meta").glob("*.json"))
        expect(records == slim and bool(records), "the layer's records differ from the base's")
        # A base record in the layer owns only the layer's own entries: programs, whose
        # scripts are copies, and shared libraries.
        for name in slim:
            for relative in json.loads((LAYER / "conda-meta" / name).read_text())["files"]:
                path = LAYER / relative
                expect(relative.split("/")[0] in ("bin", "lib"), f"{name} owns {relative}")
                expect(path.is_symlink() or path.is_file(), f"{name}'s {relative} is missing")
                if not path.is_symlink():
                    expect(path.read_bytes()[:2] == b"#!", f"{relative} is copied, not a script")
        code = "import sys; print(sys.prefix, sys.base_prefix)"
        found = subprocess.run(  # noqa: S603 - the image's interpreter, fixed arguments
            [f"{PREFIX}/bin/python", "-I", "-c", code], capture_output=True, text=True, check=True
        ).stdout.split()
        expect(Path(found[0]).resolve() == LAYER and found[1] == str(BASE), f"prefixes {found}")
        size = sum(
            (Path(directory) / name).lstat().st_size
            for directory, _, names in os.walk(LAYER)
            for name in names
        )
        return f"{entries} entries ({size} bytes) in {LAYER}, over {len(records)} base packages"

    def layer_moves(self) -> str:
        """A rebuilt image under a kept workspace: given an older base's marker, a copy of a
        base record with an older version, a record and program of a package that base had,
        a changed script copy, a file of the layer's own no record claims and a lost library
        link, the executor's start moves the layer onto this image's base, and the start after
        it moves nothing (docs/IMAGES.md, "A new base under a kept layer")."""
        marker = LAYER / ".sandbox-science-layer"
        written = marker.read_bytes()
        fields = json.loads(written)
        identity, revision = fields["identity"], fields["revision"]
        copies = {
            path: json.loads(path.read_text()) for path in (LAYER / "conda-meta").glob("*.json")
        }
        stale, record = next(
            (path, found)
            for path, found in sorted(copies.items())
            if any(name.startswith("lib/") for name in found.get("files", []))
        )
        held = stale.read_bytes()
        link = next(name for name in record["files"] if name.startswith("lib/"))
        scripts = [
            path
            for path in sorted((LAYER / "bin").iterdir())
            if path.is_file() and not path.is_symlink() and path.read_bytes()[:2] == b"#!"
        ]
        claimed = {name for found in copies.values() for name in found.get("files", [])}
        script = next(path for path in scripts if f"bin/{path.name}" in claimed)
        copied = script.read_bytes()
        # A file of the layer's own that no record of the layer claims: the researcher's own
        # program, and the layer's copy of a script only a base distribution's RECORD names
        # (g6k's, in crypto-base). minimal has no such name.
        mine = next(
            (
                path
                for path in scripts
                if f"bin/{path.name}" not in claimed and (BASE / "bin" / path.name).is_file()
            ),
            None,
        )
        change = b"# the researcher's own change\n"
        patched = b"" if mine is None else mine.read_bytes() + change
        if mine is not None:
            mine.write_bytes(patched)
        gone = LAYER / "conda-meta" / "sandbox-science-gone-1.0-0.json"
        program = LAYER / "bin" / "sandbox-science-gone"
        # An older base under the layer, as a rebuilt image leaves it.
        marker.write_text(json.dumps({**fields, "identity": hashlib.sha256(b"older").hexdigest()}))
        stale.write_text(json.dumps({**record, "version": "0.0.0"}))
        gone.write_text(
            json.dumps(
                {
                    "name": "sandbox-science-gone",
                    "version": "1.0",
                    "build": "0",
                    "files": [f"bin/{program.name}"],
                    "sandbox_science": "base",
                }
            )
        )
        program.write_text("#!/bin/sh\necho a program of the older base\n")
        script.write_bytes(copied + b"# the older base's copy\n")
        (LAYER / link).unlink()

        def restore() -> None:
            """Put back what this check forged, whatever the start did: the twenty-odd checks
            after this one run on this layer. A move that failed part way has given the layer's
            copies of base records ``COPY_TIME`` and rewritten ``conda-meta/pinned``; those are
            the move's own writes, not this check's, and stay as it left them."""
            marker.write_bytes(written)
            stale.write_bytes(held)
            script.write_bytes(copied)
            if mine is not None:
                mine.write_bytes(patched.removesuffix(change))
            for path in (gone, program):
                if os.path.lexists(path):
                    path.unlink()
            if not os.path.lexists(LAYER / link):
                (LAYER / link).symlink_to(BASE / link)

        try:
            moved, first = self.start_moved()
            expect(isinstance(moved, dict), f"no report of the move: {moved}")
            told = moved if isinstance(moved, dict) else {}
            halves = told.get("before")
            expect("error" not in told, f"the move failed: {told.get('error')}")
            expect(
                isinstance(halves, list) and all(re.fullmatch(r"[0-9a-f]{16}", h) for h in halves),
                f"the move reports {told}",
            )
            # The base it reports having moved onto is this image's, which is what lets the
            # worker account for the layer's half (prefix_continuity.base_changed).
            expect(told.get("base") == identity, f"the move reports the base {told.get('base')}")
            if mine is not None:
                expect(mine.read_bytes() == patched, f"{mine} is not the layer's own file")
                expect(
                    any(f"bin/{mine.name}," in str(note) for note in told.get("notes", [])),
                    f"the move's notes do not name bin/{mine.name}: {told.get('notes')}",
                )
            found = json.loads(marker.read_text())
            expect(
                (found["identity"], found["base"]) == (identity, fields["base"]),
                f"the marker names {found}",
            )
            expect(found["revision"] == revision, f"the marker's revision is {found['revision']}")
            expect(json.loads(stale.read_text()) == record, f"{stale} is not the base's record")
            expect(not gone.exists() and not os.path.lexists(program), "the dropped package stayed")
            expect(script.read_bytes() == copied, f"{script} is not the base's script")
            expect(
                os.path.islink(LAYER / link) and os.readlink(LAYER / link) == str(BASE / link),
                f"{LAYER / link} is not a link to the base's",
            )
            expect((Path(f"{LAYER}.lock")).is_file(), f"no lock file beside {LAYER}")
            # The records are the base's again, so the lockfile is the packages there are.
            versions = {
                below["name"]: (below["version"], below["build"])
                for path in (BASE / "conda-meta").glob("*.json")
                for below in [json.loads(path.read_text())]
            }
            listed = {
                str(package["name"]): (str(package["version"]), str(package["build"]))
                for package in first["lockfile"]["conda"]
            }
            expect(
                listed == versions,
                f"the lockfile differs from the base: {_differing(listed, versions)}",
            )
            again, second = self.start_moved()
            expect(again == moved, f"a second start reports {again}")
            expect(
                second["hello"]["environment"] == first["hello"]["environment"],
                "a second start changed the packages",
            )
            expect(json.loads(marker.read_text()) == found, "a second start changed the marker")
        except BaseException:  # not a CheckError alone: a start can fail in any way
            restore()
            raise
        if mine is not None:  # leave the layer as the image wrote it
            mine.write_bytes(patched.removesuffix(change))
        own = "no file of the layer's own" if mine is None else f"the layer's own {mine.name}"
        return (
            f"the layer moved back onto {identity[:12]} over {len(copies)} base packages, from"
            f" {halves}; its records, scripts and links are the base's, {own} stayed, and a"
            " second start moved nothing"
        )

    def start_moved(self) -> tuple[object, Message]:
        """Start an executor of its own, as a restart does, and close it again: its report of
        the layer's move, its hello and its lockfile."""
        EXECUTOR_DIR.mkdir(parents=True, exist_ok=True)
        for name in WORKER_FILES:
            shutil.copyfile(self.worker_files / name, EXECUTOR_DIR / name)
        PROJECT.mkdir(parents=True, exist_ok=True)
        client = Executor(EXECUTOR_DIR / "executor.py", PROJECT, Path("/tmp/executor.log"))  # noqa: S108
        try:
            hello = client.open()
            lockfile = client.request("lockfile", wait=120)
        finally:
            client.close()
        return hello.get("layer_rebase"), {"hello": hello, "lockfile": lockfile["lockfile"]}

    def landlock(self) -> str:
        """The ruleset is in effect: a system file outside OpenShell's baseline is unreadable."""
        try:
            Path("/var/lib/dpkg/status").read_bytes()
        except PermissionError:
            return "/var/lib/dpkg/status is refused, as in an OpenShell sandbox"
        raise CheckError("/var/lib/dpkg/status is readable: no Landlock ruleset applies")

    def record(self) -> str:
        record = json.loads(Path("/usr/share/sandbox-science/image.json").read_text())
        expect(record["profile"] == self.profile, f"the record names {record['profile']}")
        # OpenShell would use a policy baked into the image when given none; the worker gives one.
        expect(not Path("/etc/openshell").exists(), "the image carries /etc/openshell")
        counts = {kind: len(items) for kind, items in record["packages"].items()}
        if self.service:
            pip = {item["name"]: item for item in record["packages"]["pip"]}
            for name in SERVICE_PACKAGES[self.profile]:
                expect(name in pip, f"the record lists no {name}")
                wanted = PACKAGE_LICENSES[name]
                expect(pip[name]["license"] == wanted, f"{name} is {pip[name]['license']}")
        return f"revision {record['revision']}; packages {counts}; no image policy"

    # The executor and its kernels.

    def executor(self) -> str:
        # The worker uploads its in-sandbox files here, beside each other.
        EXECUTOR_DIR.mkdir(parents=True, exist_ok=True)
        for name in WORKER_FILES:
            shutil.copyfile(self.worker_files / name, EXECUTOR_DIR / name)
        script = EXECUTOR_DIR / "executor.py"
        env = {**os.environ, "SANDBOX_SCIENCE_SIGNAL_SHIM": str(self.signal_shim_path())}
        self.client = Executor(script, PROJECT, Path("/tmp/executor.log"), env)  # noqa: S108
        reply = self.client.open()
        languages, features = reply.get("languages"), reply.get("features")
        expect(languages == LANGUAGES[self.profile], f"languages {languages}")
        expect(features == FEATURES[self.profile], f"features {features}")
        location = reply.get("location", {})
        expect(location.get("uid") == 1000, f"executor uid {location.get('uid')}")
        return f"languages {languages}; features {features}; python {location.get('python')}"

    def ex(self) -> Executor:
        if self.client is None:
            raise CheckError("the executor did not start")
        return self.client

    def python_kernel(self) -> str:
        stdout, result = self.ex().cell("import sys\nprint(sys.executable)\n6 * 7")
        expect(result == "42", f"result {result!r}")
        expect(
            Path(stdout.strip()).resolve() == (Path(PREFIX) / "bin/python").resolve(),
            f"kernel interpreter {stdout.strip()}",
        )
        return f"6 * 7 = {result} in {stdout.strip()}"

    def tools_on_path(self) -> str:
        tools = ["python", "pip", "micromamba"]
        if self.crypto:
            tools += ["sage", "gp", "gap", "Singular", "gcc", "g++", "make", "latexmk", "pdflatex"]
            tools += ["pdftotext", "qpdf", "git"]
        # The package-command wrappers' directory comes first on PATH, where python is a
        # stand-in that runs the prefix's own (provisioning.py, _mirror): it is the prefix's
        # Python that runs, not a path, that is checked.
        out = self.ex().shell(
            f'for t in {" ".join(tools)}; do echo "$t $(command -v $t)"; done; '
            "echo \"prefix $(python -c 'import sys; print(sys.prefix)')\""
        )
        found = dict(line.split(" ", 1) for line in out.splitlines() if " " in line)
        missing = [tool for tool in tools if not found.get(tool, "").strip()]
        expect(not missing, f"not on PATH: {missing}")
        prefix = found.get("prefix", "").strip()
        expect(
            Path(prefix).resolve() == Path(PREFIX).resolve(),
            f"python ({found['python'].strip()}) runs in {prefix}",
        )
        return ", ".join(f"{tool}={found[tool].strip()}" for tool in tools[:4]) + ", ..."

    def multiprocessing(self) -> str:
        code = (
            "import multiprocessing as mp, concurrent.futures as cf\n"
            "lock = mp.Lock()\n"
            "with lock:\n"
            "    pass\n"
            "with mp.Pool(2) as pool:\n"
            "    a = pool.map(abs, [-1, -2, -3])\n"
            "with cf.ProcessPoolExecutor(2) as ex:\n"
            "    b = list(ex.map(abs, [-4, -5]))\n"
            "print(a, b, mp.get_start_method())"
        )
        stdout, _ = self.ex().cell(code)
        expect(stdout.startswith("[1, 2, 3] [4, 5]"), f"output {stdout!r}")
        return f"Lock, Pool and ProcessPoolExecutor: {stdout.strip()}"

    def cgroup_cpu(self) -> str:
        """A kernel reads the sandbox's cgroup CPU limit the way joblib's loky does: where
        ``/sys/fs/cgroup/cpu.max`` exists it opens it, and Landlock must let it, since loky
        does not catch the refusal (``KERNEL_INTERFACES_READ_ONLY`` in the policy compiler).
        The file exists in a cgroup namespace on a cgroup v2 host, which test.sh asks Docker
        for; without one there is nothing to read, and the check says it proved nothing."""
        code = (
            "import os\n"
            f"path = {CPU_MAX!r}\n"
            "if os.path.exists(path):\n"
            "    with open(path) as fh:\n"
            "        print('read', *fh.read().split())\n"
            "else:\n"
            "    print('absent')\n"
        )
        stdout, _ = self.ex().cell(code)
        words = stdout.split()
        if words == ["absent"]:
            return f"{CPU_MAX} is absent here (no cgroup v2 namespace): this proves nothing"
        expect(len(words) == 3 and words[0] == "read", f"output {stdout!r}")
        return f"{CPU_MAX} reads {words[1]} {words[2]}"

    def joblib_loky(self) -> str:
        """joblib's ``Parallel`` with its default backend, loky, and loky's ``cpu_count()``,
        which reads the cgroup's CPU limit. joblib is in neither image, so it is installed
        into the layer at runtime, as research code would."""
        self.ex().shell("python -m pip install -q --no-cache-dir joblib >/dev/null", limit=600)
        code = (
            "import os, joblib\n"
            "from joblib import Parallel, delayed\n"
            "from joblib.externals.loky import cpu_count\n"
            "count = cpu_count()\n"
            "out = Parallel(n_jobs=2)(delayed(abs)(-i) for i in range(4))\n"
            "print(joblib.__version__, count, os.cpu_count(), *out)\n"
        )
        stdout, _ = self.ex().cell(code)
        words = stdout.split()
        expect(len(words) == 7 and words[3:] == ["0", "1", "2", "3"], f"output {stdout!r}")
        version, count, total = words[0], int(words[1]), int(words[2])
        expect(1 <= count <= total, f"loky counts {count} of {total} CPUs")
        exists = Path(CPU_MAX).exists()
        where = f"with {CPU_MAX}" if exists else f"without {CPU_MAX}, which proves less"
        return f"joblib {version}: Parallel through loky, cpu_count() {count} of {total}, {where}"

    def held_run(self) -> str:
        """A delegated run's shell and cells, held to its write area (DA-20), inside the
        sandbox's own ruleset: they start in the area and write there and in $TMPDIR, never
        an input or the prefix; a Python pool still works, and in crypto-base Sage with its
        pexpect interfaces."""
        area = "work/dlg-image-check"
        held = {"write_area": area}
        data = WORKSPACE / "inputs/data.csv"
        data.parent.mkdir(parents=True, exist_ok=True)
        data.write_text("kept\n")
        script = (
            'pwd; echo ok > notes.md; echo t > "$TMPDIR/t"; '
            f"(echo no > {data}) 2>/dev/null || echo refused-input; "
            f"touch {LAYER}/held 2>/dev/null || echo refused-prefix; "
            "sleep 30 & kill $!; wait $!; echo own-$?; "
            "timeout 1 sleep 10; echo timeout-$?; "
            "kill -0 $PPID 2>/dev/null || echo refused-signal"
        )
        result = self.ex().run("shell", 120, script=script, **held)
        out = str(result.get("stdout", {}).get("text", "")).split()
        expected = [
            str(WORKSPACE / area), "refused-input", "refused-prefix", "own-143", "timeout-124",
            "refused-signal",
        ]  # fmt: skip
        expect(out == expected, f"shell {out}")
        code = (
            "import multiprocessing as mp, os\n"
            "with mp.Pool(2) as pool:\n"
            "    print(pool.map(abs, [-1, -2]), os.getcwd())\n"
            "try:\n"
            f"    open({str(data)!r}, 'w')\n"
            "except OSError as error:\n"
            "    print('refused', error.errno)\n"
        )
        result = self.ex().run("cell", 120, code=code, language="python", run="held", **held)
        lines = str(result.get("stdout", {}).get("text", "")).splitlines()
        expect(lines == [f"[1, 2] {WORKSPACE / area}", "refused 13"], f"python {lines}")
        detail = (
            "shell and a Python pool held: area written, input and prefix refused, "
            "own processes signalled, the executor not"
        )
        if self.crypto:
            code = "print(gp('2 + 2'), singular('3 * 7'), libgap.SymmetricGroup(5).Size())"
            result = self.ex().run("cell", 300, code=code, language="sage", run="held", **held)
            stdout = str(result.get("stdout", {}).get("text", ""))
            expect(stdout.split() == ["4", "21", "120"], f"sage {stdout!r}")
            detail += "; Sage's gp and Singular through pexpect"
        expect(data.read_text() == "kept\n", "the input changed")
        return detail

    # crypto-base.

    def sage_kernel(self) -> str:
        code = (
            "F = GF(17); a = F(3)\n"
            "print(a^16, F.multiplicative_generator(), F(5)/F(3), F.order())\n"
            "(2^10, 1/3 + 1/6)"
        )
        stdout, result = self.ex().cell(code, language="sage")
        expect(stdout.split() == ["1", "3", "13", "17"], f"output {stdout!r}")
        expect(result == "(1024, 1/2)", f"result {result!r}")
        return f"GF(17): {stdout.strip()}; (2^10, 1/3 + 1/6) = {result}"

    def sage_interfaces(self) -> str:
        code = "print(gp('2 + 2'), libgap.SymmetricGroup(5).Size(), singular('3 * 7'))"
        stdout, _ = self.ex().cell(code, language="sage")
        expect(stdout.split() == ["4", "120", "21"], f"output {stdout!r}")
        return f"gp and Singular through pexpect, libgap: {stdout.strip()}"

    def frozen_trees(self) -> str:
        """GAP's, Giac's, Maxima's and the compilers' trees are the image's read-only copies,
        each behind the exact link the image left in the prefix, pinned, and in use: Sage's
        interfaces run them, and the compilers build a program against the prefix's shared
        libraries."""
        manifest = json.loads((FROZEN / "manifest.json").read_text())
        prefix = BASE
        for tree in manifest["trees"]:
            link = prefix / tree
            expect(link.is_symlink(), f"{link} is not a link")
            expect(os.readlink(link) == str(FROZEN / tree), f"{link} -> {os.readlink(link)}")
            expect(not os.access(FROZEN / tree, os.W_OK), f"{FROZEN / tree} is writable")
        pinned = (prefix / "conda-meta" / "pinned").read_text().splitlines()
        layer = (LAYER / "conda-meta" / "pinned").read_text().splitlines()
        expect(
            layer[:-1] == pinned and layer[-1].startswith("python=="),
            "the layer's pins are not the base's and Python's",
        )
        for package in manifest["packages"]:
            line = f"{package['name']}=={package['version']}={package['build']}"
            expect(line in pinned, f"{package['name']} is not pinned")
        code = "print(gap.eval('Factorial(10)'), maxima('2+2'), giac('3+3'))"
        stdout, _ = self.ex().cell(code, language="sage")
        expect(stdout.split() == ["3628800", "4", "6"], f"output {stdout!r}")
        program = (
            "#include <pari/pari.h>\n#include <gmp.h>\nint main(void) { pari_init(1000000, 0);"
            ' pari_printf("%Ps\\n", factor(gp_read_str("2^64+1"))); mpz_t z;'
            ' mpz_init_set_ui(z, 7); mpz_mul_ui(z, z, 6); gmp_printf("%Zd\\n", z); return 0; }\n'
        )
        built = self.ex().shell(
            f"cd \"$(mktemp -d)\" && printf '%s' '{program}' > p.c && "
            "gcc -O2 p.c -o p -lpari -lgmp && ./p"
        )
        expect(built.split() == ["[274177,", "1;", "67280421310721,", "1]", "42"], f"{built!r}")
        return (
            f"{len(manifest['trees'])} trees under {FROZEN}, {len(manifest['packages'])} "
            f"packages pinned; GAP, Maxima and Giac: {stdout.strip()}; gcc -lpari -lgmp ran"
        )

    def fpylll(self) -> str:
        code = (
            "from fpylll import FPLLL, IntegerMatrix, LLL\n"
            "FPLLL.set_random_seed(1337)\n"
            "A = IntegerMatrix.random(60, 'qary', k=30, bits=20)\n"
            "LLL.reduction(A)\n"
            "print(LLL.is_reduced(A), A.nrows, round(A[0].norm()))"
        )
        stdout, _ = self.ex().cell(code)
        expect(stdout.split()[:2] == ["True", "60"], f"output {stdout!r}")
        return f"LLL on a 60-dimensional q-ary lattice: reduced, |b0| = {stdout.split()[2]}"

    def g6k(self) -> str:
        code = (
            "from fpylll import FPLLL, IntegerMatrix, LLL\n"
            "from g6k import Siever\n"
            "FPLLL.set_random_seed(1337)\n"
            "A = LLL.reduction(IntegerMatrix.random(50, 'qary', k=25, bits=10))\n"
            "g6k = Siever(A, seed=0x1337)\n"
            "g6k.initialize_local(0, 0, 50)\n"
            "g6k(alg='gauss')\n"
            "g6k()\n"
            "print(len(g6k), g6k.max_sieving_dim)"
        )
        stdout, _ = self.ex().cell(code)
        size, maximum = (int(part) for part in stdout.split())
        expect(size > 0, f"empty database: {stdout!r}")
        return f"sieve in dimension 50: {size} vectors; maximum sieving dimension {maximum}"

    def lattice_estimator(self) -> str:
        code = (
            "from estimator import LWE, schemes\n"
            "cost = LWE.primal_usvp(schemes.Kyber512)\n"
            "print(schemes.Kyber512.n, float(log(cost['rop'], 2)).__round__(1))"
        )
        stdout, _ = self.ex().cell(code, language="sage", limit=300)
        n, bits = stdout.split()
        expect(n == "512" and 100 < float(bits) < 200, f"output {stdout!r}")
        return f"primal uSVP on Kyber512: 2^{bits} operations"

    def latexmk(self) -> str:
        document = r"""\documentclass{llncs}
\usepackage[T1]{fontenc}
\usepackage{amsmath,amssymb,mathtools}
\usepackage[n,advantage,operators,sets,adversary,landau,probability,notions,logic,ff,mm,%
  primitives,events,complexity,asymptotics,keys]{cryptocode}
\usepackage{algorithm}
\usepackage{algpseudocode}
\usepackage{tikz}
\usepackage{hyperref}
\usepackage{cleveref}
\begin{document}
\section{Lattices}
MARKER.
\begin{theorem}\label{thm:mink}
For a lattice $\Lambda\subset\mathbb{R}^n$,
$\lambda_1(\Lambda)\le\sqrt{n}\,\det(\Lambda)^{1/n}$.
\end{theorem}
By \cref{thm:mink}, $\mathbb{F}_{17}^\times$ has order $16$.
\begin{algorithm}\caption{Sieve}\begin{algorithmic}
\State $L \gets \textsc{Sample}(B)$
\end{algorithmic}\end{algorithm}
\procedure{$\mathsf{Exp}_{\adv}$}{b \sample \bin \\ \pcreturn b}
\begin{tikzpicture}\draw (0,0) -- (1,1);\end{tikzpicture}
\end{document}
""".replace("MARKER", MARKER)
        (WORKSPACE / "tex").mkdir(parents=True, exist_ok=True)
        (WORKSPACE / "tex" / "paper.tex").write_text(document)
        fonts = self.ex().shell(
            "cd tex && latexmk -pdf -interaction=nonstopmode -halt-on-error paper.tex >latexmk.log"
            " 2>&1 || { tail -30 latexmk.log; exit 1; }; pdffonts paper.pdf"
        )
        expect((WORKSPACE / "tex" / "paper.pdf").is_file(), "no paper.pdf")
        expect("Type 3" not in fonts, f"bitmap (Type 3) fonts in the PDF:\n{fonts}")
        packages = "llncs, T1 fonts, amsmath, cryptocode, algorithmicx, TikZ, cleveref"
        return f"latexmk -pdf built paper.pdf ({packages}) with no bitmap fonts"

    def pdftotext(self) -> str:
        text = self.ex().shell("pdftotext tex/paper.pdf - && qpdf --check tex/paper.pdf >/dev/null")
        expect(MARKER in text and "Theorem 1" in text, f"text: {text[:200]!r}")
        return "pdftotext found the document's text; qpdf --check passed"

    def pdf_oxide(self) -> str:
        code = (
            "import pdf_oxide\n"
            f"doc = pdf_oxide.PdfDocument({str(WORKSPACE / 'tex' / 'paper.pdf')!r})\n"
            f"print({MARKER!r} in doc.extract_text(0), pdf_oxide.__version__)"
        )
        stdout, _ = self.ex().cell(code)
        found, version = stdout.split()
        expect(found == "True", f"output {stdout!r}")
        return f"pdf_oxide {version} extracted the text"

    def pdf_tools(self) -> str:
        """The worker's PDF operations (docs/specs/pdf-sources.md), as the executor runs them."""
        client = self.ex()
        info = client.pdf("info", "tex/paper.pdf")
        expect(info["page_count"] == 1 and info["pages"][0]["has_text"], f"info {info}")
        pages = client.pdf("pages", "tex/paper.pdf", pages="1")
        lines = [line["text"] for line in pages["pages"][0]["lines"]]
        expect(any(MARKER in line for line in lines), f"lines {lines[:5]}")
        hits = client.pdf("search", "tex/paper.pdf", query="lattice")["hits"]
        expect(len(hits) >= 1, "no search hits")
        image = client.pdf("render", "tex/paper.pdf", page=1, dpi=100)["image"]
        expect((WORKSPACE / image["path"]).is_file(), f"no render at {image['path']}")
        parser = f"{info['parser']['name']} {info['parser']['version']}"
        size = f"{image['width']}x{image['height']}"
        return f"{parser}: page facts, line anchors, {len(hits)} search hits and a {size} render"

    def runtime_install(self) -> str:
        # None of these packages is in either image. xz-tools is a program that needs the
        # base's liblzma, which it finds through the layer's links.
        out = self.ex().shell(
            "micromamba install -y -q -c conda-forge --override-channels toolz xz-tools"
            " >/dev/null && python -m pip install -q --no-deps --no-cache-dir tomli-w"
            " && python -c 'import toolz, tomli_w; print(toolz.__file__, tomli_w.__file__)'"
            ' && command -v xz && xz --version | head -1 && ! ldd "$(command -v xz)" | grep -q'
            " 'not found'",
            limit=600,
        )
        lines = out.splitlines()
        paths = [*lines[0].split(), lines[1]] if len(lines) >= 3 else []
        expect(
            len(paths) == 3 and all(Path(path).resolve().is_relative_to(LAYER) for path in paths),
            f"{out!r}",
        )
        cell, _ = self.ex().cell("import toolz, tomli_w\nprint(toolz.__name__, tomli_w.__name__)")
        expect(cell.split() == ["toolz", "tomli_w"], f"a new kernel imports {cell!r}")
        installed = [*BASE.glob("lib/python3*/site-packages/toolz"), *BASE.glob("bin/xz")]
        expect(not installed, f"installed into the base: {installed}")
        return f"micromamba and pip installed into the layer; {lines[2]} runs"

    def runtime_upgrade(self) -> str:
        """Replacing base packages at runtime: one with a command (pygments), and in
        crypto-base one that Sage depends on (networkx). The replacement goes into the layer,
        what imports and runs is the replacement, the layer keeps a record of every package
        (Sage's too), and the lockfile says what conda-meta and importlib.metadata say. In
        crypto-base, the dry run of ``sympy<1.14`` unlinks Sage without linking it, which is
        what the provisioning tool refuses (resolution.conda_removals reads the same JSON)."""
        names = ["pygments", *(["networkx"] if self.crypto else [])]
        specs = ['"pygments<2.19"', *(['"networkx<3.6.1"'] if self.crypto else [])]
        if self.crypto:
            dry = json.loads(
                self.ex().shell(
                    "micromamba install --dry-run --json -y -q -c conda-forge "
                    '--override-channels "sympy<1.14"',
                    limit=600,
                )
            )
            actions = dry.get("actions", {})
            linked = {entry["name"] for entry in actions.get("LINK", [])}
            unlinked = {entry["name"] for entry in actions.get("UNLINK", [])}
            expect("sagelib" in unlinked - linked, f"sympy<1.14 removes {unlinked - linked}")
        self.ex().shell(
            "micromamba install -y -q -c conda-forge --override-channels "
            f"{' '.join(specs)} >/dev/null",
            limit=1200,
        )
        probe = (
            "import importlib.metadata as metadata, json, pathlib, sys\n"
            f"sys.path.insert(0, {str(EXECUTOR_DIR)!r})\n"
            "import provisioning\n"
            "places = provisioning.Places.here()\n"
            "lock = provisioning.lockfile(places)\n"
            "records = {}\n"
            "for path in pathlib.Path(places.conda_meta).glob('*.json'):\n"
            "    data = json.loads(path.read_text())\n"
            "    records[data['name']] = data['version']\n"
            "print(json.dumps({'conda': {x['name']: x['version'] for x in lock['conda']},"
            " 'pip': sorted(x['name'].lower() for x in lock['pip']), 'records': records,"
            f" 'imports': {{n: metadata.version(n) for n in {names!r}}}}}))"
        )
        found = json.loads(self.ex().shell(f"python -I -c {shlex.quote(probe)}"))
        conda, records = found["conda"], found["records"]
        wrong = {n: (v, conda.get(n)) for n, v in records.items() if conda.get(n) != v}
        expect(not wrong, f"the lockfile differs from the layer's records: {wrong}")
        for name in names:
            seen = (found["imports"][name], records.get(name), conda.get(name))
            expect(len(set(seen)) == 1, f"{name}: imports, record, lockfile {seen}")
            expect(name not in found["pip"], f"{name} is listed as pip's too")
            base = [path.name for path in (BASE / "conda-meta").glob(f"{name}-[0-9]*.json")]
            expect(
                len(base) == 1 and not base[0].startswith(f"{name}-{records[name]}-"),
                f"the base's {name} changed: {base}",
            )
        if self.crypto:
            expect("sagelib" in records, "the layer lost Sage's record")
        version = self.ex().shell("pygmentize -V")
        expect(records["pygments"] in version, f"pygmentize says {version!r}")
        cell, _ = self.ex().cell(
            f"import importlib.metadata as m\nprint(*(m.version(n) for n in {names!r}))"
        )
        expect(cell.split() == [records[name] for name in names], f"a kernel imports {cell!r}")
        return ", ".join(f"{name} {records[name]}" for name in names) + " from the layer"

    # The services' images (orchestrator).

    def command(self, program: str, *args: str) -> str:
        """Run one of the image's commands by its full path, as a service's sandbox would;
        return its standard output, or fail with its error."""
        done = subprocess.run(  # noqa: S603 - the image's own command, fixed arguments
            [program, *args], capture_output=True, text=True, env=SERVICE_ENV, timeout=120
        )
        if done.returncode != 0:
            output = (done.stderr or done.stdout)[-1500:]
            words = " ".join([Path(program).name, *args[:1]])
            raise CheckError(f"{words} exited {done.returncode}: {output}")
        return done.stdout

    def prefix_imports(self, modules: tuple[str, ...], dists: tuple[str, ...]) -> dict[str, str]:
        """Import ``modules`` with the prefix's interpreter, in isolated mode and without the
        image's environment; fail unless all come from the prefix. The versions of ``dists``."""
        code = (
            "import importlib, importlib.metadata as metadata, json\n"
            f"modules = {list(modules)!r}\n"
            "files = {name: importlib.import_module(name).__file__ for name in modules}\n"
            f"versions = {{name: metadata.version(name) for name in {list(dists)!r}}}\n"
            "print(json.dumps({'files': files, 'versions': versions}))"
        )
        found = json.loads(self.command(f"{PREFIX}/bin/python", "-I", "-c", code))
        outside = {
            name: file for name, file in found["files"].items() if not file.startswith(PREFIX)
        }
        expect(not outside, f"imported from outside the prefix: {outside}")
        return found["versions"]

    def no_kernels(self) -> str:
        """The services run no research code (D11): no kernelspecs, no kernel packages."""
        kernels = Path(PREFIX, "share", "jupyter", "kernels")
        specs = sorted(path.name for path in kernels.iterdir()) if kernels.is_dir() else []
        expect(not specs, f"kernelspecs in the image: {specs}")
        present = [name for name in KERNEL_PACKAGES if importlib.util.find_spec(name) is not None]
        expect(not present, f"kernel packages in the image: {present}")
        return f"no kernelspecs, and none of {', '.join(KERNEL_PACKAGES)}"

    # orchestrator: the harness as its sandbox runs it.

    def harness(self, *args: str) -> str:
        """Run the harness's command; return its standard output, or fail with its error."""
        return self.command(HARNESS, *args)

    def harness_cli(self) -> str:
        """The harness's command: on ``PATH``, and by its full path without it."""
        found = shutil.which("sandbox-science-harness")
        expect(found == HARNESS, f"sandbox-science-harness on PATH is {found}")
        # The full path must work where the image's PATH does not apply.
        interpreter = Path(HARNESS).read_text().splitlines()[0]
        expect(interpreter.startswith(f"#!{PREFIX}/bin/python"), f"it starts {interpreter!r}")
        for command in ([], ["run"], ["project"], ["session"]):
            usage = self.harness(*command, "--help")
            expect(usage.startswith("usage: sandbox-science-harness"), f"help: {usage[:200]!r}")
        for entrypoint in ("sandbox-science-control", "sandbox-science-agent-runtime"):
            usage = self.command(f"{PREFIX}/bin/{entrypoint}", "--help")
            expect("--settings" in usage, f"{entrypoint} has no settings contract")
        return f"{HARNESS} ({interpreter}): --help for itself, run, project and session"

    def harness_imports(self) -> str:
        """The harness and its dependencies import from the prefix, with their versions."""
        versions = self.prefix_imports(HARNESS_MODULES, HARNESS_DISTS)
        return ", ".join(f"{name} {versions[name]}" for name in HARNESS_DISTS) + f" from {PREFIX}"

    def harness_state(self) -> str:
        """A project record in the workdir, where the harness keeps its state (``--state-dir``)."""
        state = str(HARNESS_DIR / "state")
        policy = "sha256:" + hashlib.sha256(MARKER.encode()).hexdigest()
        project = ["--state-dir", state, "--project", SESSION]
        self.harness("project", "create", *project, "--profile", "minimal", "--policy", policy)
        shown = json.loads(self.harness("project", "show", *project))
        expect((shown["profile"], shown["policy"]) == ("minimal", policy), f"record {shown}")
        environment = shown["default_environment_id"]
        return f"project create and show in {state}: default environment {environment}"

    def harness_run(self) -> str:
        """A scripted task through to its answer, against a stub of the worker API on loopback.

        The stub answers only ``GET /v1/capabilities`` with the token; the scripted model answers
        without tools, so the harness needs nothing else from a worker. It speaks the worker
        protocol of the image's own contracts package, as the harness refuses any other.
        """
        found = self.command(f"{PREFIX}/bin/python", "-I", "-c", PROTOCOL_PROBE).split()
        protocol = (found[0], int(found[1]))
        requests: list[str] = []
        HARNESS_DIR.mkdir(parents=True, exist_ok=True)
        transcript = HARNESS_DIR / "transcript.json"
        server = stub_worker(protocol, requests)
        worker = f"http://127.0.0.1:{server.server_port}"
        try:
            out = self.harness("run", *harness_run_args(worker, HARNESS_DIR, transcript))
        finally:
            server.shutdown()
            server.server_close()
        expect(requests[:1] == [f"/v1/capabilities?environment_id={SESSION}"], f"{requests}")
        expect(out.rstrip().endswith(MARKER), f"output {out[-500:]!r}")
        stopped = json.loads(transcript.read_text())["stopped"]
        expect(stopped == "answered", f"stopped: {stopped}")
        return (
            f"run against {worker}: capabilities with the token and protocol {protocol[1]}, "
            "then the scripted answer"
        )

    def run(self) -> int:
        for name in planned(self.profile, landlock=self.under_landlock, network=self.network):
            self.check(name, getattr(self, name.replace("-", "_")))
        if self.client is not None:
            self.client.close()
        return 1 if self.failed else 0


def planned(profile: str, *, landlock: bool, network: bool) -> list[str]:
    """The checks for a profile, in order; each is the ``Checks`` method of the same name."""
    names = ["identity", "filesystem", *(["landlock"] if landlock else []), "record"]
    if profile in ("minimal", "crypto-base"):
        names += ["layer", "layer-moves"]
    if profile == "orchestrator":
        # The harness's image: no executor or kernels, and nothing installed at runtime.
        harness = ["harness-cli", "harness-imports", "no-kernels", "harness-state", "harness-run"]
        return names + harness
    names += ["scheduler-shim", "signal-shim", "executor", "python-kernel", "tools-on-path"]
    names.append("multiprocessing")
    names.append("cgroup-cpu")
    names.append("held-run")
    if profile == "crypto-base":
        names += ["sage-kernel", "sage-interfaces", "frozen-trees", "fpylll", "g6k"]
        names += ["lattice-estimator"]
        names += ["latexmk", "pdftotext", "pdf-oxide", "pdf-tools"]
    if network:
        names += ["runtime-install", "runtime-upgrade", "joblib-loky"]
    return names


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Check a profile image from the inside.")
    parser.add_argument("--profile", required=True, choices=PROFILES)
    parser.add_argument(
        "--worker-files",
        required=True,
        type=Path,
        help="a directory with the worker's in-sandbox files (unused for the services' images)",
    )
    parser.add_argument("--network", action="store_true", help="also install packages at runtime")
    parser.add_argument("--landlock", action="store_true", help="expect a Landlock ruleset")
    args = parser.parse_args(argv)
    return Checks(args.profile, args.worker_files, args.network, args.landlock).run()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
