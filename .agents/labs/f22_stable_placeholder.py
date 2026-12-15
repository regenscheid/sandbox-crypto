# SPDX-License-Identifier: MIT
# ruff: noqa: S603, S108
# (fixed lab commands; marked /var/tmp roots and the guest's /tmp paths)
"""Lab F22 (lane M8, babbage): OpenShell's stable placeholders across ``provider update``
(docs/specs/managed-connectors-and-skills.md, MC-57's option C and fixture F22).

The owner chose that our registrar, not OpenShell's gateway, refreshes OAuth connections, so
that a disconnect can revoke the grant: the registrar refreshes the token itself and pushes
the new access token with ``openshell provider update`` onto a credential whose profile sets
``stable_placeholder: true``. This lab asks, on OpenShell 0.1.12 with the VM driver, for a
bearer credential of that kind (``Authorization: Bearer <placeholder>``) in an endpointless
profile that the sandbox policy binds with ``credential_binding``, as the registrar's
generated profiles are (``sealed_provider.profile``):

1. is the placeholder one string in every process of the sandbox, kept across updates;
2. after an update, do a running process's new connections carry the new value, with no
   restart;
3. what becomes of an established connection that carried the credential, a long call in
   flight and an idle keep-alive: is it closed, and when, or does it keep the old value;
4. does updating one key of a provider with two credentials affect the other;
5. does all this hold for the endpointless profile bound by ``credential_binding``;
6. and, for comparison on the same run, an ordinary (non-stable) update (F21, CS-31).

Run from a committed, unchanged checkout, with its virtualenv:

    .venv/bin/python -I .agents/labs/f22_stable_placeholder.py prepare      # prints LAB
    .venv/bin/python -I .agents/labs/f22_stable_placeholder.py up LAB       # upstream, gateway, providers, sandbox
    .venv/bin/python -I .agents/labs/f22_stable_placeholder.py run LAB      # about 8 minutes
    .venv/bin/python -I .agents/labs/f22_stable_placeholder.py cleanup LAB  # exports evidence, removes LAB

``run`` starts a client in the sandbox that reads its placeholders once at its start and
holds long calls open (REST, and an MCP ``tools/call`` streamed as SSE), pings on keep-alive
connections, watching each idle one for the proxy closing it, and pings on fresh
connections, each with one credential (or none). It then updates, each with ``--wait``: the
stable credential (U1), again with an expiry as the registrar would set one (U2), one key of
the two-key provider (M), the ordinary credential (S), and the stable one again (U3),
observing each and starting a new process after each. ``analyze LAB`` rewrites
``evidence/summary.json`` from the logs.

Everything lives under a random ``/var/tmp/ss-f22-<hex>`` root, as in lab F21: its own XDG
directories and HOME for every OpenShell command and the gateway, gateway TLS and state,
loopback ports chosen at ``prepare``, and transient ``systemd-run --user`` units named after
the root, whose output goes to files in the root. The fake upstream (HTTPS from a lab CA the
supervisors trust through the gateway's ``additional_ca_bundle``) logs each connection and
request with the ``Authorization`` and ``X-F22-Key`` values it received, and when the proxy
closes a connection. Every credential is synthetic (``test-secret-<key>-v<n>``). The sandbox
runs the locally present ``sandbox-science/minimal`` image, which is also the VM bootstrap
image, so nothing is pulled. The file uses the standard library only, because the same file
runs in the sandbox (``client`` and ``probe``) and as the fake (``serve-upstream``).
"""

from __future__ import annotations

import argparse
import base64
import calendar
import collections
import contextlib
import datetime
import hashlib
import http.client
import http.server
import itertools
import json
import os
import pwd
import re
import secrets
import select
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, NamedTuple

OPENSHELL_VERSION = "0.1.12"
IMAGE = "sandbox-science/minimal:f10a1e64"
ROOT_RE = re.compile(r"ss-f22-[0-9a-f]{8}")
EVIDENCE_PREFIX = "ss-f22-evidence-"
PURPOSE = "lab F22: stable placeholders across provider update, synthetic credentials"
HOST_ALIAS = "host.openshell.internal"
GUEST_PYTHON = "/opt/sandbox-science/bin/python3"
SCRIPT_NAME = "f22_stable_placeholder.py"
GUEST_SCRIPT = f"/sandbox/{SCRIPT_NAME}"
GUEST_LOG = "/tmp/f22-client.jsonl"
GUEST_PROBE_LOG = "/tmp/f22-probe.jsonl"
GUEST_STOP = "/tmp/f22-client.stop"
STABLE, STATIC, MULTI = "f22-stable", "f22-static", "f22-multi"
STABLE_KEY, STATIC_KEY = "F22_STABLE_TOKEN", "F22_STATIC_TOKEN"
MULTI_A, MULTI_B = "F22_MULTI_A", "F22_MULTI_B"
AUTHORIZATION, KEY_HEADER = "authorization", "x-f22-key"
SEEN_HEADERS = (AUTHORIZATION, KEY_HEADER)
# Each key's synthetic values are test-secret-<family>-v<n>; v1 is the value at creation.
FAMILIES = {STABLE_KEY: "stable", STATIC_KEY: "static", MULTI_A: "multi-a", MULTI_B: "multi-b"}
PROVIDER_KEYS = {STABLE: (STABLE_KEY,), STATIC: (STATIC_KEY,), MULTI: (MULTI_A, MULTI_B)}
MCP_VERSION = "2025-11-25"
ROLES = ("stable_rest", "stable_mcp", "static_rest", "multi_rest", "plain_rest")
PORT_NAMES = ("gateway", *ROLES)
UNITS = ("client", "gateway", "upstream")
SYNTHETIC = "test-secret-"
VALUE_RE = re.compile(r"test-secret-(stable|static|multi-a|multi-b)-v(\d+)")


class Probe(NamedTuple):
    """One of the client's activities: a long call, keep-alive pings or fresh pings, on one
    role's port, with one key's placeholder in one header (or no credential)."""

    name: str
    kind: str
    role: str
    key: str | None
    header: str
    mcp: bool = False


PROBES = (
    Probe("long-stable-rest", "long", "stable_rest", STABLE_KEY, AUTHORIZATION),
    Probe("long-stable-mcp", "long", "stable_mcp", STABLE_KEY, AUTHORIZATION, mcp=True),
    Probe("long-static-rest", "long", "static_rest", STATIC_KEY, AUTHORIZATION),
    Probe("long-multi-a", "long", "multi_rest", MULTI_A, AUTHORIZATION),
    Probe("long-multi-b", "long", "multi_rest", MULTI_B, KEY_HEADER),
    Probe("long-plain-rest", "long", "plain_rest", None, AUTHORIZATION),
    Probe("ka-stable-rest", "ka", "stable_rest", STABLE_KEY, AUTHORIZATION),
    Probe("ka-stable-mcp", "ka", "stable_mcp", STABLE_KEY, AUTHORIZATION, mcp=True),
    Probe("ka-static-rest", "ka", "static_rest", STATIC_KEY, AUTHORIZATION),
    Probe("ka-multi-a", "ka", "multi_rest", MULTI_A, AUTHORIZATION),
    Probe("ka-multi-b", "ka", "multi_rest", MULTI_B, KEY_HEADER),
    Probe("fresh-stable-rest", "fresh", "stable_rest", STABLE_KEY, AUTHORIZATION),
    Probe("fresh-static-rest", "fresh", "static_rest", STATIC_KEY, AUTHORIZATION),
    Probe("fresh-multi-a", "fresh", "multi_rest", MULTI_A, AUTHORIZATION),
    Probe("fresh-multi-b", "fresh", "multi_rest", MULTI_B, KEY_HEADER),
)
LONG_PROBES = tuple(probe.name for probe in PROBES if probe.kind == "long")
# What each new process sends: one request with each credential, and one with none.
SINGLE = (
    Probe("stable-rest", "single", "stable_rest", STABLE_KEY, AUTHORIZATION),
    Probe("stable-mcp", "single", "stable_mcp", STABLE_KEY, AUTHORIZATION, mcp=True),
    Probe("static-rest", "single", "static_rest", STATIC_KEY, AUTHORIZATION),
    Probe("multi-a", "single", "multi_rest", MULTI_A, AUTHORIZATION),
    Probe("multi-b", "single", "multi_rest", MULTI_B, KEY_HEADER),
    Probe("plain-rest", "single", "plain_rest", None, AUTHORIZATION),
)
# The updates, in order: name, provider, key, its new version, whether an expiry is set too.
EVENTS = (
    ("U1", STABLE, STABLE_KEY, 2, False),
    ("U2", STABLE, STABLE_KEY, 3, True),
    ("M", MULTI, MULTI_A, 2, False),
    ("S", STATIC, STATIC_KEY, 2, False),
    ("U3", STABLE, STABLE_KEY, 4, True),
)


def now() -> float:
    return time.time()


def stamp(t: float) -> str:
    return time.strftime("%H:%M:%S", time.gmtime(t)) + f".{int(t % 1 * 1000):03d}Z"


def iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def digest(value: str | None) -> str | None:
    return None if value is None else hashlib.sha256(value.encode()).hexdigest()[:16]


def secret(key: str, version: int) -> str:
    return f"{SYNTHETIC}{FAMILIES[key]}-v{version}"


def label(value: str | None) -> str:
    """What a header value is, without repeating a value that is not synthetic."""
    if not value:
        return "none"
    scheme, _, rest = value.partition(" ")
    token = rest if scheme.lower() == "bearer" and rest else value
    found = VALUE_RE.fullmatch(token)
    if found:
        return f"{found[1]}-v{found[2]}"
    if "openshell:resolve" in token or "OPENSHELL-RESOLVE" in token:
        return "unresolved:" + (digest(token) or "")
    return "other:" + (digest(token) or "")


def describe(value: str | None) -> dict[str, Any] | None:
    """A placeholder's identity and form, its long opaque runs masked."""
    if value is None:
        return None
    return {
        "sha256_16": digest(value),
        "length": len(value),
        "prefix": value[:22],
        "shape": re.sub(r"[A-Za-z0-9]{12,}", lambda m: f"<{len(m[0])}>", value),
    }


def peer_state(sock: socket.socket) -> str | None:
    """What a readable idle connection holds: None for a TLS record without data (such as a
    session ticket), else how the peer ended the connection."""
    timeout = sock.gettimeout()
    try:
        sock.setblocking(False)
        data = sock.recv(1)
    except (ssl.SSLWantReadError, BlockingIOError):
        return None
    except ssl.SSLZeroReturnError:
        return "close-notify"
    except OSError as error:
        return type(error).__name__
    finally:
        with contextlib.suppress(OSError):
            sock.settimeout(timeout)
    return "eof" if not data else "unexpected-data"


class JsonLog:
    """Append-only JSON lines, safe across threads; optionally echoed to stdout."""

    def __init__(self, path: Path, *, echo: bool = False) -> None:
        self.path = path
        self.echo = echo
        self.lock = threading.Lock()

    def __call__(self, **record: Any) -> None:
        record.setdefault("t", now())
        line = json.dumps(record, sort_keys=True, default=str)
        with self.lock:
            with self.path.open("a") as out:
                out.write(line + "\n")
            if self.echo:
                with contextlib.suppress(OSError, ValueError):
                    print(line, flush=True)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    if not path.exists():
        return records
    for line in path.read_text(errors="replace").splitlines():
        line = line.strip()
        if line.startswith("{"):
            with contextlib.suppress(ValueError):
                records.append(json.loads(line))
    return records


def read_lines(text: str) -> list[dict[str, Any]]:
    records = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{"):
            with contextlib.suppress(ValueError):
                records.append(json.loads(line))
    return records


# ---------------------------------------------------------------------------- host side


def repo() -> Path:
    return Path(__file__).resolve().parents[2]


def home() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def os_bin() -> Path:
    return home() / f".local/opt/openshell-{OPENSHELL_VERSION}/bin"


def run(
    args: list[Any],
    *,
    env: dict[str, str] | None = None,
    timeout: float = 120,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [str(arg) for arg in args],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if check and result.returncode:
        words = " ".join(Path(str(args[0])).name.split() + [str(arg) for arg in args[1:3]])
        raise RuntimeError(f"{words} exited {result.returncode}: {result.stderr.strip()[-3000:]}")
    return result


def private(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o600)


def wait_for(check: Any, seconds: float, what: str, interval: float = 0.5) -> Any:
    end = time.monotonic() + seconds
    while True:
        value = check()
        if value:
            return value
        if time.monotonic() > end:
            raise TimeoutError(f"timed out after {seconds:.0f} s waiting for {what}")
        time.sleep(interval)


def port_open(port: int) -> bool:
    with socket.socket() as peer:
        peer.settimeout(0.3)
        return peer.connect_ex(("127.0.0.1", port)) == 0


def committed_script() -> dict[str, str]:
    """The lab runs only from a committed, unchanged copy of this file."""
    root = repo()
    relative = Path(__file__).resolve().relative_to(root)
    if run(["git", "-C", root, "status", "--porcelain", "--", relative]).stdout.strip():
        raise SystemExit(f"{relative} differs from HEAD: commit it before a lab runs it")
    blob = run(["git", "-C", root, "rev-parse", f"HEAD:{relative}"]).stdout.strip()
    on_disk = run(["git", "-C", root, "hash-object", "--", relative]).stdout.strip()
    if blob != on_disk:
        raise SystemExit(f"{relative} on disk is not HEAD's")
    return {
        "revision": run(["git", "-C", root, "rev-parse", "HEAD"]).stdout.strip(),
        "script_blob": blob,
        "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    }


def free_ports(names: tuple[str, ...]) -> dict[str, int]:
    held: list[socket.socket] = []
    ports: dict[str, int] = {}
    try:
        for name in names:
            peer = socket.socket()
            peer.bind(("127.0.0.1", 0))
            held.append(peer)
            ports[name] = peer.getsockname()[1]
    finally:
        for peer in held:
            peer.close()
    return ports


def credential(key: str, header: str, *, stable: bool) -> dict[str, Any]:
    """One credential in the registrar's generated shape (``sealed_provider.profile``), with
    ``stable_placeholder`` set when ``stable``."""
    value: dict[str, Any] = {
        "name": key.lower(),
        "description": f"Lab F22 synthetic credential {key}, in {header}",
        "env_vars": [key],
        "required": True,
        "auth_style": "bearer" if header == AUTHORIZATION else "header",
        "header_name": header,
    }
    if stable:
        value["stable_placeholder"] = True
    return value


def profile(ident: str, name: str, credentials: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": ident,
        "display_name": name,
        "description": "Lab F22: synthetic credentials; no endpoints, bound by the sandbox "
        "policy's credential_binding",
        "category": "other",
        "credentials": credentials,
    }


class Lab:
    """A marked disposable root and everything this lab started from it."""

    def __init__(self, path: str | Path) -> None:
        self.root = Path(path).resolve()
        if self.root.parent != Path("/var/tmp") or not ROOT_RE.fullmatch(self.root.name):
            raise SystemExit(f"not an F22 lab root: {self.root}")
        self.identity: dict[str, Any] = json.loads((self.root / "identity.json").read_text())
        if (
            self.identity.get("purpose") != PURPOSE
            or self.identity.get("unit_prefix") != self.root.name
        ):
            raise SystemExit("the lab root's identity does not match")
        self.ports: dict[str, int] = self.identity["ports"]
        self.timing: dict[str, int] = self.identity["timing"]
        self.sandbox: str = self.identity["sandbox"]
        self.prefix = self.root.name
        self.state = self.root / "state/openshell"
        self.logs = self.root / "logs"
        self.evidence = self.root / "evidence"
        self.files = self.root / "files"
        self.timeline = JsonLog(self.evidence / "timeline.jsonl")

    # environment, commands and units

    @property
    def os_env(self) -> dict[str, str]:
        """The whole environment of every OpenShell command and of the gateway: the lab's.
        The VM driver finds mkfs.ext4 on PATH, so the system's sbin directories are on it."""
        return {
            "PATH": f"{os_bin()}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "LANG": "C.UTF-8",
            "HOME": str(self.root / "home"),
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_STATE_HOME": str(self.root / "state"),
            "XDG_DATA_HOME": str(self.root / "data"),
            "XDG_CACHE_HOME": str(self.root / "cache"),
            "OPENSHELL_LOCAL_TLS_DIR": str(self.state / "tls"),
            "OPENSHELL_TELEMETRY_ENABLED": "false",
        }

    def cli(
        self,
        *args: Any,
        timeout: float = 120,
        check: bool = True,
        extra: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return run(
            [os_bin() / "openshell", *args],
            env={**self.os_env, **(extra or {})},
            timeout=timeout,
            check=check,
        )

    def unit(
        self,
        suffix: str,
        argv: list[Any],
        *,
        env: dict[str, str] | None = None,
        mixed: bool = False,
    ) -> None:
        name = f"{self.prefix}-{suffix}"
        output = self.logs / f"{suffix}.log"
        properties = [
            "-p",
            f"StandardOutput=append:{output}",
            "-p",
            f"StandardError=append:{output}",
        ]
        if mixed:
            properties += ["-p", "KillMode=mixed", "-p", "TimeoutStopSec=90"]
        setenv = [f"--setenv={key}={value}" for key, value in (env or {}).items()]
        run(
            [
                "systemd-run",
                "--user",
                f"--unit={name}",
                "--collect",
                "-q",
                f"--working-directory={self.root}",
                *properties,
                *setenv,
                *argv,
            ]
        )
        self.timeline(ev="unit-started", unit=name)

    def unit_names(self) -> list[str]:
        return [f"{self.prefix}-{suffix}.service" for suffix in UNITS]

    @staticmethod
    def unit_state(name: str) -> str:
        return run(["systemctl", "--user", "is-active", name], check=False).stdout.strip()

    def verify_script(self) -> None:
        origin = committed_script()
        for key in ("revision", "script_blob", "script_sha256"):
            if origin[key] != self.identity[key]:
                raise SystemExit(f"the checkout changed since prepare ({key}): prepare a new lab")
        copy = self.files / SCRIPT_NAME
        if hashlib.sha256(copy.read_bytes()).hexdigest() != self.identity["script_sha256"]:
            raise SystemExit("the guest copy of the script changed")

    def record(self, name: str, value: Any) -> None:
        with (self.evidence / "records.jsonl").open("a") as out:
            out.write(json.dumps({"t": now(), "name": name, "value": value}, default=str) + "\n")

    def command_record(self, name: str, result: subprocess.CompletedProcess[str]) -> dict[str, Any]:
        value = {
            "exit": result.returncode,
            "stdout": result.stdout[-8000:],
            "stderr": result.stderr[-3000:],
        }
        self.record(name, value)
        return value

    def records(self, name: str) -> list[dict[str, Any]]:
        return [r for r in read_jsonl(self.evidence / "records.jsonl") if r.get("name") == name]

    # the files prepare writes

    def gateway_toml(self) -> str:
        tls = self.state / "tls"
        bundle = ""
        if self.identity["scheme"] == "https":
            bundle = (
                "\n[openshell.supervisor.network]\n"
                f'additional_ca_bundle = "{self.root / "upstream-tls/ca.pem"}"\n'
            )
        return f"""[openshell]
version = 2

[openshell.gateway]
bind_address   = "127.0.0.1:{self.ports["gateway"]}"
log_level      = "info"
compute_driver = "vm"
guest_tls_ca   = "{tls / "ca.crt"}"
driver_dir     = "{os_bin()}"

[openshell.gateway.tls]
cert_path      = "{tls / "server/tls.crt"}"
key_path       = "{tls / "server/tls.key"}"
client_ca_path = "{tls / "ca.crt"}"

[openshell.gateway.mtls_auth]
enabled = true

[openshell.gateway.gateway_jwt]
signing_key_path = "{tls / "jwt/signing.pem"}"
public_key_path  = "{tls / "jwt/public.pem"}"
kid_path         = "{tls / "jwt/kid"}"
gateway_id       = "openshell"

[openshell.drivers.vm]
state_dir        = "{self.state / "vm-driver"}"
grpc_endpoint    = "https://127.0.0.1:{self.ports["gateway"]}"
default_image    = "{IMAGE}"
bootstrap_image  = "{IMAGE}"
vcpus            = 1
mem_mib          = 2048
overlay_disk_mib = 8192
{bundle}"""

    @staticmethod
    def profiles() -> dict[str, dict[str, Any]]:
        """Endpointless, as the registrar's generated profiles are (MC-56): the policy binds
        them. Two are stable, one ordinary for comparison."""
        return {
            STABLE: profile(
                STABLE,
                "F22 stable bearer",
                [credential(STABLE_KEY, AUTHORIZATION, stable=True)],
            ),
            STATIC: profile(
                STATIC,
                "F22 ordinary bearer",
                [credential(STATIC_KEY, AUTHORIZATION, stable=False)],
            ),
            MULTI: profile(
                MULTI,
                "F22 two stable credentials",
                [
                    credential(MULTI_A, AUTHORIZATION, stable=True),
                    credential(MULTI_B, KEY_HEADER, stable=True),
                ],
            ),
        }

    @staticmethod
    def lint_profiles() -> dict[str, dict[str, Any]]:
        """Linted only, never imported: a stable credential with gateway-managed refresh, which
        the docs say a profile cannot have, and with the ``external`` refresh strategy, the
        pattern in which our registrar refreshes."""
        base = credential("F22_LINT_TOKEN", AUTHORIZATION, stable=True)
        oauth = {
            **base,
            "refresh": {
                "strategy": "oauth2_refresh_token",
                "token_url": "https://127.0.0.1:9/token",
                "scopes": ["f22.read"],
                "refresh_before": "120s",
                "material": [
                    {"name": "client_id", "required": True, "secret": False},
                    {"name": "refresh_token", "required": True, "secret": True},
                ],
            },
        }
        external = {**base, "refresh": {"strategy": "external"}}
        return {
            "f22-lint-oauth": profile("f22-lint-oauth", "F22 lint: stable and oauth", [oauth]),
            "f22-lint-external": profile(
                "f22-lint-external", "F22 lint: stable and external", [external]
            ),
        }

    def policy(self) -> dict[str, Any]:
        def endpoint(role: str, provider: str | None, **extra: Any) -> dict[str, Any]:
            value: dict[str, Any] = {
                "host": HOST_ALIAS,
                "ports": [self.ports[role]],
                "path": "/**",
                "protocol": "rest",
                "enforcement": "enforce",
                "access": "full",
            }
            value.update(extra)
            if provider is not None:
                value["credential_binding"] = {"provider": provider}
            return value

        methods = (
            "initialize",
            "notifications/initialized",
            "notifications/cancelled",
            "notifications/progress",
            "ping",
            "tools/list",
        )
        rules: list[dict[str, Any]] = [{"allow": {"method": method}} for method in methods]
        rules.append({"allow": {"method": "tools/call", "tool": {"any": ["slow", "whoami"]}}})
        mcp = endpoint("stable_mcp", STABLE, path="/mcp", protocol="mcp", rules=rules)
        del mcp["access"]
        mcp["mcp"] = {"versions": [MCP_VERSION]}
        everyone = [{"path": "/**"}]

        def entry(name: str, *endpoints: dict[str, Any]) -> dict[str, Any]:
            return {"name": name, "endpoints": list(endpoints), "binaries": everyone}

        return {
            "version": 1,
            "filesystem_policy": {
                "include_workdir": True,
                "read_only": [
                    "/usr",
                    "/lib",
                    "/etc",
                    "/proc",
                    "/var/log",
                    "/opt",
                    "/dev/urandom",
                    "/dev/random",
                    "/sys/fs/cgroup",
                ],
                "read_write": [
                    "/tmp",
                    "/dev/null",
                    "/dev/full",
                    "/dev/ptmx",
                    "/dev/pts",
                    "/dev/shm",
                    "/dev/tty",
                    "/dev/zero",
                ],
            },
            "landlock": {"compatibility": "best_effort"},
            "network_policies": {
                "f22-stable-rest": entry(
                    "F22 REST upstream, stable credential", endpoint("stable_rest", STABLE)
                ),
                "f22-stable-mcp": entry("F22 MCP upstream, stable credential", mcp),
                "f22-static-rest": entry(
                    "F22 REST upstream, ordinary credential", endpoint("static_rest", STATIC)
                ),
                "f22-multi-rest": entry(
                    "F22 REST upstream, two stable credentials", endpoint("multi_rest", MULTI)
                ),
                "f22-plain-rest": entry(
                    "F22 REST upstream, no credential", endpoint("plain_rest", None)
                ),
            },
        }

    def guest_config(self) -> str:
        config = {
            "host": HOST_ALIAS,
            "scheme": self.identity["scheme"],
            "ports": {role: self.ports[role] for role in ROLES},
            "timing": self.timing,
            "duration": self.timing["client_duration"],
            "log": GUEST_LOG,
            "probe_log": GUEST_PROBE_LOG,
            "stop": GUEST_STOP,
        }
        return base64.urlsafe_b64encode(json.dumps(config).encode()).decode()

    # the gateway's view

    def sandboxes(self) -> list[dict[str, Any]]:
        listing = json.loads(self.cli("sandbox", "list", "-o", "json").stdout or "{}")
        if listing.get("next_page_token"):
            raise RuntimeError("more than one page of sandboxes in a lab gateway")
        return list(listing.get("sandboxes") or [])

    def remember(self) -> dict[str, Any]:
        path = self.root / "owned-sandboxes.json"
        owned = json.loads(path.read_text())
        for item in self.sandboxes():
            if item.get("name") == self.sandbox:
                owned[self.sandbox] = item.get("id")
        private(path, json.dumps(owned, indent=2) + "\n")
        return owned

    def phase(self) -> str | None:
        for item in self.sandboxes():
            if item.get("name") == self.sandbox:
                return str(item.get("phase") or "")
        return None

    def snapshot(self, name: str) -> None:
        """The gateway's view at one moment: providers, and each one's state in the sandbox."""
        commands: dict[str, tuple[str, ...]] = {
            "status": ("status", "-o", "json"),
            "providers": ("provider", "list", "-o", "json"),
        }
        for provider in PROVIDER_KEYS:
            commands["sandbox-" + provider] = (
                "sandbox",
                "provider",
                "status",
                self.sandbox,
                provider,
                "-o",
                "json",
            )
        values: dict[str, Any] = {}
        for key, args in commands.items():
            result = self.cli(*args, check=False, timeout=60)
            values[key] = {
                "exit": result.returncode,
                "out": result.stdout[-6000:],
                "err": result.stderr[-1000:],
            }
        self.record("snapshot:" + name, values)

    def exec_guest(
        self, *command: str, timeout: float = 120, check: bool = False
    ) -> subprocess.CompletedProcess[str]:
        return self.cli(
            "sandbox",
            "exec",
            "-n",
            self.sandbox,
            "--no-tty",
            "--no-login-shell",
            "--timeout",
            str(int(timeout)),
            "--",
            *command,
            timeout=timeout + 60,
            check=check,
        )

    def guest_probe(self, name: str) -> dict[str, Any]:
        """A new process in the sandbox: its placeholders, and what each request delivers."""
        result = self.exec_guest(
            GUEST_PYTHON, "-I", "-u", GUEST_SCRIPT, "probe", self.guest_config(), timeout=120
        )
        found = [line for line in read_lines(result.stdout) if line.get("ev") == "probe"]
        value = {
            "name": name,
            "t": now(),
            "exit": result.returncode,
            "probe": found[-1] if found else None,
            "stderr": result.stderr[-1500:],
        }
        with (self.evidence / "probes.jsonl").open("a") as out:
            out.write(json.dumps(value) + "\n")
        if found:
            seen = {
                single.name: (found[-1].get(single.name) or {}).get("seen")
                or (found[-1].get(single.name) or {}).get("error")
                or (found[-1].get(single.name) or {}).get("status")
                for single in SINGLE
            }
            marks = {
                FAMILIES[key]: (place or {}).get("sha256_16", "absent")[:8]
                for key, place in (found[-1].get("placeholders") or {}).items()
            }
            print(f"  new process ({name}): {json.dumps(seen)} placeholders {marks}", flush=True)
        else:
            print(f"  new process ({name}) failed: {result.stderr[-300:]}", flush=True)
        return value


# prepare / up / run / cleanup


def prepare(args: argparse.Namespace) -> None:
    origin = committed_script()
    versions = {}
    for binary in ("openshell", "openshell-gateway", "openshell-driver-vm", "openshell-sandbox"):
        versions[binary] = run([os_bin() / binary, "--version"]).stdout.strip()
        if not versions[binary].endswith(OPENSHELL_VERSION):
            raise SystemExit(f"{binary} is not {OPENSHELL_VERSION}: {versions[binary]}")
    # Inspect reads the local store only; nothing is pulled.
    image = json.loads(run(["docker", "image", "inspect", IMAGE]).stdout)[0]
    if (image.get("Os"), image.get("Architecture")) != ("linux", "amd64"):
        raise SystemExit(f"{IMAGE} is not linux/amd64")
    if args.observe < 30:
        raise SystemExit("observe each update for at least 30 s")
    root = Path("/var/tmp") / ("ss-f22-" + secrets.token_hex(4))
    root.mkdir(mode=0o700)
    for name in (
        "home",
        "config",
        "state",
        "data",
        "cache",
        "logs",
        "evidence",
        "files",
        "upstream-tls",
    ):
        (root / name).mkdir(mode=0o700)
    timing = {
        "observe": args.observe,
        "settle": 15,
        "stream_interval": 2,
        "keepalive_interval": 2,
        "mcp_interval": 3,
        "fresh_interval": 2,
        "fresh_stable_interval": 1,
        "client_duration": 1800,
    }
    identity = {
        "purpose": PURPOSE,
        "created": iso(now()),
        "source": str(repo()),
        **origin,
        "unit_prefix": root.name,
        "ports": free_ports(PORT_NAMES),
        "sandbox": "f22-" + secrets.token_hex(5),
        "image": IMAGE,
        "image_id": image.get("Id"),
        "scheme": args.scheme,
        "timing": timing,
        "versions": versions,
    }
    private(root / "identity.json", json.dumps(identity, indent=2) + "\n")
    private(root / "owned-sandboxes.json", "{}\n")
    lab = Lab(root)
    run(
        [
            os_bin() / "openshell-gateway",
            "generate-certs",
            "--output-dir",
            lab.state / "tls",
            "--server-san",
            HOST_ALIAS,
        ],
        env=lab.os_env,
    )
    tls = root / "upstream-tls"
    run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-nodes",
            "-days",
            "7",
            "-subj",
            "/CN=F22 lab upstream CA",
            "-addext",
            "basicConstraints=critical,CA:TRUE,pathlen:0",
            "-addext",
            "keyUsage=critical,keyCertSign,cRLSign",
            "-keyout",
            tls / "ca-key.pem",
            "-out",
            tls / "ca.pem",
        ]
    )
    run(
        [
            "openssl",
            "req",
            "-new",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-nodes",
            "-subj",
            f"/CN={HOST_ALIAS}",
            "-keyout",
            tls / "server-key.pem",
            "-out",
            tls / "server.csr",
        ]
    )
    private(
        tls / "server-ext.cnf",
        "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
        f"extendedKeyUsage=serverAuth\nsubjectAltName=DNS:{HOST_ALIAS},IP:127.0.0.1\n",
    )
    run(
        [
            "openssl",
            "x509",
            "-req",
            "-in",
            tls / "server.csr",
            "-CA",
            tls / "ca.pem",
            "-CAkey",
            tls / "ca-key.pem",
            "-CAcreateserial",
            "-days",
            "7",
            "-sha256",
            "-extfile",
            tls / "server-ext.cnf",
            "-out",
            tls / "server.pem",
        ]
    )
    for key in ("ca-key.pem", "server-key.pem"):
        (tls / key).chmod(0o600)
    private(root / "gateway.toml", lab.gateway_toml())
    for name, value in {**lab.profiles(), **lab.lint_profiles()}.items():
        private(lab.files / f"profile-{name}.yaml", json.dumps(value, indent=2) + "\n")
    private(lab.files / "policy.yaml", json.dumps(lab.policy(), indent=2) + "\n")
    shutil.copyfile(__file__, lab.files / SCRIPT_NAME)
    (lab.files / SCRIPT_NAME).chmod(0o600)
    lab.timeline(ev="prepared", revision=origin["revision"])
    print(root)


def up(lab: Lab) -> None:
    lab.verify_script()
    if any(lab.unit_state(name) == "active" for name in lab.unit_names()):
        raise SystemExit("this lab is already up")
    python = repo() / ".venv/bin/python"
    script = Path(__file__).resolve()
    lab.unit("upstream", [python, "-I", script, "serve-upstream", lab.root])
    wait_for(lambda: all(port_open(lab.ports[name]) for name in ROLES), 30, "the upstream's ports")
    config = lab.root / "gateway.toml"
    lab.command_record(
        "gateway-preflight",
        run(
            [
                os_bin() / "openshell-gateway",
                "config",
                "preflight",
                "--config",
                config,
                "--config-dir",
                "",
            ],
            env=lab.os_env,
        ),
    )
    lab.unit(
        "gateway",
        [os_bin() / "openshell-gateway", "--config", config, "--config-dir", ""],
        env=lab.os_env,
        mixed=True,
    )
    wait_for(lambda: port_open(lab.ports["gateway"]), 60, "the gateway's port")
    lab.cli(
        "gateway",
        "add",
        f"https://127.0.0.1:{lab.ports['gateway']}",
        "--local",
        "--name",
        "openshell",
    )
    wait_for(
        lambda: lab.cli("status", "-o", "json", check=False).returncode == 0, 90, "gateway status"
    )
    lab.command_record("status-up", lab.cli("status", "-o", "json"))
    print("gateway up", flush=True)
    for name in lab.lint_profiles():
        result = lab.cli("profile", "lint", "-f", lab.files / f"profile-{name}.yaml", check=False)
        lab.command_record(f"profile-lint-{name}", result)
        print(f"  lint only {name}: exit {result.returncode}", flush=True)
    for name in lab.profiles():
        path = lab.files / f"profile-{name}.yaml"
        lab.command_record(f"profile-lint-{name}", lab.cli("profile", "lint", "-f", path))
        lab.command_record(f"profile-import-{name}", lab.cli("profile", "import", "-f", path))
        lab.command_record(
            f"profile-export-{name}",
            lab.cli("profile", "export", name, "-o", "yaml", check=False),
        )
    for provider, keys in PROVIDER_KEYS.items():
        flags = [part for key in keys for part in ("--credential", key)]
        lab.command_record(
            f"provider-create-{provider}",
            lab.cli(
                "provider",
                "create",
                "--name",
                provider,
                "--type",
                provider,
                *flags,
                extra={key: secret(key, 1) for key in keys},
            ),
        )
    lab.command_record("providers-created", lab.cli("provider", "list", "-o", "json", check=False))
    owned = json.loads((lab.root / "owned-sandboxes.json").read_text())
    owned[lab.sandbox] = None
    private(lab.root / "owned-sandboxes.json", json.dumps(owned, indent=2) + "\n")
    lab.timeline(ev="sandbox-create")
    print(f"creating sandbox {lab.sandbox} (the first image preparation takes minutes)", flush=True)
    attach = [part for provider in PROVIDER_KEYS for part in ("--provider", provider)]
    created = lab.cli(
        "sandbox",
        "create",
        "--name",
        lab.sandbox,
        "--from",
        IMAGE,
        "--policy",
        lab.files / "policy.yaml",
        *attach,
        "--no-auto-providers",
        "--detach",
        "--no-tty",
        "--timeout",
        "900",
        "--",
        "sleep",
        "infinity",
        timeout=1200,
        check=False,
    )
    lab.command_record("sandbox-create", created)
    lab.remember()
    seen: list[str | None] = []

    def settled() -> str | None:
        phase = lab.phase()
        if not seen or seen[-1] != phase:
            seen.append(phase)
            print(f"  sandbox phase: {phase}", flush=True)
        return phase if phase in ("Ready", "Error", "Failed") else None

    phase = wait_for(settled, 900, "a Ready sandbox", 3)
    lab.remember()
    if phase != "Ready":
        raise SystemExit(f"the sandbox is {phase}: {created.stderr[-1500:]}")
    lab.timeline(ev="sandbox-ready")
    print("sandbox Ready", flush=True)
    lab.command_record(
        "upload",
        lab.cli("sandbox", "upload", lab.sandbox, lab.files / SCRIPT_NAME, GUEST_SCRIPT),
    )
    lab.command_record("sandbox-get", lab.cli("sandbox", "get", lab.sandbox, "-o", "json"))
    lab.command_record(
        "sandbox-providers",
        lab.cli("sandbox", "provider", "list", lab.sandbox, "-o", "json", check=False),
    )
    lab.command_record(
        "policy-full",
        lab.cli("policy", "get", lab.sandbox, "--full", "-o", "json", check=False),
    )
    lab.snapshot("ready")
    lab.guest_probe("smoke-1")
    lab.guest_probe("smoke-2")


def follow(lab: Lab) -> list[dict[str, Any]]:
    return read_jsonl(lab.logs / "client.log")


def event(lab: Lab, **value: Any) -> None:
    lab.timeline(ev="event", **value)
    print(
        f"{value['name']}: update {value['provider']} {value['key']} at {stamp(value['t'])} "
        f"({value['old']} -> {value['new']}), exit {value['exit']} after "
        f"{value['returned_at'] - value['t']:.2f} s",
        flush=True,
    )


def update(lab: Lab, name: str, provider: str, key: str, version: int, expires: bool) -> None:
    family = FAMILIES[key]
    args = ["provider", "update", provider, "--credential", key]
    expiry = None
    if expires:
        expiry = iso(now() + 3600)
        args += ["--credential-expires-at", f"{key}={expiry}"]
    args += ["--wait", "--timeout", "60", "-o", "json"]
    started = now()
    result = lab.cli(*args, extra={key: secret(key, version)}, check=False, timeout=150)
    returned = now()
    lab.command_record(f"update-{name}", result)
    event(
        lab,
        name=name,
        provider=provider,
        key=key,
        stable=key != STATIC_KEY,
        t=started,
        returned_at=returned,
        exit=result.returncode,
        expires_at=expiry,
        old=f"{family}-v{version - 1}",
        new=f"{family}-v{version}",
    )
    until = started + lab.timing["observe"]
    print(f"  observing until {stamp(until)}", flush=True)
    time.sleep(max(until - now(), 0))
    lab.snapshot(name + "-observed")
    lab.guest_probe(name)


def run_lab(lab: Lab) -> None:
    lab.verify_script()
    if lab.phase() != "Ready":
        raise SystemExit("the sandbox is not Ready: run up first")
    if lab.unit_state(f"{lab.prefix}-client.service") in ("active", "activating"):
        raise SystemExit("the client is already running")
    lab.exec_guest("/usr/bin/rm", "-f", GUEST_STOP, GUEST_LOG, check=True)
    lab.unit(
        "client",
        [
            os_bin() / "openshell",
            "sandbox",
            "exec",
            "-n",
            lab.sandbox,
            "--no-tty",
            "--no-login-shell",
            "--",
            GUEST_PYTHON,
            "-I",
            "-u",
            GUEST_SCRIPT,
            "client",
            lab.guest_config(),
        ],
        env=lab.os_env,
    )
    print("client started; waiting for its long calls", flush=True)

    def opened() -> set[str]:
        return {
            r["probe"]
            for r in follow(lab)
            if r.get("ev") == "stream-open" and r.get("status") == 200
        }

    try:
        wait_for(lambda: set(LONG_PROBES) <= opened(), 120, "the long calls to open", 1)
    except TimeoutError as error:
        print(f"warning: {error}; continuing with what opened", flush=True)
    time.sleep(lab.timing["settle"])
    rows = follow(lab)
    latest = {}
    for row in rows:
        if row.get("probe") and row.get("seen"):
            latest[row["probe"]] = row["seen"]
    lab.timeline(ev="client-ready", opened=sorted(opened()), latest=latest)
    print(f"long calls open: {sorted(opened())}", flush=True)
    print(f"latest values: {json.dumps(latest, sort_keys=True)}", flush=True)
    lab.snapshot("baseline")
    lab.guest_probe("baseline")
    for name, provider, key, version, expires in EVENTS:
        update(lab, name, provider, key, version, expires)
    lab.exec_guest("/usr/bin/touch", GUEST_STOP)
    try:
        wait_for(
            lambda: lab.unit_state(f"{lab.prefix}-client.service") not in ("active", "activating"),
            60,
            "the client to stop",
            1,
        )
    except TimeoutError:
        run(["systemctl", "--user", "stop", f"{lab.prefix}-client.service"], check=False)
    lab.timeline(ev="client-stopped")
    collect(lab)
    summary = analyze(lab)
    print(render(summary), flush=True)


def supervisor_log(lab: Lab) -> Path | None:
    """The sandbox supervisor's own log, kept in the evidence: ``openshell logs`` answers only
    about the last 2,000 lines, while the VM driver keeps the supervisor's whole stderr in the
    lab's state (no key material: the export refuses a file that holds any)."""
    kept = lab.evidence / "supervisor.err.log"
    if not kept.exists():
        owned = json.loads((lab.root / "owned-sandboxes.json").read_text())
        ident = owned.get(lab.sandbox)
        source = lab.state / f"vm-driver/sandboxes/{ident}/supervisor.err.log"
        if not ident or not source.is_file():
            return None
        private(kept, source.read_text(errors="replace"))
    return kept


def collect(lab: Lab) -> None:
    guest = lab.exec_guest("/usr/bin/cat", GUEST_LOG, timeout=120)
    (lab.evidence / "client-guest.jsonl").write_text(guest.stdout)
    logs = lab.cli("logs", lab.sandbox, "-n", "100000", "--since", "120m", check=False, timeout=240)
    (lab.evidence / "openshell-logs.txt").write_text(logs.stdout + logs.stderr)
    supervisor_log(lab)
    for name in lab.profiles():
        lab.command_record(
            f"profile-export-end-{name}",
            lab.cli("profile", "export", name, "-o", "yaml", check=False),
        )
    lab.snapshot("end")


# analysis

# OpenShell 0.1.12 stamps its log lines with epoch seconds: [1797352824.160].
STAMP_EPOCH = re.compile(r"^\[(\d{9,11}\.\d+)\]")
STAMP_ISO = re.compile(r"(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?Z")
STAMP_CLOCK = re.compile(r"\[(\d{2}):(\d{2}):(\d{2})\.(\d{3})\]")
NOTABLE = re.compile(
    r"(?i)placeholder|withheld|revoked|revocation|activat|superseded|stable credential"
)


def log_time(line: str, ref: float) -> float | None:
    """A log line's own time: OpenShell's epoch stamp, an ISO stamp, or a bracketed clock time
    on ``ref``'s day (UTC)."""
    found = STAMP_EPOCH.match(line)
    if found:
        return float(found[1])
    found = STAMP_ISO.search(line)
    if found:
        day = calendar.timegm(time.strptime(found[1], "%Y-%m-%d"))
        fraction = float("0." + found[5]) if found[5] else 0.0
        return day + int(found[2]) * 3600 + int(found[3]) * 60 + int(found[4]) + fraction
    found = STAMP_CLOCK.search(line)
    if found:
        seconds = int(found[1]) * 3600 + int(found[2]) * 60 + int(found[3]) + int(found[4]) / 1000
        day = ref - ref % 86400
        return min(
            (day - 86400 + seconds, day + seconds, day + 86400 + seconds),
            key=lambda t: abs(t - ref),
        )
    return None


def openshell_lines(path: Path, ref: float) -> list[dict[str, Any]]:
    """The sandbox's and gateway's log lines that matter here, each with its time."""
    found: list[dict[str, Any]] = []
    if not path.exists():
        return found
    for line in path.read_text(errors="replace").splitlines():
        when = log_time(line, ref)
        if when is None:
            continue
        if "CONFIG:DETECTED" in line or "config change detected" in line.lower():
            kind = "config"
        elif "generation is stale" in line:
            kind = "stale-close"
        elif NOTABLE.search(line) and " ALLOWED " not in line and "DNS mapped" not in line:
            kind = "notable"
        else:
            continue
        port = re.search(rf"{re.escape(HOST_ALIAS)}:(\d+)", line)
        found.append(
            {
                "t": when,
                "kind": kind,
                "port": int(port[1]) if port else None,
                "line": line[:400],
            }
        )
    return found


def leaves(value: Any, path: str = "") -> list[tuple[str, Any]]:
    if isinstance(value, dict):
        return [
            leaf
            for key, item in value.items()
            for leaf in leaves(item, f"{path}.{key}" if path else str(key))
        ]
    if isinstance(value, list):
        return [leaf for i, item in enumerate(value) for leaf in leaves(item, f"{path}[{i}]")]
    return [(path, value)]


WANTED = re.compile(r"(?i)(receipt|state|outcome|_time|revision|reason|status|result)")


def parse_time(text: Any) -> float | None:
    if not isinstance(text, str):
        return None
    with contextlib.suppress(ValueError):
        return datetime.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    return None


def update_brief(lab: Lab, name: str, at: float) -> dict[str, Any]:
    """The fields of an update's JSON that say what was saved and when it was applied."""
    found = lab.records(f"update-{name}")
    if not found:
        return {}
    value = found[-1]["value"]
    try:
        parsed = json.loads(value.get("stdout") or "")
    except ValueError:
        return {"exit": value.get("exit"), "stdout": (value.get("stdout") or "")[-600:]}
    brief: dict[str, Any] = {}
    for path, item in leaves(parsed):
        if WANTED.search(path.rsplit(".", 1)[-1]) and len(brief) < 60:
            brief[path] = item
            when = parse_time(item) if path.endswith("_time") else None
            if when is not None:
                brief[path + "+s"] = round(when - at, 2)
    return brief


def compress(rows: list[dict[str, Any]], keys: tuple[str, ...]) -> list[dict[str, Any]]:
    runs: list[dict[str, Any]] = []
    for row in rows:
        key = {k: row.get(k) for k in keys}
        if runs and {k: runs[-1].get(k) for k in keys} == key:
            runs[-1]["to"] = row["dt"]
            runs[-1]["n"] += 1
        else:
            runs.append({"from": row["dt"], "to": row["dt"], "n": 1, **key})
    return runs


def long_outcome(rows: list[dict[str, Any]], at: float, hi: float) -> dict[str, Any]:
    ends = ("stream-error", "stream-eof", "stream-complete", "stream-refused")
    opens = [r for r in rows if r["ev"] == "stream-open" and r["th"] <= at]
    last_open = opens[-1] if opens else None
    ended_before = last_open is not None and any(
        last_open["th"] <= r["th"] < at - 0.5 for r in rows if r["ev"] in ends
    )
    broke = [r for r in rows if r["ev"] in ends and at - 0.5 <= r["th"] <= hi]
    first = broke[0] if broke else None
    events = [r for r in rows if r["ev"] == "stream-event" and at < r["th"] <= hi]
    if first is not None:
        events = [r for r in events if r["th"] < first["th"]]
    reopened = None
    if first is not None:
        reopened = next(
            (r for r in rows if r["ev"] == "stream-open" and r["th"] > first["th"]), None
        )
    return {
        "open_across": last_open is not None and not ended_before,
        "seen_at_open": last_open.get("seen") if last_open else None,
        "closed": first is not None,
        "after_s": round(first["th"] - at, 2) if first else None,
        "error": (first.get("error") or first["ev"]) if first else None,
        "detail": first.get("detail") if first else None,
        "events_after_before_close": len(events),
        "seen_in_events_after": sorted({str(r.get("seen")) for r in events}),
        "last_event_after_s": round(events[-1]["th"] - at, 1) if events else None,
        "reopened_after_s": round(reopened["th"] - at, 2) if reopened else None,
        "reopened_seen": reopened.get("seen") if reopened else None,
    }


def ka_outcome(
    rows: list[dict[str, Any]],
    at: float,
    hi: float,
    new: str | None,
    old: str | None,
    applied: float | None,
) -> dict[str, Any]:
    """A keep-alive connection open at the update: what its requests carried, when it was
    closed, and what its successor carried."""
    pings = [r for r in rows if r["ev"] in ("ping", "ping-error", "ka-connect", "ka-peer-close")]
    before = [r for r in pings if r["ev"] == "ping" and r["th"] < at and r.get("status") == 200]
    last = before[-1] if before else None
    lp = last.get("lp") if last else None
    open_at_update = last is not None and not any(
        last["th"] < r["th"] < at and r["ev"] != "ping" for r in pings
    )
    after = [r for r in pings if at <= r["th"] <= hi]
    reconnect = next((r for r in after if r["ev"] == "ka-connect"), None)
    cut = reconnect["th"] if reconnect else hi + 1
    on_it = [r for r in after if r["ev"] == "ping" and r.get("lp") == lp and r["th"] < cut]
    peer = next((r for r in after if r["ev"] == "ka-peer-close" and r["th"] < cut), None)
    failure = next(
        (
            r
            for r in after
            if r["ev"] == "ping-error" or (r["ev"] == "ping" and r.get("status") != 200)
        ),
        None,
    )
    good = [r for r in after if r["ev"] == "ping" and r.get("status") == 200]
    first_new = next((r for r in good if new is not None and r.get("seen") == new), None)
    table = [
        {"dt": round(r["th"] - at, 1), "ev": r["ev"], "seen": r.get("seen"), "how": r.get("how")}
        for r in after
    ]
    return {
        "established": {"lp": lp, "seen": last.get("seen"), "dt": round(last["th"] - at, 1)}
        if last
        else None,
        "open_at_update": open_at_update,
        "requests_on_it": [
            {"dt": round(r["th"] - at, 1), "seen": r.get("seen"), "status": r.get("status")}
            for r in on_it
        ],
        "peer_closed_after_s": round(peer["th"] - at, 2) if peer else None,
        "peer_close_how": peer.get("how") if peer else None,
        "first_failure": {
            "after_s": round(failure["th"] - at, 1),
            "ev": failure["ev"],
            "status": failure.get("status"),
            "error": failure.get("error"),
            "detail": failure.get("detail") or failure.get("body"),
        }
        if failure
        else None,
        "reconnected_after_s": round(reconnect["th"] - at, 1) if reconnect else None,
        "first_new_after_s": round(first_new["th"] - at, 1) if first_new else None,
        "first_new_on_it": first_new is not None
        and first_new.get("lp") == lp
        and first_new["th"] < cut,
        "old_after_apply": sum(
            1
            for r in good
            if old is not None
            and applied is not None
            and r["th"] > applied
            and r.get("seen") == old
        ),
        "values_after": dict(collections.Counter(str(r.get("seen")) for r in good)),
        "runs": compress(table, ("ev", "seen", "how")),
    }


def fresh_outcome(
    rows: list[dict[str, Any]],
    at: float,
    hi: float,
    new: str | None,
    old: str | None,
    applied: float | None,
) -> dict[str, Any]:
    after = [r for r in rows if r["ev"] in ("ping", "ping-error") and at <= r["th"] <= hi]
    good = [r for r in after if r["ev"] == "ping" and r.get("status") == 200]
    first_new = next((r for r in good if new is not None and r.get("seen") == new), None)
    olds = [r for r in good if old is not None and r.get("seen") == old]
    bad = [r for r in after if r not in good]
    table = [{"dt": round(r["th"] - at, 1), "ev": r["ev"], "seen": r.get("seen")} for r in after]
    return {
        "requests": len(after),
        "errors": len(bad),
        "first_error": {
            "after_s": round(bad[0]["th"] - at, 1),
            "error": bad[0].get("error") or bad[0].get("status"),
            "detail": bad[0].get("detail") or bad[0].get("body"),
        }
        if bad
        else None,
        "first_new_after_s": round(first_new["th"] - at, 1) if first_new else None,
        "last_old_after_s": round(olds[-1]["th"] - at, 1) if olds else None,
        "old_after_first_new": sum(1 for r in olds if first_new and r["th"] > first_new["th"]),
        "old_after_apply": sum(1 for r in olds if applied is not None and r["th"] > applied),
        "values": dict(collections.Counter(str(r.get("seen")) for r in good)),
        "runs": compress(table, ("ev", "seen")),
    }


def upstream_window(upstream: list[dict[str, Any]], at: float, hi: float) -> dict[str, Any]:
    """What the upstream received around an update, by role and value, and which of its
    established connections ended."""
    delivered: dict[str, dict[str, dict[str, Any]]] = {}
    for r in upstream:
        if r.get("ev") != "request" or not at - 5 <= r["t"] <= hi:
            continue
        for header, value in (r.get("seen") or {}).items():
            if value == "none":
                continue
            dt = round(r["t"] - at, 2)
            entry = delivered.setdefault(r["role"], {}).setdefault(
                f"{header}={value}", {"first": dt, "last": dt, "n": 0}
            )
            entry["last"] = dt
            entry["n"] += 1
    ends = [
        {
            "role": r.get("role"),
            "conn": r.get("conn"),
            "ev": r["ev"],
            "after_s": round(r["t"] - at, 2),
            "lived": r.get("lived"),
            "how": r.get("how") or r.get("error"),
        }
        for r in upstream
        if at - 0.5 <= r["t"] <= hi
        and (
            r.get("ev") in ("stream-broken", "stream-peer-close")
            or (r.get("ev") == "conn-close" and (r.get("lived") or 0) >= 3)
        )
    ]
    return {"delivered": delivered, "ended": ends}


def placeholder_table(
    start: dict[str, Any], processes: list[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    entries = []
    if start:
        entries.append(
            {
                "process": "client (running)",
                "t": start.get("t"),
                "placeholders": start.get("placeholders") or {},
            }
        )
    for item in processes:
        probe = item.get("probe") or {}
        entries.append(
            {
                "process": item["name"],
                "t": item.get("t"),
                "placeholders": probe.get("placeholders") or {},
            }
        )
    table: dict[str, dict[str, Any]] = {}
    for key in FAMILIES:
        pairs = [
            (entry["process"], (entry["placeholders"].get(key) or {}).get("sha256_16"))
            for entry in entries
        ]
        distinct = sorted({value for _, value in pairs if value})
        first = next(
            (entry["placeholders"][key] for entry in entries if entry["placeholders"].get(key)),
            None,
        )
        table[key] = {
            "processes": len(pairs),
            "distinct": len(distinct),
            "missing": [process for process, value in pairs if not value],
            "by_process": [[process, (value or "")[:8]] for process, value in pairs],
            "form": {"length": first.get("length"), "shape": first.get("shape")} if first else None,
        }
    return table


def baseline(rows: list[dict[str, Any]], first: float) -> dict[str, Any]:
    out = {}
    for probe in PROBES:
        mine = [r for r in rows if r.get("probe") == probe.name and r["th"] < first]
        good = [
            r
            for r in mine
            if r.get("ev") in ("ping", "stream-open", "stream-event")
            and r.get("status", 200) == 200
        ]
        bad = [
            r
            for r in mine
            if r.get("ev") in ("ping-error", "stream-error", "stream-refused", "stream-eof")
            or (r.get("ev") == "ping" and r.get("status") != 200)
        ]
        out[probe.name] = {
            "ok": len(good),
            "errors": len(bad),
            "seen": sorted({str(r.get("seen")) for r in good if r.get("seen")}),
            "first_error": {
                "ev": bad[0]["ev"],
                "error": bad[0].get("error") or bad[0].get("status"),
                "detail": bad[0].get("detail") or bad[0].get("body"),
            }
            if bad
            else None,
        }
    return out


def providers_brief(lab: Lab) -> dict[str, Any]:
    """Each snapshot's providers: their keys, revisions and expiries, as the listing names them."""
    out: dict[str, Any] = {}
    for record in read_jsonl(lab.evidence / "records.jsonl"):
        if not str(record.get("name", "")).startswith("snapshot:"):
            continue
        try:
            listing = json.loads(record["value"]["providers"]["out"] or "{}")
        except (KeyError, TypeError, ValueError):
            continue
        brief = {}
        for item in listing.get("providers") or []:
            name = item.get("name") or (item.get("metadata") or {}).get("name")
            values = leaves(item)
            brief[str(name)] = {
                "keys": sorted(
                    {
                        str(v)
                        for _, v in values
                        if isinstance(v, str) and re.fullmatch(r"F22_[A-Z_]+", v)
                    }
                    | {key for path, _ in values for key in re.findall(r"\b(F22_[A-Z_]+)\b", path)}
                ),
                "versions": {
                    path: v
                    for path, v in values
                    if re.search(r"(?i)(resource_version|revision|generation|expires)", path)
                },
            }
        out[record["name"].removeprefix("snapshot:")] = brief
    return out


def analyze(lab: Lab) -> dict[str, Any]:
    timeline = read_jsonl(lab.evidence / "timeline.jsonl")
    events = [r for r in timeline if r.get("ev") == "event"]
    upstream = read_jsonl(lab.logs / "upstream.jsonl")
    guest = lab.evidence / "client-guest.jsonl"
    rows = read_jsonl(guest) if guest.exists() and guest.stat().st_size else follow(lab)
    offsets = sorted(
        r["st"] - r["t"]
        for r in rows
        if isinstance(r.get("st"), int | float) and isinstance(r.get("t"), int | float)
    )
    offset = offsets[len(offsets) // 2] if offsets else 0.0
    for row in rows:
        row["th"] = row["t"] + offset
    observe_s = lab.timing["observe"]
    ref = events[0]["t"] if events else now()
    # The supervisor's own log when there is one: it is whole, and the same lines.
    kept = supervisor_log(lab)
    lines = openshell_lines(kept or lab.evidence / "openshell-logs.txt", ref)
    roles = {lab.ports[role]: role for role in ROLES}
    processes = read_jsonl(lab.evidence / "probes.jsonl")
    start = next((r for r in rows if r.get("ev") == "client-start"), {})
    summary: dict[str, Any] = {
        "log_source": (kept or lab.evidence / "openshell-logs.txt").name,
        "clock_offset_s": round(offset, 3),
        "offset_samples": len(offsets),
        "client_start": {k: start.get(k) for k in ("pid", "python", "ssl")},
        "placeholders": placeholder_table(start, processes),
        "baseline": baseline(rows, ref),
        "events": [],
    }
    windows = []
    for item in events:
        at = item["t"]
        hi = at + observe_s
        windows.append((at - 0.5, hi))
        near = [line for line in lines if at - 1 <= line["t"] <= at + 40]
        config = next((line for line in near if line["kind"] == "config"), None)
        applied = config["t"] if config else None
        stale: dict[str, list[float]] = {}
        for line in near:
            if line["kind"] == "stale-close":
                where = roles.get(line["port"], str(line["port"]))
                stale.setdefault(where, []).append(round(line["t"] - at, 2))
        outcome: dict[str, Any] = {
            "name": item["name"],
            "provider": item["provider"],
            "key": item["key"],
            "stable": item.get("stable"),
            "at": stamp(at),
            "old": item["old"],
            "new": item["new"],
            "exit": item.get("exit"),
            "expires_at": item.get("expires_at"),
            "command_took_s": round(item["returned_at"] - at, 2),
            "applied_after_s": round(applied - at, 2) if applied else None,
            "config_lines": [
                f"+{line['t'] - at:.2f} {line['line'][:300]}"
                for line in near
                if line["kind"] in ("config", "stale-close")
            ][:30],
            "notable_lines": [
                f"+{line['t'] - at:.2f} {line['line'][:300]}"
                for line in near
                if line["kind"] == "notable"
            ][:30],
            "stale_closes": stale,
            "update": update_brief(lab, item["name"], at),
            "probes": {},
            "upstream": upstream_window(upstream, at, hi),
        }
        for probe in PROBES:
            mine = [r for r in rows if r.get("probe") == probe.name]
            changed = probe.key == item["key"]
            new, old = (item["new"], item["old"]) if changed else (None, None)
            if probe.kind == "long":
                outcome["probes"][probe.name] = long_outcome(mine, at, hi)
            elif probe.kind == "ka":
                outcome["probes"][probe.name] = ka_outcome(mine, at, hi, new, old, applied)
            else:
                outcome["probes"][probe.name] = fresh_outcome(mine, at, hi, new, old, applied)
        summary["events"].append(outcome)

    def outside(t: float) -> bool:
        return not any(lo <= t <= hi for lo, hi in windows)

    summary["breaks_outside_events"] = [
        {"probe": r.get("probe"), "at": stamp(r["th"]), "ev": r["ev"], "error": r.get("error")}
        for r in rows
        if r.get("ev") in ("stream-error", "stream-eof", "ping-error", "ka-peer-close")
        and r["th"] >= ref - 60
        and outside(r["th"])
    ]
    summary["upstream_ends_outside_events"] = [
        {"role": r.get("role"), "at": stamp(r["t"]), "ev": r["ev"], "how": r.get("how")}
        for r in upstream
        if r.get("ev") in ("stream-broken", "stream-peer-close")
        and r["t"] >= ref - 60
        and outside(r["t"])
    ]
    summary["providers"] = providers_brief(lab)
    summary["new_processes"] = processes
    (lab.evidence / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary


def render(summary: dict[str, Any]) -> str:
    lines = [
        f"guest clock offset {summary['clock_offset_s']} s ({summary['offset_samples']} samples)",
        "placeholders:",
    ]
    for key, value in summary["placeholders"].items():
        lines.append(
            f"  {key:17} {value['distinct']} distinct in {value['processes']} processes; "
            f"missing {value['missing']}; form {value['form']}"
        )
        lines.append(f"    {value['by_process']}")
    lines.append("baseline:")
    for probe, value in summary["baseline"].items():
        lines.append(f"  {probe:18} ok {value['ok']} errors {value['errors']} seen {value['seen']}")
    for item in summary["events"]:
        lines.append(
            f"\n{item['name']} {item['provider']} {item['key']} at {item['at']}: {item['old']} -> "
            f"{item['new']} (exit {item['exit']}, took {item['command_took_s']} s, applied "
            f"+{item['applied_after_s']} s, expiry {item['expires_at']})"
        )
        lines.append(f"  stale closes: {item['stale_closes']}")
        for probe, value in item["probes"].items():
            if probe.startswith("long-"):
                state = (
                    f"CLOSED +{value['after_s']} s ({value['error']}), reopened "
                    f"+{value['reopened_after_s']} s with {value['reopened_seen']}"
                    if value["closed"]
                    else f"kept ({value['events_after_before_close']} events after, last "
                    f"+{value['last_event_after_s']} s, {value['seen_in_events_after']})"
                )
                if not value["open_across"]:
                    state += " [not open across the update]"
                lines.append(f"  {probe:18} {state}")
            elif probe.startswith("ka-"):
                established = value["established"] or {}
                failure = value["first_failure"]
                lines.append(
                    f"  {probe:18} had {established.get('seen')} (open {value['open_at_update']}); "
                    f"on it after: {[(r['dt'], r['seen']) for r in value['requests_on_it']]}; "
                    f"peer closed +{value['peer_closed_after_s']} s ({value['peer_close_how']}); "
                    f"failure {(failure['after_s'], failure['error']) if failure else None}; "
                    f"reconnect +{value['reconnected_after_s']}; first new "
                    f"+{value['first_new_after_s']} on it {value['first_new_on_it']}; "
                    f"old after apply {value['old_after_apply']}; {value['values_after']}"
                )
            else:
                lines.append(
                    f"  {probe:18} first new +{value['first_new_after_s']} s, last old "
                    f"+{value['last_old_after_s']} s, old after first new "
                    f"{value['old_after_first_new']}, old after apply {value['old_after_apply']}, "
                    f"errors {value['errors']}; {value['values']}"
                )
        lines.append(f"  upstream ended: {item['upstream']['ended']}")
    lines.append(f"\nbreaks outside events: {summary['breaks_outside_events']}")
    lines.append(f"upstream ends outside events: {summary['upstream_ends_outside_events']}")
    return "\n".join(lines)


# cleanup


def unit_processes(lab: Lab) -> dict[int, tuple[str, str]]:
    found: dict[int, tuple[str, str]] = {}
    for unit in lab.unit_names():
        group = run(
            ["systemctl", "--user", "show", "--property=ControlGroup", "--value", unit], check=False
        ).stdout.strip()
        if not group:
            continue
        for procs in (Path("/sys/fs/cgroup") / group.lstrip("/")).rglob("cgroup.procs"):
            with contextlib.suppress(OSError):
                for text in procs.read_text().splitlines():
                    pid = int(text)
                    with contextlib.suppress(OSError):
                        started = (
                            Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
                        )
                        command = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ")
                        found[pid] = (started, command.decode(errors="replace"))
    return found


def alive(pid: int, started: str) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except OSError:
        return False
    return stat[19] == started and stat[0] != "Z"


def ancestors() -> set[int]:
    """This process and its parents, whose command lines may name the lab root."""
    found: set[int] = set()
    pid = os.getpid()
    while pid > 1 and pid not in found:
        found.add(pid)
        try:
            pid = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            break
    return found


def lab_processes(lab: Lab) -> list[int]:
    """Processes of this user whose command line names the lab root (any unit, any parent)."""
    mine = []
    needle = str(lab.root).encode()
    skip = ancestors()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) in skip:
            continue
        with contextlib.suppress(OSError):
            if entry.stat().st_uid == os.getuid() and needle in (entry / "cmdline").read_bytes():
                mine.append(int(entry.name))
    return mine


def sanitize(text: str, lab: Lab) -> str:
    text = text.replace(str(lab.root), "$LAB").replace(str(repo()), "$REPO")
    text = text.replace(str(home()), "~")
    return re.sub(rf"/tmp/os-{os.getuid()}-[^\s\"',;:/]+", "/tmp/os-<driver>", text)


def export(lab: Lab, target_parent: Path) -> Path:
    target = target_parent / (EVIDENCE_PREFIX + lab.root.name.removeprefix("ss-f22-"))
    target.mkdir(mode=0o700)
    sources = [
        lab.root / "identity.json",
        *sorted(lab.evidence.glob("*")),
        lab.logs / "upstream.jsonl",
        lab.logs / "upstream.log",
        lab.logs / "client.log",
        lab.logs / "gateway.log",
        lab.files / "policy.yaml",
        *sorted(lab.files.glob("profile-*.yaml")),
        lab.root / "gateway.toml",
    ]
    hashes = {}
    for source in sources:
        if not source.is_file():
            continue
        text = sanitize(source.read_text(errors="replace"), lab)
        if len(text) > 8_000_000:
            text = "(earlier lines not exported)\n" + text[-8_000_000:]
        if "PRIVATE KEY" in text:
            raise RuntimeError(f"{source.name} holds key material; not exported")
        name = source.name if source.parent != lab.logs else "log-" + source.name
        private(target / name, text)
        hashes[name] = hashlib.sha256(text.encode()).hexdigest()
    private(target / "SHA256.json", json.dumps(hashes, indent=2) + "\n")
    return target


def cleanup(lab: Lab, export_to: Path | None) -> None:
    receipt: dict[str, Any] = {"lab": lab.root.name, "started": iso(now())}
    processes = unit_processes(lab)
    driver_dirs = {
        Path(match)
        for _, command in processes.values()
        for match in re.findall(rf"/tmp/os-{os.getuid()}-[^/\s,;:]+", command)
    }
    run(["systemctl", "--user", "stop", f"{lab.prefix}-client.service"], check=False, timeout=60)
    gateway = f"{lab.prefix}-gateway.service"
    if lab.unit_state(gateway) == "active":
        if (lab.evidence / "timeline.jsonl").exists() and not (
            lab.evidence / "summary.json"
        ).exists():
            with contextlib.suppress(Exception):
                collect(lab)
                analyze(lab)
        owned = json.loads((lab.root / "owned-sandboxes.json").read_text())
        current = {item.get("name"): item.get("id") for item in lab.sandboxes()}
        unknown = set(current) - set(owned)
        if unknown:
            raise SystemExit(f"unrecorded sandboxes on the lab gateway: {sorted(unknown)}")
        for name in current:
            lab.cli("sandbox", "delete", name, timeout=180)
        wait_for(lambda: not lab.sandboxes(), 300, "the sandboxes' deletion", 2)
        receipt["sandboxes_deleted"] = sorted(current)
        receipt["gateway_empty"] = True
    else:
        receipt["gateway_empty"] = "gateway not running: its VMs ended with its unit"
    for suffix in ("gateway", "upstream"):
        run(
            ["systemctl", "--user", "stop", f"{lab.prefix}-{suffix}.service"],
            check=False,
            timeout=150,
        )
    wait_for(lambda: not any(port_open(port) for port in lab.ports.values()), 60, "the lab's ports")
    wait_for(
        lambda: not any(alive(pid, started) for pid, (started, _) in processes.items()),
        60,
        "the units' processes",
    )
    wait_for(lambda: not lab_processes(lab), 60, "processes naming the lab root")
    try:
        wait_for(lambda: not any(path.exists() for path in driver_dirs), 60, "driver directories")
    except TimeoutError:
        left = sorted(str(path) for path in driver_dirs if path.exists())
        raise SystemExit(
            f"driver directories remain, left in place for inspection: {left}"
        ) from None
    units = {name: lab.unit_state(name) for name in lab.unit_names()}
    if any(state in ("active", "activating", "deactivating") for state in units.values()):
        raise SystemExit(f"units still running: {units}")
    listed = run(
        ["systemctl", "--user", "list-units", "--all", "--no-legend", "--plain", f"{lab.prefix}-*"],
        check=False,
    ).stdout.strip()
    receipt.update(
        {
            "unit_states": units,
            "units_listed": listed,
            "unit_process_count": len(processes),
            "driver_directory_count": len(driver_dirs),
            "ports_closed": True,
            "processes_gone": True,
            "driver_directories_gone": True,
        }
    )
    private(lab.evidence / "cleanup.json", json.dumps(receipt, indent=2) + "\n")
    if export_to is not None:
        target = export(lab, export_to)
        print(f"evidence: {target}", flush=True)
    identity = json.loads((lab.root / "identity.json").read_text())
    if identity != lab.identity:
        raise SystemExit("the lab root's identity changed: not removing it")
    shutil.rmtree(lab.root)
    if lab.root.exists():
        raise SystemExit(f"{lab.root} remains")
    print(json.dumps({**receipt, "root_removed": True}, indent=2), flush=True)


# ---------------------------------------------------------------------------- the fake


class Upstream(http.server.ThreadingHTTPServer):
    """One role's listener: TLS is completed in the connection's own thread."""

    daemon_threads = True

    def __init__(self, address: tuple[str, int], handler: Any, context: ssl.SSLContext | None):
        self.context = context
        super().__init__(address, handler)

    def get_request(self) -> tuple[socket.socket, Any]:
        sock, address = self.socket.accept()
        if self.context is not None:
            sock = self.context.wrap_socket(sock, server_side=True, do_handshake_on_connect=False)
        return sock, address

    def handle_error(self, request: Any, client_address: Any) -> None:
        error = sys.exc_info()[1]
        self.log(
            ev="handler-error", role=self.role, error=type(error).__name__, detail=str(error)[:200]
        )

    role = ""
    log: JsonLog


def serve_upstream(lab: Lab) -> None:
    """HTTPS (or HTTP) listeners for each role, logging each connection and request with the
    values of Authorization and X-F22-Key it carried; /stream and the MCP tool ``slow`` hold a
    response open and notice at once when the proxy closes the connection."""
    log = JsonLog(lab.logs / "upstream.jsonl")
    context = None
    if lab.identity["scheme"] == "https":
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        tls = lab.root / "upstream-tls"
        context.load_cert_chain(tls / "server.pem", tls / "server-key.pem")
    counter = itertools.count(1)
    counter_lock = threading.Lock()

    def next_conn() -> int:
        with counter_lock:
            return next(counter)

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "f22-upstream"
        sys_version = ""
        timeout = 900
        role = ""

        def setup(self) -> None:
            self.conn = next_conn()
            self.count = 0
            self.opened = now()
            if isinstance(self.request, ssl.SSLSocket):
                self.request.settimeout(30)
                try:
                    self.request.do_handshake()
                except OSError as error:
                    log(
                        ev="tls-failed",
                        role=self.role,
                        conn=self.conn,
                        error=type(error).__name__,
                        detail=str(error)[:200],
                    )
                    raise
            super().setup()
            log(ev="conn-open", role=self.role, conn=self.conn, peer=self.client_address[1])

        def finish(self) -> None:
            with contextlib.suppress(OSError):
                super().finish()
            log(
                ev="conn-close",
                role=self.role,
                conn=self.conn,
                requests=self.count,
                lived=round(now() - self.opened, 2),
            )

        def log_message(self, format: str, *args: Any) -> None:
            return

        def begin(self, **extra: Any) -> tuple[int, dict[str, str]]:
            self.count += 1
            seen = {name: label(self.headers.get(name)) for name in SEEN_HEADERS}
            log(
                ev="request",
                role=self.role,
                conn=self.conn,
                req=self.count,
                method=self.command,
                path=self.path,
                seen=seen,
                **extra,
            )
            return self.count, seen

        def json_reply(self, status: int, body: Any, headers: tuple[tuple[str, str], ...] = ()):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            for key, value in headers:
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(data)

        def chunk(self, text: str) -> None:
            data = text.encode()
            self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")

        def pause(self, seconds: float) -> str | None:
            """Wait between events, or return how the peer (the proxy) ended the connection."""
            end = time.monotonic() + seconds
            while True:
                remaining = end - time.monotonic()
                if remaining <= 0:
                    return None
                readable, _, _ = select.select([self.connection], [], [], remaining)
                if readable:
                    how = peer_state(self.connection)
                    if how is not None:
                        return how

        def stream(
            self,
            req: int,
            seen: dict[str, str],
            seconds: float,
            interval: float,
            rpc_id: Any = None,
            token: Any = None,
        ) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("X-F22-Conn", str(self.conn))
            for name, value in seen.items():
                self.send_header(f"X-F22-Seen-{name}", value)
            self.end_headers()
            started = now()
            log(ev="stream-open", role=self.role, conn=self.conn, req=req, seen=seen)
            seq = 0
            try:
                while now() - started < seconds:
                    seq += 1
                    point = {"seq": seq, "conn": self.conn, "st": now(), "seen": seen}
                    if rpc_id is None:
                        self.chunk(f"id: {seq}\ndata: {json.dumps(point)}\n\n")
                    else:
                        note = {
                            "jsonrpc": "2.0",
                            "method": "notifications/progress",
                            "params": {
                                "progressToken": token,
                                "progress": seq,
                                "message": json.dumps(point),
                            },
                        }
                        self.chunk(f"event: message\ndata: {json.dumps(note)}\n\n")
                    how = self.pause(interval)
                    if how is not None:
                        log(
                            ev="stream-peer-close",
                            role=self.role,
                            conn=self.conn,
                            seq=seq,
                            lived=round(now() - started, 2),
                            how=how,
                        )
                        self.close_connection = True
                        return
                if rpc_id is None:
                    self.chunk('data: {"end": true}\n\n')
                else:
                    done = {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "result": {"content": [{"type": "text", "text": "done"}]},
                    }
                    self.chunk(f"event: message\ndata: {json.dumps(done)}\n\n")
                self.wfile.write(b"0\r\n\r\n")
                log(
                    ev="stream-end",
                    role=self.role,
                    conn=self.conn,
                    seq=seq,
                    lived=round(now() - started, 2),
                )
            except (OSError, ValueError) as error:
                log(
                    ev="stream-broken",
                    role=self.role,
                    conn=self.conn,
                    seq=seq,
                    lived=round(now() - started, 2),
                    error=type(error).__name__,
                    detail=str(error)[:200],
                )
                self.close_connection = True

        def do_GET(self) -> None:
            url = urllib.parse.urlsplit(self.path)
            query = dict(urllib.parse.parse_qsl(url.query))
            req, seen = self.begin(probe=query.get("probe"))
            if url.path == "/ping":
                self.json_reply(
                    200,
                    {"conn": self.conn, "req": req, "seen": seen, "st": now(), "role": self.role},
                )
            elif url.path == "/stream":
                self.stream(
                    req, seen, float(query.get("seconds", 600)), float(query.get("interval", 2))
                )
            else:
                self.json_reply(404, {"error": "not found"})

        def do_DELETE(self) -> None:
            self.begin()
            self.json_reply(200, {})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                message = json.loads(raw or b"{}")
            except ValueError:
                message = {}
            method = message.get("method")
            params = message.get("params") or {}
            tool = params.get("name") if method == "tools/call" else None
            req, seen = self.begin(
                rpc=method,
                tool=tool,
                session=self.headers.get("Mcp-Session-Id"),
                version=self.headers.get("MCP-Protocol-Version"),
            )
            if self.path != "/mcp" or not method:
                self.json_reply(404, {"error": "not found"})
                return
            rpc_id = message.get("id")
            if rpc_id is None:
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            def result(value: Any, headers: tuple[tuple[str, str], ...] = ()) -> None:
                self.json_reply(200, {"jsonrpc": "2.0", "id": rpc_id, "result": value}, headers)

            if method == "initialize":
                result(
                    {
                        "protocolVersion": MCP_VERSION,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "f22-fake", "version": "1"},
                    },
                    (("Mcp-Session-Id", secrets.token_hex(8)),),
                )
            elif method == "ping":
                result({})
            elif method == "tools/list":
                schema = {"type": "object", "properties": {}}
                result(
                    {
                        "tools": [
                            {
                                "name": "slow",
                                "description": "Streams progress",
                                "inputSchema": schema,
                            },
                            {
                                "name": "whoami",
                                "description": "Says what arrived",
                                "inputSchema": schema,
                            },
                        ]
                    }
                )
            elif method == "tools/call" and tool == "whoami":
                text = json.dumps({"conn": self.conn, "req": req, "seen": seen, "st": now()})
                result({"content": [{"type": "text", "text": text}], "isError": False})
            elif method == "tools/call" and tool == "slow":
                arguments = params.get("arguments") or {}
                self.stream(
                    req,
                    seen,
                    float(arguments.get("seconds", 600)),
                    float(arguments.get("interval", 2)),
                    rpc_id,
                    (params.get("_meta") or {}).get("progressToken"),
                )
            else:
                self.json_reply(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "error": {"code": -32601, "message": "not found"},
                    },
                )

    for role in ROLES:
        handler = type(f"Handler_{role}", (Handler,), {"role": role})
        server = Upstream(("127.0.0.1", lab.ports[role]), handler, context)
        server.role = role
        server.log = log
        threading.Thread(target=server.serve_forever, daemon=True).start()
    log(
        ev="upstream-start",
        scheme=lab.identity["scheme"],
        ports={role: lab.ports[role] for role in ROLES},
    )
    threading.Event().wait()


# ---------------------------------------------------------------------------- the guest


class Guest:
    """The sandbox side: long calls, keep-alive and fresh pings, each logged as it happens,
    with the placeholders the process was started with."""

    def __init__(self, config: dict[str, Any], log_path: str, *, echo: bool) -> None:
        self.config = config
        self.timing = config["timing"]
        self.log = JsonLog(Path(log_path), echo=echo)
        self.stop = threading.Event()
        self.context = ssl.create_default_context() if config["scheme"] == "https" else None
        self.values = {key: os.environ.get(key) for key in FAMILIES}

    def placeholders(self) -> dict[str, Any]:
        return {key: describe(value) for key, value in self.values.items()}

    def headers(self, probe: Probe) -> dict[str, str]:
        placeholder = self.values.get(probe.key) if probe.key else None
        if placeholder is None:
            return {}
        if probe.header == AUTHORIZATION:
            return {"Authorization": f"Bearer {placeholder}"}
        return {probe.header: placeholder}

    def connect(self, role: str, timeout: float) -> http.client.HTTPConnection:
        port = self.config["ports"][role]
        host = self.config["host"]
        if self.context is not None:
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                host, port, timeout=timeout, context=self.context
            )
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.connect()
        return conn

    @staticmethod
    def local(conn: http.client.HTTPConnection | None) -> int | None:
        sock = conn.sock if conn is not None else None
        if sock is None:
            return None
        with contextlib.suppress(OSError):
            return int(sock.getsockname()[1])
        return None

    def mcp_post(
        self,
        conn: http.client.HTTPConnection,
        body: Any,
        headers: dict[str, str],
        session: str | None,
    ) -> http.client.HTTPResponse:
        sent = {
            **headers,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if session:
            sent["Mcp-Session-Id"] = session
            sent["MCP-Protocol-Version"] = MCP_VERSION
        conn.request("POST", "/mcp", body=json.dumps(body), headers=sent)
        return conn.getresponse()

    def mcp_initialize(
        self, conn: http.client.HTTPConnection, headers: dict[str, str]
    ) -> str | None:
        hello = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "f22-client", "version": "1"},
            },
        }
        response = self.mcp_post(conn, hello, headers, None)
        data = response.read()
        if response.status != 200:
            raise RuntimeError(f"initialize answered {response.status}: {data[:300]!r}")
        session = response.getheader("Mcp-Session-Id")
        done = self.mcp_post(
            conn, {"jsonrpc": "2.0", "method": "notifications/initialized"}, headers, session
        )
        data = done.read()
        if done.status not in (200, 202):
            raise RuntimeError(f"initialized answered {done.status}: {data[:300]!r}")
        return session

    def interval(self, probe: Probe) -> float:
        if probe.kind == "long":
            return self.timing["stream_interval"]
        if probe.kind == "ka":
            return self.timing["mcp_interval" if probe.mcp else "keepalive_interval"]
        if probe.key == STABLE_KEY:
            return self.timing["fresh_stable_interval"]
        return self.timing["fresh_interval"]

    def long_call(self, probe: Probe) -> None:
        seconds = self.config["duration"]
        interval = self.interval(probe)
        headers = self.headers(probe)
        while not self.stop.is_set():
            conn = None
            events = 0
            last = None
            lp = None
            try:
                conn = self.connect(probe.role, 60)
                lp = self.local(conn)
                if probe.mcp:
                    session = self.mcp_initialize(conn, headers)
                    call = {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "slow",
                            "arguments": {"seconds": seconds, "interval": interval},
                            "_meta": {"progressToken": f"{probe.name}-{secrets.token_hex(3)}"},
                        },
                    }
                    response = self.mcp_post(conn, call, headers, session)
                else:
                    query = f"/stream?seconds={seconds}&interval={interval}&probe={probe.name}"
                    conn.request("GET", query, headers={**headers, "Accept": "text/event-stream"})
                    response = conn.getresponse()
                kind = response.getheader("Content-Type") or ""
                self.log(
                    probe=probe.name,
                    ev="stream-open",
                    status=response.status,
                    lp=lp,
                    conn=response.getheader("X-F22-Conn"),
                    seen=response.getheader(f"X-F22-Seen-{probe.header}"),
                    type=kind,
                )
                if response.status != 200 or "event-stream" not in kind:
                    self.log(
                        probe=probe.name,
                        ev="stream-refused",
                        status=response.status,
                        body=response.read(400).decode(errors="replace"),
                    )
                else:
                    while not self.stop.is_set():
                        line = response.readline()
                        if not line:
                            self.log(
                                probe=probe.name, ev="stream-eof", events=events, last=last, lp=lp
                            )
                            break
                        if not line.startswith(b"data: "):
                            continue
                        message = json.loads(line[6:])
                        if probe.mcp:
                            if "result" in message:
                                self.log(
                                    probe=probe.name, ev="stream-complete", events=events, lp=lp
                                )
                                break
                            point = json.loads(message["params"]["message"])
                        else:
                            if message.get("end"):
                                self.log(
                                    probe=probe.name, ev="stream-complete", events=events, lp=lp
                                )
                                break
                            point = message
                        events += 1
                        last = point.get("seq")
                        self.log(
                            probe=probe.name,
                            ev="stream-event",
                            seq=last,
                            st=point.get("st"),
                            conn=point.get("conn"),
                            seen=(point.get("seen") or {}).get(probe.header),
                            lp=lp,
                        )
            except Exception as error:
                self.log(
                    probe=probe.name,
                    ev="stream-error",
                    error=type(error).__name__,
                    detail=str(error)[:200],
                    events=events,
                    last=last,
                    lp=lp,
                )
            finally:
                if conn is not None:
                    conn.close()
            self.stop.wait(3)

    def idle(self, probe: Probe, conn: http.client.HTTPConnection, seconds: float) -> None:
        """Wait on an idle keep-alive connection, noting when its peer, the proxy, closes it."""
        sock = conn.sock
        lp = self.local(conn)
        end = time.monotonic() + seconds
        while sock is not None and not self.stop.is_set():
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            try:
                readable, _, _ = select.select([sock], [], [], min(remaining, 0.25))
            except (OSError, ValueError):
                break
            if readable:
                how = peer_state(sock)
                if how is not None:
                    self.log(probe=probe.name, ev="ka-peer-close", how=how, lp=lp)
                    break
        self.stop.wait(max(end - time.monotonic(), 0))

    def pings(self, probe: Probe) -> None:
        fresh = probe.kind == "fresh"
        interval = self.interval(probe)
        headers = self.headers(probe)
        conn = None
        session = None
        number = 10
        while not self.stop.is_set():
            lp = None
            try:
                if conn is None:
                    conn = self.connect(probe.role, 30)
                    if probe.mcp:
                        session = self.mcp_initialize(conn, headers)
                    if not fresh:
                        self.log(probe=probe.name, ev="ka-connect", lp=self.local(conn))
                lp = self.local(conn)
                if probe.mcp:
                    number += 1
                    call = {
                        "jsonrpc": "2.0",
                        "id": number,
                        "method": "tools/call",
                        "params": {"name": "whoami", "arguments": {}},
                    }
                    response = self.mcp_post(conn, call, headers, session)
                else:
                    sent = dict(headers)
                    if fresh:
                        sent["Connection"] = "close"
                    conn.request("GET", f"/ping?probe={probe.name}", headers=sent)
                    response = conn.getresponse()
                data = response.read()
                info: dict[str, Any] = {}
                if response.status == 200:
                    info = json.loads(data)
                    if probe.mcp:
                        info = json.loads(info["result"]["content"][0]["text"])
                self.log(
                    probe=probe.name,
                    ev="ping",
                    status=response.status,
                    lp=lp,
                    conn=info.get("conn"),
                    req=info.get("req"),
                    seen=(info.get("seen") or {}).get(probe.header),
                    st=info.get("st"),
                    body=None if response.status == 200 else data[:300].decode(errors="replace"),
                )
                if fresh or response.will_close:
                    conn.close()
                    conn = None
            except Exception as error:
                self.log(
                    probe=probe.name,
                    ev="ping-error",
                    error=type(error).__name__,
                    detail=str(error)[:200],
                    lp=lp,
                )
                if conn is not None:
                    conn.close()
                conn = None
            if conn is not None and not fresh:
                self.idle(probe, conn, interval)
            else:
                self.stop.wait(interval)


def guest_client(config: dict[str, Any]) -> None:
    guest = Guest(config, config["log"], echo=True)
    paths = ssl.get_default_verify_paths()
    guest.log(
        ev="client-start",
        pid=os.getpid(),
        python=sys.version.split()[0],
        placeholders=guest.placeholders(),
        ssl={
            "cafile": paths.cafile,
            "capath": paths.capath,
            "env": sorted(k for k in os.environ if "CERT" in k or "PROXY" in k.upper()),
        },
    )
    threads = []
    for probe in PROBES:
        target = guest.long_call if probe.kind == "long" else guest.pings
        thread = threading.Thread(target=target, args=(probe,), daemon=True, name=probe.name)
        thread.start()
        threads.append(thread)
    deadline = now() + config["duration"]
    while now() < deadline and not Path(config["stop"]).exists():
        time.sleep(1)
    guest.stop.set()
    guest.log(ev="client-stop", reason="stop file" if Path(config["stop"]).exists() else "deadline")
    for thread in threads:
        thread.join(5)


def guest_probe(config: dict[str, Any]) -> None:
    guest = Guest(config, config["probe_log"], echo=False)
    out: dict[str, Any] = {
        "ev": "probe",
        "t": now(),
        "pid": os.getpid(),
        "placeholders": guest.placeholders(),
    }
    for single in SINGLE:
        headers = guest.headers(single)
        conn = None
        try:
            conn = guest.connect(single.role, 20)
            if single.mcp:
                session = guest.mcp_initialize(conn, headers)
                call = {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "whoami", "arguments": {}},
                }
                response = guest.mcp_post(conn, call, headers, session)
            else:
                conn.request("GET", f"/ping?probe=probe-{single.name}", headers=headers)
                response = conn.getresponse()
            data = response.read()
            if response.status == 200:
                info = json.loads(data)
                if single.mcp:
                    info = json.loads(info["result"]["content"][0]["text"])
                out[single.name] = {
                    "status": 200,
                    "seen": (info.get("seen") or {}).get(single.header),
                    "conn": info.get("conn"),
                }
            else:
                out[single.name] = {
                    "status": response.status,
                    "body": data[:400].decode(errors="replace"),
                }
        except Exception as error:
            out[single.name] = {"error": type(error).__name__, "detail": str(error)[:300]}
        finally:
            if conn is not None:
                conn.close()
    print(json.dumps(out), flush=True)


# ---------------------------------------------------------------------------- main


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("prepare")
    make.add_argument("--scheme", choices=("https", "http"), default="https")
    make.add_argument("--observe", type=int, default=50)
    for name in ("up", "run", "analyze", "serve-upstream"):
        commands.add_parser(name).add_argument("lab")
    tidy = commands.add_parser("cleanup")
    tidy.add_argument("lab")
    tidy.add_argument("--export", type=Path, default=Path("/var/tmp"))
    tidy.add_argument("--no-export", action="store_true")
    for name in ("client", "probe"):
        commands.add_parser(name).add_argument("config")
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(args)
    elif args.command in ("client", "probe"):
        config = json.loads(base64.urlsafe_b64decode(args.config))
        (guest_client if args.command == "client" else guest_probe)(config)
    else:
        lab = Lab(args.lab)
        if args.command == "up":
            up(lab)
        elif args.command == "run":
            run_lab(lab)
        elif args.command == "analyze":
            print(render(analyze(lab)))
        elif args.command == "serve-upstream":
            serve_upstream(lab)
        else:
            cleanup(lab, None if args.no_export else args.export)


if __name__ == "__main__":
    main()
