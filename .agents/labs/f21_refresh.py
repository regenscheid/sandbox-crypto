# SPDX-License-Identifier: MIT
# ruff: noqa: S603, S108
# (fixed lab commands; marked /var/tmp roots and the guest's /tmp paths)
"""Lab F21 (lane M8, babbage): OpenShell's gateway-managed OAuth refresh and established
connections (docs/specs/managed-connectors-and-skills.md, MC-57 and fixture F21).

It asks, on OpenShell 0.1.12 with the VM driver: does the gateway's own refresh
(``oauth2_refresh_token`` before expiry, ``refresh_before``), or ``provider refresh rotate``,
close an attached sandbox's established connections, such as a long call in flight through
its proxy; does a running process's placeholder resolve the new access token on its next
request, on a new connection and on one already open; does refresh work for an endpointless
profile that the sandbox policy binds with ``credential_binding``, as the registrar's
generated profiles are; and, for comparison, does ``provider update`` still close
established connections (CS-31, found on 0.1.10)?

Run from a committed, unchanged checkout, with its virtualenv:

    .venv/bin/python -I .agents/labs/f21_refresh.py prepare      # prints LAB
    .venv/bin/python -I .agents/labs/f21_refresh.py up LAB       # fakes, gateway, providers, sandbox
    .venv/bin/python -I .agents/labs/f21_refresh.py run LAB      # about 12 minutes
    .venv/bin/python -I .agents/labs/f21_refresh.py cleanup LAB  # exports evidence, removes LAB

``run`` starts a client in the sandbox that holds four long calls open (an event every 2 s:
REST with the OAuth placeholder, REST with a static provider's placeholder, REST with no
credential, and an MCP ``tools/call`` streamed as SSE with the OAuth placeholder), and pings
on keep-alive and on fresh connections. It then waits for the gateway's automatic refresh,
runs ``provider refresh rotate``, updates the static provider (CS-31), and waits for another
automatic refresh, observing each. ``analyze LAB`` rewrites ``evidence/summary.json`` from
the logs.

Everything lives under a random ``/var/tmp/ss-f21-<hex>`` root: its own XDG directories and
HOME for every OpenShell command and the gateway, gateway TLS and state, loopback ports
chosen at ``prepare``, and transient ``systemd-run --user`` units named after the root,
whose output goes to files in the root. The fakes are a token endpoint that rotates refresh
tokens and an HTTPS upstream (a lab CA the supervisors trust through the gateway's
``additional_ca_bundle``) that logs each connection and request with the ``Authorization``
it received. Every credential is synthetic (``test-secret-...``). The sandbox runs the
locally present ``sandbox-science/minimal`` image, which is also the VM bootstrap image, so
nothing is pulled. The file uses the standard library only, because the same file runs in
the sandbox (``client`` and ``probe``) and as the fakes (``serve-token``,
``serve-upstream``).
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import http.client
import http.server
import itertools
import json
import os
import pwd
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

OPENSHELL_VERSION = "0.1.12"
IMAGE = "sandbox-science/minimal:f10a1e64"
ROOT_RE = re.compile(r"ss-f21-[0-9a-f]{8}")
EVIDENCE_PREFIX = "ss-f21-evidence-"
PURPOSE = "lab F21: gateway-managed refresh and established connections, synthetic credentials"
HOST_ALIAS = "host.openshell.internal"
GUEST_PYTHON = "/opt/sandbox-science/bin/python3"
GUEST_SCRIPT = "/sandbox/f21_refresh.py"
GUEST_LOG = "/tmp/f21-client.jsonl"
GUEST_PROBE_LOG = "/tmp/f21-probe.jsonl"
GUEST_STOP = "/tmp/f21-client.stop"
OAUTH, STATIC = "f21-oauth", "f21-static"
OAUTH_KEY, STATIC_KEY = "F21_ACCESS_TOKEN", "F21_STATIC_TOKEN"
REFRESH_ENV = "F21_REFRESH_TOKEN"
CLIENT_ID = "f21-client"
MCP_VERSION = "2025-11-25"
ROLES = ("oauth_rest", "static_rest", "plain_rest", "oauth_mcp")
PORT_NAMES = ("gateway", "token", *ROLES)
UNITS = ("client", "gateway", "upstream", "token")
LONG_PROBES = ("long-oauth-rest", "long-static-rest", "long-plain-rest", "long-oauth-mcp")
SYNTHETIC = "test-secret-"


def now() -> float:
    return time.time()


def stamp(t: float) -> str:
    return time.strftime("%H:%M:%S", time.gmtime(t)) + f".{int(t % 1 * 1000):03d}Z"


def iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def digest(value: str | None) -> str | None:
    return None if value is None else hashlib.sha256(value.encode()).hexdigest()[:16]


def label(authorization: str | None) -> str:
    """What an Authorization value is, without repeating a value that is not synthetic."""
    if not authorization:
        return "none"
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() != "bearer":
        value = authorization
    found = re.fullmatch(r"test-secret-(access|static)-(\d+)", value)
    if found:
        return f"{found[1]}-{found[2]}"
    if "openshell:resolve" in value or "OPENSHELL-RESOLVE" in value:
        return "unresolved-placeholder"
    return "other:" + (digest(value) or "")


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


class Lab:
    """A marked disposable root and everything this lab started from it."""

    def __init__(self, path: str | Path) -> None:
        self.root = Path(path).resolve()
        if self.root.parent != Path("/var/tmp") or not ROOT_RE.fullmatch(self.root.name):
            raise SystemExit(f"not an F21 lab root: {self.root}")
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
        copy = self.files / "f21_refresh.py"
        if hashlib.sha256(copy.read_bytes()).hexdigest() != self.identity["script_sha256"]:
            raise SystemExit("the guest copy of the script changed")

    def record(self, name: str, value: Any) -> None:
        with (self.evidence / "records.jsonl").open("a") as out:
            out.write(json.dumps({"t": now(), "name": name, "value": value}, default=str) + "\n")

    def command_record(self, name: str, result: subprocess.CompletedProcess[str]) -> dict[str, Any]:
        value = {
            "exit": result.returncode,
            "stdout": result.stdout[-6000:],
            "stderr": result.stderr[-3000:],
        }
        self.record(name, value)
        return value

    # the files prepare writes

    def resource(self) -> str:
        return f"https://{HOST_ALIAS}:{self.ports['oauth_mcp']}/mcp"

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

    def profiles(self) -> dict[str, dict[str, Any]]:
        """Endpointless, as the registrar's generated profiles are (MC-56): the policy binds them."""
        bearer = {"required": True, "auth_style": "bearer", "header_name": "authorization"}
        return {
            OAUTH: {
                "id": OAUTH,
                "display_name": "F21 synthetic OAuth server",
                "description": "Lab F21: a synthetic access token the gateway refreshes; no "
                "endpoints, bound by the sandbox policy",
                "category": "other",
                "credentials": [
                    {
                        "name": "access_token",
                        "description": "Synthetic OAuth access token",
                        "env_vars": [OAUTH_KEY],
                        **bearer,
                        "refresh": {
                            "strategy": "oauth2_refresh_token",
                            "token_url": f"http://127.0.0.1:{self.ports['token']}/token",
                            "scopes": ["f21.read"],
                            "refresh_before": f"{self.timing['refresh_before']}s",
                            "material": [
                                {
                                    "name": "client_id",
                                    "description": "OAuth client ID",
                                    "required": True,
                                    "secret": False,
                                },
                                {
                                    "name": "refresh_token",
                                    "description": "OAuth refresh token",
                                    "required": True,
                                    "secret": True,
                                },
                            ],
                        },
                    }
                ],
            },
            STATIC: {
                "id": STATIC,
                "display_name": "F21 synthetic static token",
                "description": "Lab F21: a synthetic static token; no endpoints, bound by the "
                "sandbox policy",
                "category": "other",
                "credentials": [
                    {
                        "name": "static_token",
                        "description": "Synthetic static bearer token",
                        "env_vars": [STATIC_KEY],
                        **bearer,
                    }
                ],
            },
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
        rules = [{"allow": {"method": method}} for method in methods]
        rules.append({"allow": {"method": "tools/call", "tool": {"any": ["slow", "whoami"]}}})
        mcp = endpoint("oauth_mcp", OAUTH, path="/mcp", protocol="mcp", rules=rules)
        del mcp["access"]
        mcp["mcp"] = {"versions": [MCP_VERSION]}
        everyone = [{"path": "/**"}]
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
                "f21-oauth-rest": {
                    "name": "F21 REST upstream, OAuth credential",
                    "endpoints": [endpoint("oauth_rest", OAUTH)],
                    "binaries": everyone,
                },
                "f21-static-rest": {
                    "name": "F21 REST upstream, static credential",
                    "endpoints": [endpoint("static_rest", STATIC)],
                    "binaries": everyone,
                },
                "f21-plain-rest": {
                    "name": "F21 REST upstream, no credential",
                    "endpoints": [endpoint("plain_rest", None)],
                    "binaries": everyone,
                },
                "f21-oauth-mcp": {
                    "name": "F21 MCP upstream, OAuth credential",
                    "endpoints": [mcp],
                    "binaries": everyone,
                },
            },
        }

    def guest_config(self) -> str:
        config = {
            "host": HOST_ALIAS,
            "scheme": self.identity["scheme"],
            "ports": {role: self.ports[role] for role in ROLES},
            "stream_interval": self.timing["stream_interval"],
            "keepalive_interval": self.timing["keepalive_interval"],
            "fresh_interval": self.timing["fresh_interval"],
            "mcp_interval": self.timing["mcp_interval"],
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

    def grants(self) -> list[dict[str, Any]]:
        return [r for r in read_jsonl(self.logs / "token.jsonl") if r.get("ev") == "grant"]

    def snapshot(self, name: str) -> None:
        """The gateway's view at one moment: refresh status, providers, the sandbox's changes."""
        commands = {
            "status": ("status", "-o", "json"),
            "refresh": ("provider", "refresh", "status", OAUTH),
            "providers": ("provider", "list", "-o", "json"),
            "sandbox-oauth": ("sandbox", "provider", "status", self.sandbox, OAUTH, "-o", "json"),
            "sandbox-static": ("sandbox", "provider", "status", self.sandbox, STATIC, "-o", "json"),
        }
        values: dict[str, Any] = {}
        for key, args in commands.items():
            result = self.cli(*args, check=False, timeout=60)
            values[key] = {
                "exit": result.returncode,
                "out": result.stdout[-5000:],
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
        brief = (
            {
                role: (found[-1].get(role) or {}).get("auth")
                or (found[-1].get(role) or {}).get("error")
                for role in ROLES
            }
            if found
            else {"exit": result.returncode, "stderr": result.stderr[-300:]}
        )
        print(f"  new process ({name}): {json.dumps(brief)}", flush=True)
        return value


def read_lines(text: str) -> list[dict[str, Any]]:
    records = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{"):
            with contextlib.suppress(ValueError):
                records.append(json.loads(line))
    return records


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
    if args.refresh_before < 70 or args.expires_in - args.refresh_before < 2 * args.observe:
        raise SystemExit(
            "refresh_before must outlast the gateway's 60 s sweep, and the token "
            "must leave room for two observations between refreshes"
        )
    root = Path("/var/tmp") / ("ss-f21-" + secrets.token_hex(4))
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
        "expires_in": args.expires_in,
        "refresh_before": args.refresh_before,
        "observe": args.observe,
        "stream_interval": 2,
        "keepalive_interval": 3,
        "fresh_interval": 5,
        "mcp_interval": 10,
        "client_duration": 2400,
        "stream_seconds": 2400,
    }
    identity = {
        "purpose": PURPOSE,
        "created": iso(now()),
        "source": str(repo()),
        **origin,
        "unit_prefix": root.name,
        "ports": free_ports(PORT_NAMES),
        "sandbox": "f21-" + secrets.token_hex(5),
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
            "/CN=F21 lab upstream CA",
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
    for name, profile in lab.profiles().items():
        private(lab.files / f"profile-{name}.yaml", json.dumps(profile, indent=2) + "\n")
    private(lab.files / "policy.yaml", json.dumps(lab.policy(), indent=2) + "\n")
    shutil.copyfile(__file__, lab.files / "f21_refresh.py")
    (lab.files / "f21_refresh.py").chmod(0o600)
    lab.timeline(ev="prepared", revision=origin["revision"])
    print(root)


def up(lab: Lab) -> None:
    lab.verify_script()
    if any(lab.unit_state(name) == "active" for name in lab.unit_names()):
        raise SystemExit("this lab is already up")
    python = repo() / ".venv/bin/python"
    script = Path(__file__).resolve()
    lab.unit("token", [python, "-I", script, "serve-token", lab.root])
    lab.unit("upstream", [python, "-I", script, "serve-upstream", lab.root])
    wait_for(
        lambda: all(port_open(lab.ports[name]) for name in ("token", *ROLES)),
        30,
        "the fakes' ports",
    )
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
    for name in (OAUTH, STATIC):
        path = lab.files / f"profile-{name}.yaml"
        lab.command_record(f"profile-lint-{name}", lab.cli("profile", "lint", "-f", path))
        lab.command_record(f"profile-import-{name}", lab.cli("profile", "import", "-f", path))
    lab.command_record(
        "provider-create-oauth",
        lab.cli(
            "provider",
            "create",
            "--name",
            OAUTH,
            "--type",
            OAUTH,
            "--credential",
            OAUTH_KEY,
            extra={OAUTH_KEY: SYNTHETIC + "access-0"},
        ),
    )
    lab.command_record(
        "provider-create-static",
        lab.cli(
            "provider",
            "create",
            "--name",
            STATIC,
            "--type",
            STATIC,
            "--credential",
            STATIC_KEY,
            extra={STATIC_KEY: SYNTHETIC + "static-0"},
        ),
    )
    lab.timeline(ev="refresh-configure")
    configured = now()
    lab.command_record(
        "refresh-configure",
        lab.cli(
            "provider",
            "refresh",
            "configure",
            OAUTH,
            "--credential-key",
            OAUTH_KEY,
            "--strategy",
            "oauth2-refresh-token",
            "--material",
            f"client_id={CLIENT_ID}",
            "--secret-material-env",
            f"refresh_token={REFRESH_ENV}",
            "--material",
            "token_endpoint_auth_method=none",
            "--material",
            f"resource={lab.resource()}",
            "--credential-expires-at",
            iso(now() + lab.timing["expires_in"]),
            extra={REFRESH_ENV: SYNTHETIC + "refresh-0"},
        ),
    )
    # With --credential-expires-at, 0.1.12 schedules the first mint at that expiry less
    # refresh_before, not at once (seen in this lab), and mints at its next 60 s sweep;
    # the sandbox is made meanwhile, after configure, whose new epoch would revoke the
    # handles of a sandbox made before it.
    lab.snapshot("after-configure")
    owned = json.loads((lab.root / "owned-sandboxes.json").read_text())
    owned[lab.sandbox] = None
    private(lab.root / "owned-sandboxes.json", json.dumps(owned, indent=2) + "\n")
    lab.timeline(ev="sandbox-create")
    print(f"creating sandbox {lab.sandbox} (the first image preparation takes minutes)", flush=True)
    created = lab.cli(
        "sandbox",
        "create",
        "--name",
        lab.sandbox,
        "--from",
        IMAGE,
        "--policy",
        lab.files / "policy.yaml",
        "--provider",
        OAUTH,
        "--provider",
        STATIC,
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
        lab.cli("sandbox", "upload", lab.sandbox, lab.files / "f21_refresh.py", GUEST_SCRIPT),
    )
    lab.command_record("sandbox-get", lab.cli("sandbox", "get", lab.sandbox, "-o", "json"))
    lab.snapshot("ready")
    due = configured + lab.timing["expires_in"] - lab.timing["refresh_before"] + 90
    print(f"waiting until {stamp(due)} at most for the gateway's first mint", flush=True)
    first = wait_for(lab.grants, max(due - now(), 0) + 5, "the gateway's first mint", 2)
    print(f"first mint: grant {first[0]['n']} at {stamp(first[0]['t'])}", flush=True)
    lab.snapshot("first-mint")
    lab.guest_probe("smoke")


def follow(lab: Lab) -> list[dict[str, Any]]:
    return read_jsonl(lab.logs / "client.log")


def observe(lab: Lab, name: str) -> None:
    seconds = lab.timing["observe"]
    print(f"  observing {seconds} s", flush=True)
    time.sleep(seconds)
    lab.snapshot(name + "-observed")
    lab.guest_probe(name)


def event(lab: Lab, **value: Any) -> None:
    lab.timeline(ev="event", **value)
    print(
        f"{value['name']}: {value['kind']} at {stamp(value['t'])} "
        f"({value.get('old')} -> {value.get('new')})",
        flush=True,
    )


def automatic(lab: Lab, name: str, since: int | None = None) -> None:
    """The first grant after ``since`` grants (default: now) is the gateway's own refresh."""
    before = len(lab.grants()) if since is None else since
    wait = lab.timing["expires_in"] + 90
    print(f"{name}: waiting up to {wait} s for the gateway's automatic refresh", flush=True)
    try:
        grant = wait_for(lambda: lab.grants()[before:], wait, "an automatic refresh", 1)[0]
    except TimeoutError as error:
        lab.timeline(ev="event-missing", name=name, error=str(error))
        lab.snapshot(name + "-missing")
        print(f"{name}: {error}", flush=True)
        return
    event(
        lab,
        name=name,
        kind="automatic-refresh",
        t=grant["t"],
        grant=grant["n"],
        old=f"access-{grant['n'] - 1}",
        new=f"access-{grant['n']}",
    )
    observe(lab, name)


def rotate(lab: Lab, name: str) -> None:
    before = len(lab.grants())
    started = now()
    result = lab.cli(
        "provider",
        "refresh",
        "rotate",
        OAUTH,
        "--credential-key",
        OAUTH_KEY,
        check=False,
        timeout=120,
    )
    returned = now()
    lab.command_record("rotate", result)
    try:
        grant = wait_for(lambda: lab.grants()[before:], 90, "the rotation's mint", 0.5)[0]
    except TimeoutError as error:
        lab.timeline(ev="event-missing", name=name, error=str(error))
        print(f"{name}: {error}; rotate said {result.returncode} {result.stderr[-300:]}")
        return
    event(
        lab,
        name=name,
        kind="rotate",
        t=grant["t"],
        grant=grant["n"],
        command_at=started,
        returned_at=returned,
        exit=result.returncode,
        old=f"access-{grant['n'] - 1}",
        new=f"access-{grant['n']}",
    )
    observe(lab, name)


def update_static(lab: Lab, name: str) -> None:
    started = now()
    result = lab.cli(
        "provider",
        "update",
        STATIC,
        "--credential",
        STATIC_KEY,
        "--wait",
        "--timeout",
        "60",
        "-o",
        "json",
        extra={STATIC_KEY: SYNTHETIC + "static-1"},
        check=False,
        timeout=150,
    )
    returned = now()
    lab.command_record("provider-update-static", result)
    event(
        lab,
        name=name,
        kind="provider-update",
        t=started,
        returned_at=returned,
        exit=result.returncode,
        old="static-0",
        new="static-1",
    )
    observe(lab, name)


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

    def opened() -> bool:
        good = {
            r["probe"]
            for r in follow(lab)
            if r.get("ev") == "stream-open" and r.get("status") == 200
        }
        return set(LONG_PROBES) <= good

    try:
        wait_for(opened, 120, "the long calls to open", 1)
    except TimeoutError as error:
        print(f"warning: {error}; continuing with what opened", flush=True)
    opened_now = sorted(
        {r["probe"] for r in follow(lab) if r.get("ev") == "stream-open" and r.get("status") == 200}
    )
    ready = len(lab.grants())
    lab.timeline(ev="client-ready", opened=opened_now, grants=ready)
    print(f"long calls open: {opened_now}", flush=True)
    lab.snapshot("baseline")
    automatic(lab, "A1", since=ready)
    rotate(lab, "B")
    update_static(lab, "C")
    automatic(lab, "A2")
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


def collect(lab: Lab) -> None:
    guest = lab.exec_guest("/usr/bin/cat", GUEST_LOG, timeout=120)
    (lab.evidence / "client-guest.jsonl").write_text(guest.stdout)
    logs = lab.cli("logs", lab.sandbox, "-n", "50000", "--since", "120m", check=False, timeout=180)
    (lab.evidence / "openshell-logs.txt").write_text(logs.stdout + logs.stderr)
    lab.snapshot("end")


# analysis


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
        last_open["th"] <= r["th"] < at - 2 for r in rows if r["ev"] in ends
    )
    broke = [r for r in rows if r["ev"] in ends and at - 2 <= r["th"] <= hi]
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
        "status_at_open": last_open.get("status") if last_open else None,
        "closed": first is not None,
        "after_s": round(first["th"] - at, 2) if first else None,
        "error": (first.get("error") or first["ev"]) if first else None,
        "detail": first.get("detail") if first else None,
        "events_after_before_close": len(events),
        "last_event_after_s": round(events[-1]["th"] - at, 1) if events else None,
        "reopened_after_s": round(reopened["th"] - at, 2) if reopened else None,
        "reopened_auth": reopened.get("auth") if reopened else None,
    }


def ping_outcome(
    rows: list[dict[str, Any]], at: float, hi: float, new: str | None, old: str | None, fresh: bool
) -> dict[str, Any]:
    pings = [r for r in rows if r["ev"] in ("ping", "ping-error", "ka-connect")]
    before = [r for r in pings if r["ev"] == "ping" and r["th"] < at and r.get("status") == 200]
    last = before[-1] if before else None
    after = [r for r in pings if at <= r["th"] <= hi]
    first_new = None if new is None else next((r for r in after if r.get("auth") == new), None)
    first_bad = next(
        (r for r in after if r["ev"] == "ping-error" or r.get("status") not in (None, 200)), None
    )
    replaced = next((r for r in after if r["ev"] == "ka-connect"), None)
    same = None
    if not fresh and last is not None and first_new is not None:
        between = [r for r in after if r["th"] <= first_new["th"] and r["ev"] != "ping"]
        same = first_new.get("lp") == last.get("lp") and not between
    table = [
        {
            "dt": round(r["th"] - at, 1),
            "ev": r["ev"],
            "lp": None if fresh else r.get("lp"),
            "status": r.get("status"),
            "auth": r.get("auth"),
            "error": r.get("error"),
        }
        for r in after
    ]
    return {
        "last_before": {
            "auth": last.get("auth"),
            "lp": last.get("lp"),
            "conn": last.get("conn"),
            "dt": round(last["th"] - at, 1),
        }
        if last
        else None,
        "first_new_after_s": round(first_new["th"] - at, 1) if first_new else None,
        "first_new_on_same_connection": same,
        "first_failure": {
            "after_s": round(first_bad["th"] - at, 1),
            "ev": first_bad["ev"],
            "status": first_bad.get("status"),
            "error": first_bad.get("error"),
            "detail": first_bad.get("detail") or first_bad.get("body"),
        }
        if first_bad
        else None,
        "reconnected_after_s": round(replaced["th"] - at, 1) if replaced else None,
        "old_token_after": sum(1 for r in after if old is not None and r.get("auth") == old),
        "runs": compress(table, ("ev", "lp", "status", "auth", "error")),
    }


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
    probes = sorted({r["probe"] for r in rows if "probe" in r})
    start = next((r for r in rows if r.get("ev") == "client-start"), {})
    summary: dict[str, Any] = {
        "clock_offset_s": round(offset, 3),
        "offset_samples": len(offsets),
        "client_placeholders": start.get("placeholders"),
        "grants": [
            {
                "n": r["n"],
                "at": stamp(r["t"]),
                "presented": r.get("presented"),
                "auth": r.get("auth"),
                "resource": r.get("resource"),
                "scope": r.get("scope"),
            }
            for r in lab.grants()
        ],
        "refused": [
            {"at": stamp(r["t"]), "reason": r.get("reason"), "presented": r.get("presented")}
            for r in read_jsonl(lab.logs / "token.jsonl")
            if r.get("ev") == "refused"
        ],
        "events": [],
    }
    windows = []
    for item in events:
        at = item["t"]
        hi = at + observe_s
        windows.append((at - 2, hi))
        outcome: dict[str, Any] = {
            "name": item["name"],
            "kind": item["kind"],
            "at": stamp(at),
            "old": item.get("old"),
            "new": item.get("new"),
            "probes": {},
        }
        for key in ("grant", "exit"):
            if key in item:
                outcome[key] = item[key]
        if "returned_at" in item:
            outcome["command_took_s"] = round(item["returned_at"] - item.get("command_at", at), 2)
        for probe in probes:
            mine = [r for r in rows if r.get("probe") == probe]
            if probe.startswith("long-"):
                outcome["probes"][probe] = long_outcome(mine, at, hi)
            else:
                new, old = item.get("new"), item.get("old")
                if ("static" in probe) != (item["kind"] == "provider-update"):
                    new = old = None  # this event changes another credential
                outcome["probes"][probe] = ping_outcome(
                    mine, at, hi, new, old, probe.startswith("fresh-")
                )
        outcome["upstream_breaks"] = [
            {
                "role": r.get("role"),
                "conn": r.get("conn"),
                "after_s": round(r["t"] - at, 2),
                "error": r.get("error"),
                "seq": r.get("seq"),
            }
            for r in upstream
            if r.get("ev") == "stream-broken" and at - 2 <= r["t"] <= hi
        ]
        outcome["upstream_closes"] = sorted(
            {
                f"{r.get('role')}#{r.get('conn')}+{round(r['t'] - at, 1)}s"
                for r in upstream
                if r.get("ev") == "conn-close" and at - 2 <= r["t"] <= hi
            }
        )
        summary["events"].append(outcome)

    def outside(t: float) -> bool:
        return not any(lo <= t <= hi for lo, hi in windows)

    summary["breaks_outside_events"] = [
        {"probe": r.get("probe"), "at": stamp(r["th"]), "ev": r["ev"], "error": r.get("error")}
        for r in rows
        if r.get("ev") in ("stream-error", "stream-eof", "ping-error") and outside(r["th"])
    ]
    summary["upstream_breaks_outside_events"] = [
        {"role": r.get("role"), "at": stamp(r["t"]), "error": r.get("error")}
        for r in upstream
        if r.get("ev") == "stream-broken" and outside(r["t"])
    ]
    summary["new_processes"] = read_jsonl(lab.evidence / "probes.jsonl")
    (lab.evidence / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary


def render(summary: dict[str, Any]) -> str:
    lines = [
        f"guest clock offset {summary['clock_offset_s']} s ({summary['offset_samples']} samples)",
        f"grants: {[(g['n'], g['at']) for g in summary['grants']]}",
    ]
    if summary["refused"]:
        lines.append(f"refused at the token endpoint: {summary['refused']}")
    for item in summary["events"]:
        lines.append(
            f"\n{item['name']} {item['kind']} at {item['at']}: {item['old']} -> {item['new']}"
        )
        for probe, value in item["probes"].items():
            if probe.startswith("long-"):
                state = (
                    f"CLOSED +{value['after_s']} s ({value['error']}), reopened "
                    f"+{value['reopened_after_s']} s with {value['reopened_auth']}"
                    if value["closed"]
                    else f"kept ({value['events_after_before_close']} events after, last "
                    f"+{value['last_event_after_s']} s)"
                )
                if not value["open_across"]:
                    state += " [not open across the event]"
                lines.append(f"  {probe:18} {state}")
            else:
                before = value["last_before"] or {}
                failure = value["first_failure"]
                lines.append(
                    f"  {probe:18} before {before.get('auth')} lp={before.get('lp')}; first new "
                    f"+{value['first_new_after_s']} s same-conn={value['first_new_on_same_connection']}; "
                    f"old after={value['old_token_after']}; failure="
                    f"{(failure['after_s'], failure['ev'], failure['status'], failure['error']) if failure else None}; "
                    f"reconnect={value['reconnected_after_s']}"
                )
        lines.append(f"  upstream breaks: {item['upstream_breaks']}")
    lines.append(f"\nbreaks outside events: {summary['breaks_outside_events']}")
    lines.append(f"upstream breaks outside events: {summary['upstream_breaks_outside_events']}")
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
    target = target_parent / (EVIDENCE_PREFIX + lab.root.name.removeprefix("ss-f21-"))
    target.mkdir(mode=0o700)
    sources = [
        lab.root / "identity.json",
        *sorted(lab.evidence.glob("*")),
        lab.logs / "token.jsonl",
        lab.logs / "upstream.jsonl",
        lab.logs / "client.log",
        lab.logs / "gateway.log",
        lab.files / "policy.yaml",
        lab.files / f"profile-{OAUTH}.yaml",
        lab.files / f"profile-{STATIC}.yaml",
        lab.root / "gateway.toml",
    ]
    hashes = {}
    for source in sources:
        if not source.is_file():
            continue
        text = sanitize(source.read_text(errors="replace"), lab)
        if len(text) > 4_000_000:
            text = "(earlier lines not exported)\n" + text[-4_000_000:]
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
    for suffix in ("gateway", "upstream", "token"):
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


# ---------------------------------------------------------------------------- the fakes


def serve_token(lab: Lab) -> None:
    """A token endpoint that issues short-lived access tokens and rotates refresh tokens."""
    log = JsonLog(lab.logs / "token.jsonl")
    lock = threading.Lock()
    state = {"refresh": SYNTHETIC + "refresh-0", "n": 0}
    expires_in = lab.timing["expires_in"]

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "f21-token"
        sys_version = ""

        def log_message(self, format: str, *args: Any) -> None:
            return

        def reply(self, status: int, body: dict[str, Any]) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            form = dict(urllib.parse.parse_qsl(self.rfile.read(length).decode(), True))
            basic = self.headers.get("Authorization") or ""
            client = form.get("client_id")
            if basic.lower().startswith("basic "):
                with contextlib.suppress(ValueError):
                    client = base64.b64decode(basic[6:]).decode().split(":", 1)[0]
            seen = {
                "path": self.path,
                "grant_type": form.get("grant_type"),
                "client_id": client,
                "auth": "basic" if basic else ("post" if "client_secret" in form else "none"),
                "scope": form.get("scope"),
                "resource": form.get("resource"),
                "presented": form.get("refresh_token"),
                "keys": sorted(form),
            }
            with lock:
                if self.path != "/token":
                    log(ev="refused", reason="path", **seen)
                    self.reply(404, {"error": "not_found"})
                elif form.get("grant_type") != "refresh_token" or client != CLIENT_ID:
                    log(ev="refused", reason="grant_type or client", **seen)
                    self.reply(400, {"error": "invalid_client"})
                elif form.get("refresh_token") != state["refresh"]:
                    log(ev="refused", reason="refresh token not current", **seen)
                    self.reply(400, {"error": "invalid_grant"})
                else:
                    state["n"] += 1
                    n = state["n"]
                    access = f"{SYNTHETIC}access-{n}"
                    state["refresh"] = f"{SYNTHETIC}refresh-{n}"
                    log(
                        ev="grant",
                        n=n,
                        access=access,
                        refresh=state["refresh"],
                        expires_in=expires_in,
                        **seen,
                    )
                    self.reply(
                        200,
                        {
                            "access_token": access,
                            "token_type": "Bearer",
                            "expires_in": expires_in,
                            "refresh_token": state["refresh"],
                            "scope": form.get("scope") or "f21.read",
                        },
                    )

    server = http.server.ThreadingHTTPServer(("127.0.0.1", lab.ports["token"]), Handler)
    server.daemon_threads = True
    log(ev="token-start", port=lab.ports["token"], expires_in=expires_in)
    server.serve_forever()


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
    Authorization it carried; /stream and the MCP tool ``slow`` hold a response open."""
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
        server_version = "f21-upstream"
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

        def begin(self, **extra: Any) -> tuple[int, str]:
            self.count += 1
            value = self.headers.get("Authorization")
            auth = label(value)
            log(
                ev="request",
                role=self.role,
                conn=self.conn,
                req=self.count,
                method=self.command,
                path=self.path,
                auth=auth,
                authorization=value if auth != "unresolved-placeholder" else "(placeholder)",
                **extra,
            )
            return self.count, auth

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

        def stream(
            self,
            req: int,
            auth: str,
            seconds: float,
            interval: float,
            rpc_id: Any = None,
            token: Any = None,
        ) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("X-F21-Conn", str(self.conn))
            self.send_header("X-F21-Auth", auth)
            self.end_headers()
            started = now()
            log(ev="stream-open", role=self.role, conn=self.conn, req=req, auth=auth)
            seq = 0
            try:
                while now() - started < seconds:
                    seq += 1
                    point = {"seq": seq, "conn": self.conn, "st": now(), "auth": auth}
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
                    time.sleep(interval)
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
            except OSError as error:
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
            req, auth = self.begin(probe=query.get("probe"))
            if url.path == "/ping":
                self.json_reply(
                    200,
                    {"conn": self.conn, "req": req, "auth": auth, "st": now(), "role": self.role},
                )
            elif url.path == "/stream":
                self.stream(
                    req, auth, float(query.get("seconds", 600)), float(query.get("interval", 2))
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
            req, auth = self.begin(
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
                        "serverInfo": {"name": "f21-fake", "version": "1"},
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
                text = json.dumps({"conn": self.conn, "req": req, "auth": auth, "st": now()})
                result({"content": [{"type": "text", "text": text}], "isError": False})
            elif method == "tools/call" and tool == "slow":
                arguments = params.get("arguments") or {}
                self.stream(
                    req,
                    auth,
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
    """The sandbox side: long calls, keep-alive and fresh pings, each logged as it happens."""

    def __init__(self, config: dict[str, Any], log_path: str, *, echo: bool) -> None:
        self.config = config
        self.log = JsonLog(Path(log_path), echo=echo)
        self.stop = threading.Event()
        self.context = ssl.create_default_context() if config["scheme"] == "https" else None
        self.oauth = os.environ.get(OAUTH_KEY)
        self.static = os.environ.get(STATIC_KEY)

    def placeholders(self) -> dict[str, Any]:
        return {
            key: None
            if value is None
            else {"sha256_16": digest(value), "length": len(value), "prefix": value[:22]}
            for key, value in ((OAUTH_KEY, self.oauth), (STATIC_KEY, self.static))
        }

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

    @staticmethod
    def bearer(auth: str | None) -> dict[str, str]:
        return {"Authorization": f"Bearer {auth}"} if auth else {}

    def mcp_post(
        self, conn: http.client.HTTPConnection, body: Any, auth: str | None, session: str | None
    ) -> http.client.HTTPResponse:
        headers = {
            **self.bearer(auth),
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if session:
            headers["Mcp-Session-Id"] = session
            headers["MCP-Protocol-Version"] = MCP_VERSION
        conn.request("POST", "/mcp", body=json.dumps(body), headers=headers)
        return conn.getresponse()

    def mcp_initialize(self, conn: http.client.HTTPConnection, auth: str | None) -> str | None:
        hello = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "f21-client", "version": "1"},
            },
        }
        response = self.mcp_post(conn, hello, auth, None)
        data = response.read()
        if response.status != 200:
            raise RuntimeError(f"initialize answered {response.status}: {data[:300]!r}")
        session = response.getheader("Mcp-Session-Id")
        done = self.mcp_post(
            conn, {"jsonrpc": "2.0", "method": "notifications/initialized"}, auth, session
        )
        data = done.read()
        if done.status not in (200, 202):
            raise RuntimeError(f"initialized answered {done.status}: {data[:300]!r}")
        return session

    def long_call(self, probe: str, role: str, auth: str | None, mcp: bool) -> None:
        seconds = self.config["duration"]
        interval = self.config["stream_interval"]
        while not self.stop.is_set():
            conn = None
            events = 0
            last = None
            lp = None
            try:
                conn = self.connect(role, 60)
                lp = self.local(conn)
                if mcp:
                    session = self.mcp_initialize(conn, auth)
                    call = {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "slow",
                            "arguments": {"seconds": seconds, "interval": interval},
                            "_meta": {"progressToken": f"{probe}-{secrets.token_hex(3)}"},
                        },
                    }
                    response = self.mcp_post(conn, call, auth, session)
                else:
                    query = f"/stream?seconds={seconds}&interval={interval}&probe={probe}"
                    conn.request(
                        "GET", query, headers={**self.bearer(auth), "Accept": "text/event-stream"}
                    )
                    response = conn.getresponse()
                kind = response.getheader("Content-Type") or ""
                self.log(
                    probe=probe,
                    ev="stream-open",
                    status=response.status,
                    lp=lp,
                    conn=response.getheader("X-F21-Conn"),
                    auth=response.getheader("X-F21-Auth"),
                    type=kind,
                )
                if response.status != 200 or "event-stream" not in kind:
                    self.log(
                        probe=probe,
                        ev="stream-refused",
                        status=response.status,
                        body=response.read(400).decode(errors="replace"),
                    )
                else:
                    while not self.stop.is_set():
                        line = response.readline()
                        if not line:
                            self.log(probe=probe, ev="stream-eof", events=events, last=last, lp=lp)
                            break
                        if not line.startswith(b"data: "):
                            continue
                        message = json.loads(line[6:])
                        if mcp:
                            if "result" in message:
                                self.log(probe=probe, ev="stream-complete", events=events, lp=lp)
                                break
                            point = json.loads(message["params"]["message"])
                        else:
                            if message.get("end"):
                                self.log(probe=probe, ev="stream-complete", events=events, lp=lp)
                                break
                            point = message
                        events += 1
                        last = point.get("seq")
                        self.log(
                            probe=probe,
                            ev="stream-event",
                            seq=last,
                            st=point.get("st"),
                            conn=point.get("conn"),
                            auth=point.get("auth"),
                            lp=lp,
                        )
            except Exception as error:
                self.log(
                    probe=probe,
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

    def pings(
        self, probe: str, role: str, auth: str | None, interval: float, fresh: bool, mcp: bool
    ) -> None:
        conn = None
        session = None
        number = 10
        while not self.stop.is_set():
            lp = None
            try:
                if conn is None:
                    conn = self.connect(role, 30)
                    if mcp:
                        session = self.mcp_initialize(conn, auth)
                    if not fresh:
                        self.log(probe=probe, ev="ka-connect", lp=self.local(conn))
                lp = self.local(conn)
                if mcp:
                    number += 1
                    call = {
                        "jsonrpc": "2.0",
                        "id": number,
                        "method": "tools/call",
                        "params": {"name": "whoami", "arguments": {}},
                    }
                    response = self.mcp_post(conn, call, auth, session)
                else:
                    headers = self.bearer(auth)
                    if fresh:
                        headers["Connection"] = "close"
                    conn.request("GET", f"/ping?probe={probe}", headers=headers)
                    response = conn.getresponse()
                data = response.read()
                info: dict[str, Any] = {}
                if response.status == 200:
                    info = json.loads(data)
                    if mcp:
                        info = json.loads(info["result"]["content"][0]["text"])
                self.log(
                    probe=probe,
                    ev="ping",
                    status=response.status,
                    lp=lp,
                    lp_after=self.local(conn),
                    conn=info.get("conn"),
                    req=info.get("req"),
                    auth=info.get("auth"),
                    st=info.get("st"),
                    body=None if response.status == 200 else data[:300].decode(errors="replace"),
                )
                if fresh or response.will_close:
                    conn.close()
                    conn = None
            except Exception as error:
                self.log(
                    probe=probe,
                    ev="ping-error",
                    error=type(error).__name__,
                    detail=str(error)[:200],
                    lp=lp,
                )
                if conn is not None:
                    conn.close()
                conn = None
            self.stop.wait(interval)

    def probes(self) -> list[tuple[str, Any, tuple[Any, ...]]]:
        c = self.config
        return [
            ("long-oauth-rest", self.long_call, ("oauth_rest", self.oauth, False)),
            ("long-static-rest", self.long_call, ("static_rest", self.static, False)),
            ("long-plain-rest", self.long_call, ("plain_rest", None, False)),
            ("long-oauth-mcp", self.long_call, ("oauth_mcp", self.oauth, True)),
            (
                "ka-oauth-rest",
                self.pings,
                ("oauth_rest", self.oauth, c["keepalive_interval"], False, False),
            ),
            (
                "ka-static-rest",
                self.pings,
                ("static_rest", self.static, c["keepalive_interval"], False, False),
            ),
            (
                "fresh-oauth-rest",
                self.pings,
                ("oauth_rest", self.oauth, c["fresh_interval"], True, False),
            ),
            (
                "fresh-static-rest",
                self.pings,
                ("static_rest", self.static, c["fresh_interval"], True, False),
            ),
            ("ka-oauth-mcp", self.pings, ("oauth_mcp", self.oauth, c["mcp_interval"], False, True)),
        ]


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
    for probe, target, args in guest.probes():
        thread = threading.Thread(target=target, args=(probe, *args), daemon=True, name=probe)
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
    out: dict[str, Any] = {"ev": "probe", "t": now(), "placeholders": guest.placeholders()}
    for role, auth in (
        ("oauth_rest", guest.oauth),
        ("static_rest", guest.static),
        ("plain_rest", None),
        ("oauth_mcp", guest.oauth),
    ):
        conn = None
        try:
            conn = guest.connect(role, 20)
            if role == "oauth_mcp":
                session = guest.mcp_initialize(conn, auth)
                call = {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "whoami", "arguments": {}},
                }
                response = guest.mcp_post(conn, call, auth, session)
            else:
                conn.request("GET", "/ping?probe=probe", headers=guest.bearer(auth))
                response = conn.getresponse()
            data = response.read()
            if response.status == 200:
                info = json.loads(data)
                if role == "oauth_mcp":
                    info = json.loads(info["result"]["content"][0]["text"])
                out[role] = {"status": 200, "auth": info.get("auth"), "conn": info.get("conn")}
            else:
                out[role] = {"status": response.status, "body": data[:400].decode(errors="replace")}
        except Exception as error:
            out[role] = {"error": type(error).__name__, "detail": str(error)[:300]}
        finally:
            if conn is not None:
                conn.close()
    print(json.dumps(out), flush=True)


# ---------------------------------------------------------------------------- main


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("prepare")
    make.add_argument("--scheme", choices=("https", "http"), default="https")
    make.add_argument("--expires-in", type=int, default=300)
    make.add_argument("--refresh-before", type=int, default=120)
    make.add_argument("--observe", type=int, default=60)
    for name in ("up", "run", "analyze", "serve-token", "serve-upstream"):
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
        elif args.command == "serve-token":
            serve_token(lab)
        elif args.command == "serve-upstream":
            serve_upstream(lab)
        else:
            cleanup(lab, None if args.no_export else args.export)


if __name__ == "__main__":
    main()
