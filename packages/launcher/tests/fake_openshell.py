# SPDX-License-Identifier: MIT
"""A stand-in for the OpenShell CLI in the launcher's tests (``fake_openshell`` in conftest).

Its providers and sandboxes are a JSON file, the one ``FAKE_OPENSHELL`` names, and what
it does goes in ``FAKE_JOURNAL`` as the parts' stand-ins' steps do. With ``FAKE_PARTS``
saying ``{"openshell": "forward-exits-once"}``, the first forward exits a moment after
it starts, as one does when its sandbox stops; with ``forward-exits-always``, every one
does; with ``create-fails``, ``sandbox create`` fails and makes nothing; with
``get-fails``, ``sandbox get`` cannot reach the gateway; with ``provider-fails``,
``provider create`` and ``update`` fail; with ``old-version``, ``--version`` names
OpenShell 0.1.3.

``provider create`` and ``update`` read their credentials from the environment, as
``--credential KEY`` does, and say the values on stdout and stderr, as a careless CLI
could: the caller must not show them. The SHA-256 of each value a provider holds is kept
in the state's ``provider_values`` (by provider and key), never the value; its profile in
``provider_types``, and its update count in ``provider_revisions``, which ``provider
list`` gives as ``revision``;
``provider profile import`` keeps the profile's ``id`` and its file in ``profile_files``,
and ``provider delete`` removes providers. With ``FAKE_OPENSHELL_CALLS``, each call's
arguments, environment and core-file limit go there, a JSON line each.

The runtime manager's tests drive it through the state file as well: its
``behaviour`` key (comma-separated) adds to ``FAKE_PARTS``'s, so a test can change it
between commands. ``create-provisioning`` leaves a new sandbox Provisioning;
``create-pending`` makes create fail after making the sandbox; ``get-gateway-not-found``
fails ``sandbox get`` with a gateway error whose text says "not found" (not absence);
``delete-ignored`` answers ``sandbox delete`` without deleting; ``exec-fails`` ends the
runtime's exec before it is ready and ``exec-exits`` soon after; ``exec-floods`` has it
write a line longer than 64 KiB and then far more than a pipe holds, then ``flood done``
and a ``flooded`` file beside the state file; ``exec-forges`` has it write the manager's
note as a record before it is ready and control's canary after (``FORGED_NOTE``,
``FORGED_CANARY``); ``exec-ignores-term`` has it ignore
SIGTERM (noting so), so only SIGKILL ends it. ``gateway-refuses`` fails every
``sandbox`` and ``provider`` command as a CLI whose gateway refuses connections does;
``create-silent`` fails ``sandbox create`` without a word on stderr; and
``create-rolls-back`` makes the sandbox Provisioning with a ``message``, answers one
``sandbox get`` with it and then removes it, as a gateway that rolled it back.
``sandbox get`` prints a sandbox as OpenShell 0.1.10 does: its labels at the top level, its
policy as the authored document, and no providers; ``sandbox list`` pages through them.
``sandbox create`` keeps its ``--driver-config-json``, its ``--label`` pairs, and its
``--provider`` names, and with any of them its policy (refusing a provider the state
lacks); with the state's ``record`` naming a file, it notes that file's content as it was
when create ran. Each create is listed in the state's ``created`` with its driver config
(``null`` without one), labels and the claim it mounts, and stays listed once its sandbox
is deleted. ``sandbox upload`` copies each file to ``uploads/<sandbox>/`` beside the state
file.

Gateway-managed refresh (OpenShell 0.1.12, as lab F21 found it): ``provider refresh
configure`` keeps a provider credential's refresh in the state's ``refresh`` (its client
ID and other plain material, the SHA-256 of each secret material it read from the
environment, never a value, the expiry it was given, its status and an epoch that each
configure moves); ``provider refresh status`` prints 0.1.12's table, its header in bold;
``provider refresh rotate`` mints, moving the expiry by the state's ``refresh_lifetime``
(3600 s by default), the provider's revision and its ``mints``, and prints "Rotation
requested", or with ``refresh-parks`` in the behaviour parks it as ``reauthorize``
(``refresh-rotate-fails`` makes it fail outright)
(``oauth_invalid_grant``) and prints "Rotation request recorded", both exit 0;
``provider refresh delete`` drops it; and ``provider update`` of a credential whose refresh
is configured fails, as the gateway refuses it. ``provider list`` gives each configured
credential's expiry in ``credential_expires_at_ms``. An auth sandbox's exec (``ss-auth-``)
runs the program it is given here, with this process's environment.

A fetch sandbox's exec (``ss-fetch-``) runs the fetch program here, the state's
``fetch_repos`` mapping each URL to a local repository it reaches over ``file``, or writes
the file the state's ``fetch_output`` names, as a sandbox that answers what it likes; with
``fetch_error`` it writes that to stderr and fails, and with ``fetch_hang`` it closes its
output and runs on.

Connector sandboxes (``ss-conn-``) have stand-ins of their own, from the state:
``fail_connector_create``, ``fail_connector_upload`` and ``fail_connector_exec`` fail that
many creates, uploads and execs; ``delete_delay`` keeps a deleted sandbox Deleting that
many seconds, ``undeletable`` names sandboxes a delete leaves, and ``refuse_delete`` fails
that many deletes outright. A sandbox is gone once removed, which for a connector's is
journaled (``sandbox gone``) and releases its claim, and ``detach_delay`` holds a released
claim that many seconds more: a sandbox whose claim another sandbox holds, or that is still
detaching, stays Provisioning (a Multi-Attach error). ``control_image`` and
``control_servers`` (by project) are the handshake's checks, which a connector of another
image, or serving another server, fails with control's conflict; ``connector-late-ready``
has it say it is ready 5 s late.

The runtime's exec writes ``runtime-<pid>.live`` (its sandbox's name) beside the state
file while it runs, and ends when its sandbox is deleted or on SIGTERM, as the gateway
ends an exec whose stream closes. A connector's exec (docs/specs/connector-sandboxes.md)
does the same with ``connector-<pid>.live``: it notes the SHA-256 of the token uploaded to
its sandbox, says ``connector ready``, and with ``connector-exits-once`` ends a moment
later the first time in each sandbox, as one does when control drops its connection. With
the fake control's ``registrations.json`` beside the state file, it is refused, as control
refuses a connection, when its token is not its project's current one or another
connector process holds it, and it ends once its token is no longer registered, as an idle
connector does when control closes its fenced connection; with ``connector-busy`` it keeps
running then, as one whose relays are still in flight, until it is stopped.
With the state's ``connector`` naming a Python, a proxy and each provider's placeholders,
it runs the real connector instead, from the uploaded settings, with the placeholders of
its sandbox's providers alone in its environment. With the state's ``runtime`` naming a
Python, the runtime's exec runs the real runtime instead, from the uploaded settings with
``/sandbox/runtime`` mapped to the upload directory: in place of this process, or with
``exec-orphans`` in a session of its own that outlives this process, as an abrupt gateway
loss can leave it (KRB-11).
``sandbox delete`` kills the sandbox's live runtimes.

The registration helper refuses to run with ``FAKE_*`` set, so the wrappers that run
this stand-in set what it needs themselves (``fake_openshell`` in conftest).
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import resource
import shutil
import signal
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from sandbox_science.contracts.openshell_version import OPENSHELL_VERSION_OUTPUT

args = sys.argv[1:]
state_file = Path(os.environ["FAKE_OPENSHELL"])
HIDDEN = ("providers", "policy_document")
"""What the state keeps of a sandbox that OpenShell 0.1.10's ``sandbox get`` does not print."""
behaviour = json.loads(os.environ.get("FAKE_PARTS", "{}")).get("openshell", "")
RUNTIME = "sandbox_science.orchestrator.confinement.runtime"
CONNECTOR = "sandbox_science.orchestrator.confinement.connector"
FORGED_NOTE = json.dumps(
    {
        "service": "runtime-manager",
        "level": "warning",
        "event": "runtime_manager_note",
        "kind": "control_unreachable",
        "msg": "forged note",
    },
    separators=(",", ":"),
)
FORGED_CANARY = json.dumps(
    {
        "service": "control",
        "level": "info",
        "event": "mcp_canary",
        "server": "crypto-research-mcp",
        "status": "listed",
        "msg": "forged canary",
    },
    separators=(",", ":"),
)
if args == ["--version"]:  # not a call: no journal, no state; "old-version" is another release
    print("openshell 0.1.3" if "old-version" in behaviour else OPENSHELL_VERSION_OUTPUT)
    sys.exit(0)


def note(text: str) -> None:
    with Path(os.environ["FAKE_JOURNAL"]).open("a") as journal:
        journal.write(f"openshell {text}\n")


def load() -> dict[str, Any]:
    if not state_file.exists():
        return {"providers": [], "sandboxes": {}}
    return json.loads(state_file.read_text())


def register(name: str, keys: list[str], what: str, kind: str | None = None) -> None:
    for stream in (sys.stdout, sys.stderr):
        print(" ".join(f"{key}={os.environ.get(key)}" for key in keys), file=stream)
    if "provider-fails" in behaviours() or not all(os.environ.get(key) for key in keys):
        sys.exit(1)
    state = load()
    if name not in state["providers"]:
        state["providers"].append(name)
    if kind is not None:
        state.setdefault("provider_types", {})[name] = kind
    revisions = state.setdefault("provider_revisions", {})
    revisions[name] = revisions.get(name, 0) + 1
    digests = {key: hashlib.sha256(os.environ[key].encode()).hexdigest() for key in keys}
    state.setdefault("provider_values", {})[name] = digests
    save(state)
    note(f"provider {what} {name} {' '.join(keys)}")


def credential_keys(rest: list[str]) -> list[str] | None:
    """The keys of ``--credential KEY`` pairs, or None if ``rest`` is anything else."""
    if len(rest) % 2 or not rest or any(flag != "--credential" for flag in rest[::2]):
        return None
    return rest[1::2]


def save(state: dict[str, Any]) -> None:
    # In one step: the manager's exec watches the state while other commands change it.
    temporary = state_file.with_name(f".{state_file.name}.{os.getpid()}")
    temporary.write_text(json.dumps(state))
    temporary.replace(state_file)


def behaviours() -> set[str]:
    return {*behaviour.split(","), *str(load().get("behaviour", "")).split(",")} - {""}


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # a zombie child of a test process counts as gone
        return Path(f"/proc/{pid}/stat").read_text().split(") ")[-1][0] != "Z"
    except OSError:
        return True


def live(name: str | None = None) -> list[tuple[Path, int]]:
    """The live runtime and connector markers, of one sandbox or of all."""
    found = []
    folder = state_file.parent
    markers = [*folder.glob("runtime-*.live"), *folder.glob("connector-*.live")]
    for marker in markers:
        pid = int(marker.name.split("-")[1].split(".")[0])
        try:
            owner = marker.read_text()
        except FileNotFoundError:
            continue
        if (name is None or owner == name) and alive(pid):
            found.append((marker, pid))
    return found


def fetch(name: str, command: list[str]) -> None:
    """A fetch sandbox's exec: the fetch program, run here with the state's ``fetch_repos``
    standing for the hosts, each URL a local repository reached over ``file``; or, with the
    state's ``fetch_output``, that file's bytes, as a sandbox that answers what it likes."""
    state = load()
    note(f"exec {name} fetch {' '.join(command[4:])}")
    if name not in state["sandboxes"]:
        print("error: sandbox not found", file=sys.stderr)
        sys.exit(1)
    if output := state.get("fetch_output"):
        sys.stdout.buffer.write(Path(output).read_bytes())
        sys.exit(0)
    if said := state.get("fetch_error"):
        sys.stderr.write(said)
        sys.exit(1)
    if state.get("fetch_hang"):
        # Its output closed, and running on: only a kill ends it.
        os.close(1)
        os.close(2)
        time.sleep(60)
        sys.exit(0)
    _, isolated, flag, program, origin, ref, path, _ = command
    local = state.get("fetch_repos", {}).get(origin, origin)
    os.execv(sys.executable, [sys.executable, isolated, flag, program, local, ref, path, "file"])  # noqa: S606


def auth(name: str, command: list[str]) -> None:
    """An auth sandbox's exec: its program, run here with this environment's proxy and CA."""
    note(f"exec {name} auth")
    if name not in load()["sandboxes"]:
        print("error: sandbox not found", file=sys.stderr)
        sys.exit(1)
    _, isolated, flag, program, *hosts = command
    os.execv(sys.executable, [sys.executable, isolated, flag, program, *hosts])  # noqa: S606


REFRESH_HEADER = (
    "PROVIDER", "CREDENTIAL_KEY", "STRATEGY", "STATUS", "RECOVERY", "EXPIRES_AT",
    "NEXT_REFRESH", "LAST_REFRESH", "FAILURE_CODE", "MATERIAL_SECRETS", "LAST_ERROR",
)  # fmt: skip
WIDTHS = (24, 28, 28, 24, 18, 20, 20, 20, 44, 32)


def refresh(rest: list[str]) -> None:
    """``provider refresh configure|status|rotate|delete``, as 0.1.12 has them."""
    step, name, *options = rest
    pairs = dict(zip(options[::2], options[1::2], strict=False))
    key = pairs.get("--credential-key")
    state = load()
    configs = state.setdefault("refresh", {})
    if name not in state["providers"]:
        print(f"error: provider '{name}' not found", file=sys.stderr)
        sys.exit(1)
    if step == "configure":
        material, secrets_ = {}, {}
        for flag, value in zip(options[::2], options[1::2], strict=False):
            if flag == "--material":
                field, _, given = value.partition("=")
                material[field] = given
            elif flag == "--secret-material-env":
                field, _, variable = value.partition("=")
                given = os.environ.get(variable or field, "")
                if not given:
                    print(f"error: {variable or field} is not set", file=sys.stderr)
                    sys.exit(1)
                secrets_[field] = hashlib.sha256(given.encode()).hexdigest()
        if "refresh-configure-fails" in behaviours():
            print("error: the gateway refused the refresh configuration", file=sys.stderr)
            sys.exit(1)
        expires = pairs.get("--credential-expires-at")
        # Each configure is a new authorization epoch, whether or not one was deleted.
        epochs = state.setdefault("refresh_epochs", {})
        epoch = epochs[name] = int(epochs.get(name, 0)) + 1
        configs[name] = {
            "key": key, "strategy": pairs.get("--strategy"), "material": material,
            "secrets": secrets_, "expires_at_ms": int(expires) if expires else None,
            "status": "configured", "recovery": None, "failure": None, "epoch": epoch,
            "mints": 0,
        }  # fmt: skip
        save(state)
        note(f"provider refresh configure {name} {key}")
        print(f"\u2713 Configured refresh for {name} {key}")
        return
    found = configs.get(name)
    if step == "status":
        if found is None:
            print(f"No refresh configurations found for provider '{name}'.")
            return
        expires = found.get("expires_at_ms")
        shown = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(expires / 1000)) if expires else "-"
        cells = (
            name, found["key"], "oauth2_refresh_token", found["status"],
            found.get("recovery") or "-", shown, "-", "-", found.get("failure") or "-", "-",
        )  # fmt: skip
        head = "  ".join(f"{h:<{w}}" for h, w in zip(REFRESH_HEADER, WIDTHS, strict=False))
        print(f"\x1b[1m{head}  {REFRESH_HEADER[-1]}\x1b[0m")
        print("  ".join(f"{c:<{w}}" for c, w in zip(cells, WIDTHS, strict=True)) + "  ")
        return
    if found is None or found["key"] != key:
        print(f"No refresh config found for provider '{name}' credential '{key}'.")
        if step == "delete":
            return
        sys.exit(1)
    if step == "delete":
        del configs[name]
        save(state)
        note(f"provider refresh delete {name} {key}")
        print(f"\u2713 Deleted refresh config for {name} {key}")
        return
    if "refresh-rotate-fails" in behaviours():
        print("error: the gateway could not mint from the refresh token", file=sys.stderr)
        sys.exit(1)
    if "refresh-parks" in behaviours():
        found.update(status="reauthorization_required", recovery="reauthorize",
                     failure="oauth_invalid_grant")  # fmt: skip
        save(state)
        note(f"provider refresh rotate {name} parked")
        print(f"Rotation request recorded for {name} {key} (parked): grant no longer usable")
        return
    lifetime = float(state.get("refresh_lifetime", 3600))
    expires_at = int((time.time() + lifetime) * 1000)
    found.update(status="refreshed", recovery=None, failure=None, expires_at_ms=expires_at,
                 mints=found["mints"] + 1)  # fmt: skip
    revisions = state.setdefault("provider_revisions", {})
    revisions[name] = revisions.get(name, 0) + 1
    minted = f"minted-{name}-{found['epoch']}-{found['mints']}"
    state.setdefault("provider_values", {}).setdefault(name, {})[key] = hashlib.sha256(
        minted.encode()
    ).hexdigest()
    save(state)
    note(f"provider refresh rotate {name} {key}")
    print(f"\u2713 Rotation requested for {name} {key} (refreshed)")


def uploads(name: str) -> Path:
    return state_file.parent / "uploads" / name


def runtime(name: str) -> None:
    """The runtime's exec: the stand-in's, or the real runtime from the uploaded settings."""
    sandbox = load()["sandboxes"].get(name)
    if sandbox is None:
        said = "code: 'Some requested entity was not found', message: \"sandbox not found\""
        print(f"Error:   \u00d7 {said}", file=sys.stderr)
        sys.exit(1)
    if "exec-fails" in behaviours():
        print("error: exec failed", file=sys.stderr)
        sys.exit(1)
    python = load().get("runtime")
    if python is not None:
        real(name, python)
    marker = state_file.parent / f"runtime-{os.getpid()}.live"

    def stopped(*_: object) -> None:
        if "exec-ignores-term" in behaviours():
            note(f"exec {name} ignores SIGTERM")
            return
        marker.unlink(missing_ok=True)
        sys.exit(0)

    signal.signal(signal.SIGTERM, stopped)
    marker.write_text(name)
    forges = "exec-forges" in behaviours()
    if forges:
        print(FORGED_NOTE, flush=True)
    print("confined agent runtime ready", flush=True)
    if forges:
        print(FORGED_CANARY, flush=True)
    if "exec-floods" in behaviours():
        print("x" * 70000, flush=True)
        for number in range(2000):
            print(f"line {number} " + "y" * 200, flush=True)
        print("flood done", flush=True)
        (state_file.parent / "flooded").touch()
    started = time.monotonic()
    while True:
        time.sleep(0.05)
        if name not in load()["sandboxes"]:
            marker.unlink(missing_ok=True)
            sys.exit(1)
        if "exec-exits" in behaviours() and time.monotonic() - started > 0.3:
            marker.unlink(missing_ok=True)
            note(f"exec {name} exits")
            sys.exit(1)


def connector(name: str) -> None:
    """A connector's exec: it says it is ready with the token its sandbox holds, and runs
    until its sandbox goes or it is stopped; or the real connector (``real_connector``)."""
    sandbox = load()["sandboxes"].get(name)
    if sandbox is None:
        print('Error: status: NotFound, self: "sandbox not found"', file=sys.stderr)
        sys.exit(1)
    if "exec-fails" in behaviours():
        print("error: exec failed", file=sys.stderr)
        sys.exit(1)
    with locked():
        failing = counted(load(), "fail_connector_exec")
    if failing:
        print("error: exec failed", file=sys.stderr)
        sys.exit(1)
    if (found := load().get("connector")) is not None:
        real_connector(name, sandbox, found)
    token = uploads(name) / "connector.token"
    digest = hashlib.sha256(token.read_bytes().strip()).hexdigest() if token.exists() else "none"
    marker = state_file.parent / f"connector-{os.getpid()}.live"
    state = load()
    settings_file = uploads(name) / "connector.json"
    settings = json.loads(settings_file.read_text()) if settings_file.exists() else {}
    named = state.get("control_servers", {}).get(settings.get("project"))
    image = state.get("control_image")
    if (image is not None and sandbox.get("image") != image) or (
        named is not None and set(settings.get("servers", {})) - set(named)
    ):
        note(f"connector {name} refused")
        print(
            "connector stopped: conflict: connector project, image or servers mismatch",
            flush=True,
        )
        sys.exit(1)

    with locked():
        refused = refusal(settings.get("project"), digest)
        if refused is None:
            marker.with_suffix(".digest").write_text(digest)
    if refused is not None:
        note(f"connector {name} refused: {refused}")
        print(f"connector stopped: {refused}", flush=True)
        sys.exit(1)

    def stopped(*_: object) -> None:
        marker.unlink(missing_ok=True)
        sys.exit(0)

    signal.signal(signal.SIGTERM, stopped)
    marker.write_text(name)
    note(f"connector {name} token {digest[:16]}")
    if "connector-late-ready" in behaviours():
        time.sleep(5)
    print("connector ready", flush=True)
    once = state_file.parent / f"connector-exited-{name}"
    exits = "connector-exits-once" in behaviours() and not once.exists()
    started = time.monotonic()
    while True:
        time.sleep(0.05)
        if name not in load()["sandboxes"]:
            marker.unlink(missing_ok=True)
            sys.exit(1)
        if exits and time.monotonic() - started > 0.3:
            once.touch()
            marker.unlink(missing_ok=True)
            note(f"connector {name} exits")
            sys.exit(1)
        if not current(settings.get("project"), digest) and "connector-busy" not in behaviours():
            # Control closes an idle connection whose token it no longer registers.
            marker.unlink(missing_ok=True)
            note(f"connector {name} closed: its token is no longer registered")
            print("connector stopped: control closed its connection", flush=True)
            sys.exit(0)


def current(project: object, digest: str) -> bool:
    """Whether the fake control registers ``project`` with the token of SHA-256 ``digest``;
    true without a registrations file, where nothing is checked."""
    registrations = state_file.parent / "registrations.json"
    try:
        return json.loads(registrations.read_text()).get(str(project)) == digest
    except FileNotFoundError:
        return True


def refusal(project: object, digest: str) -> str | None:
    """What control answers a connection of ``project``'s that presents the token of SHA-256
    ``digest``, as the fake control registered it: refused when it is not the project's
    current token, or another connection holds it; None for one accepted. Without a
    registrations file nothing is checked."""
    registrations = state_file.parent / "registrations.json"
    if not registrations.exists():
        return None
    if json.loads(registrations.read_text()).get(str(project)) != digest:
        return "control refused its token: not the project's current one"
    for marker, _ in live():
        held = marker.with_suffix(".digest")
        if marker.name.startswith("connector-") and held.exists() and held.read_text() == digest:
            return "conflict: a connector of this project already holds the token"
    return None


def document(policy: str) -> object:
    """A policy as OpenShell 0.1.10's ``sandbox get -o json`` gives it: the authored document
    as JSON, not its YAML text."""
    import yaml

    try:
        return yaml.safe_load(policy)
    except yaml.YAMLError:
        return policy


def real_connector(name: str, sandbox: dict[str, Any], found: dict[str, Any]) -> None:
    """The real connector in place of this process, from the settings uploaded to its
    sandbox: ``/sandbox/connector`` mapped to the upload directory, control's listener
    reached on this host, each server behind the test's proxy for this sandbox
    (``proxy``), and in its environment the placeholders of the providers attached to its
    sandbox (``placeholders``), and of no other."""
    directory = uploads(name)
    settings = json.loads((directory / "connector.json").read_text())
    settings["control_url"] = settings["control_url"].replace(
        "//host.openshell.internal:", "//127.0.0.1:"
    )
    settings["token_file"] = str(directory / Path(settings["token_file"]).name)
    for server, entry in settings["servers"].items():
        entry["url"] = f"{found['proxy']}/{name}/{server}"
    settings["image_record"] = str(state_file.parent / "image.json")
    local = directory / "local-connector.json"
    local.write_text(json.dumps(settings))
    placeholders: dict[str, dict[str, str]] = found["placeholders"]
    variables = {variable for held in placeholders.values() for variable in held}
    held: dict[str, str] = {}
    for provider in sandbox.get("providers", []):
        held |= placeholders.get(provider, {})
    env = {key: value for key, value in os.environ.items() if key not in variables} | held
    note(f"connector {name} placeholders {json.dumps(held, sort_keys=True)}")
    (state_file.parent / f"connector-{os.getpid()}.live").write_text(name)
    python = found["python"]
    os.execve(python, [python, "-m", CONNECTOR, "--settings", str(local)], env)  # noqa: S606


def real(name: str, python: str) -> None:
    directory = uploads(name)
    settings = json.loads((directory / "runtime.json").read_text())
    for key, value in list(settings.items()):
        if isinstance(value, str) and value.startswith("/sandbox/runtime/"):
            settings[key] = str(directory / value.removeprefix("/sandbox/runtime/"))
    settings["scratch"] = str(directory / "scratch")
    settings["image_record"] = str(state_file.parent / "image.json")
    local = directory / "local-runtime.json"
    local.write_text(json.dumps(settings))
    command = [python, "-m", RUNTIME, "--settings", str(local)]
    if "exec-orphans" not in behaviours():
        (state_file.parent / f"runtime-{os.getpid()}.live").write_text(name)
        os.execv(python, command)  # noqa: S606
    log = directory / f"runtime-{time.monotonic_ns()}.log"
    with log.open("w") as output:
        child = subprocess.Popen(
            command, stdout=output, stderr=subprocess.STDOUT, start_new_session=True
        )
    (state_file.parent / f"runtime-{child.pid}.live").write_text(name)
    note(f"exec {name} orphan {child.pid}")
    with log.open() as output:
        while True:
            line = output.readline()
            if line:
                print(line.rstrip(), flush=True)
            elif child.poll() is not None:
                sys.exit(child.returncode)
            else:
                time.sleep(0.05)


def forward(local: str) -> None:
    def stopped(*_: object) -> None:
        note("forward stop")
        sys.exit(0)

    signal.signal(signal.SIGTERM, stopped)
    host, port = local.rsplit(":", 1)
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind((host, int(port)))
    listener.listen()
    listener.settimeout(0.1)
    note("forward start")
    marker = state_file.with_name("forward-exited")
    started = time.monotonic()
    while True:
        once = "forward-exits-once" in behaviours() and not marker.exists()
        if (once or "forward-exits-always" in behaviours()) and time.monotonic() - started > 0.5:
            marker.touch()
            note("forward exits")
            sys.exit(1)
        try:
            connection, _ = listener.accept()
        except TimeoutError:
            continue
        connection.close()


def gone(state: dict[str, Any], name: str) -> None:
    """A sandbox the gateway confirms deleted: removed, its processes ended, its claim
    released (to be attached again once ``detach_delay`` has passed)."""
    sandbox = state["sandboxes"].pop(name)
    claim = sandbox.get("claim")
    if claim:
        state.setdefault("released", {})[claim] = time.time()
    for marker, pid in live(name):
        os.kill(pid, signal.SIGKILL)
        marker.unlink(missing_ok=True)
    if name.startswith("ss-conn-"):  # what the connectors' claim check reads
        note(f"sandbox gone {name}")


def sweep(state: dict[str, Any]) -> None:
    """The deletions whose delay has passed, made; saved when any was."""
    due = [
        name
        for name, sandbox in state["sandboxes"].items()
        if sandbox.get("deleting_until") is not None and time.time() >= sandbox["deleting_until"]
    ]
    for name in due:
        gone(state, name)
    if due:
        save(state)


def claim_busy(state: dict[str, Any], name: str, sandbox: dict[str, Any]) -> str | None:
    """Why a sandbox's claim cannot be attached now: another sandbox holds it, or it is
    still detaching from the node of one that went."""
    claim = sandbox.get("claim")
    if not claim:
        return None
    for other, found in state["sandboxes"].items():
        if other != name and found.get("claim") == claim:
            return f"Multi-Attach error for volume {claim}: {other} holds it"
    released = state.get("released", {}).get(claim)
    if released is not None and time.time() < released + float(state.get("detach_delay", 0)):
        return f"Multi-Attach error for volume {claim}: it is still detaching"
    return None


def counted(state: dict[str, Any], key: str) -> bool:
    """Whether one of the ``key`` failures the state asks for happens now, counted down."""
    left = int(state.get(key, 0))
    if left <= 0:
        return False
    state[key] = left - 1
    save(state)
    return True


@contextlib.contextmanager
def locked() -> Any:
    """The state file to this process alone while it reads and writes it: the manager runs
    the CLI for several sandboxes at once, and a gateway's deletions never undo another's."""
    with (state_file.parent / ".openshell.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


if args[:2] != ["sandbox", "exec"] and args[:1] != ["forward"]:
    # A short command holds the state for its whole run; a long one, an exec or a
    # forward, only for each change it makes.
    _held = contextlib.ExitStack()
    _held.enter_context(locked())

if calls := os.environ.get("FAKE_OPENSHELL_CALLS"):
    with Path(calls).open("a") as log:
        core = resource.getrlimit(resource.RLIMIT_CORE)
        log.write(json.dumps({"argv": args, "env": dict(os.environ), "core": core}) + "\n")

if "gateway-refuses" in behaviours() and args[:1] in (["sandbox"], ["provider"]):
    print(
        "\x1b[31mError:\x1b[0m   \u00d7 transport error\n"
        "  \u2570\u2500\u25b6 tcp connect error: Connection refused (os error 111)",
        file=sys.stderr,
    )
    sys.exit(1)

match args:
    case ["provider", "profile", "list", "-o", "json"]:
        print(json.dumps({"profiles": [{"id": found} for found in load().get("profiles", [])]}))
    case ["provider", "profile", "lint" | "import" as step, "-f", profile]:
        if not Path(profile).is_file():
            print(f"error: no profile at {profile}", file=sys.stderr)
            sys.exit(1)
        text = Path(profile).read_text()
        named = [line[3:].strip() for line in text.splitlines() if line.startswith("id:")]
        if step == "import":
            state = load()
            found = named[0] if named else "cloudflare-access"
            state["profiles"] = [*state.get("profiles", []), found]
            state.setdefault("profile_files", {})[found] = text
            save(state)
        note(f"provider profile {step} {Path(profile).name}")
    case ["provider", "create", "--name", name, "--type", kind, *rest] if (
        keys := credential_keys(rest)
    ) is not None:
        if kind not in {"cloudflare-access", *load().get("profiles", [])}:
            print(f"error: no provider profile {kind}", file=sys.stderr)
            sys.exit(1)
        if name in load()["providers"]:
            print(f"error: provider {name} exists", file=sys.stderr)
            sys.exit(1)
        register(name, keys, f"create {kind}", kind)
    case ["provider", "update", name, *rest, "--wait"] if (
        keys := credential_keys(rest)
    ) is not None:
        if name not in load()["providers"]:
            sys.exit(1)
        if load().get("refresh", {}).get(name, {}).get("key") in keys:
            print("error: the credential's refresh is gateway-managed", file=sys.stderr)
            sys.exit(1)
        register(name, keys, "update")
    case ["provider", "refresh", "configure" | "status" | "rotate" | "delete", _, *_]:
        refresh(args[2:])
    case ["provider", "delete", *names] if names:
        state = load()
        for name in names:
            if name in state["providers"]:
                state["providers"].remove(name)
            for key in ("provider_types", "provider_values", "refresh"):
                state.get(key, {}).pop(name, None)
            note(f"provider delete {name}")
        save(state)
    case ["provider", "list", "-o", "json"]:
        state = load()
        types, revisions = state.get("provider_types", {}), state.get("provider_revisions", {})
        refreshed = state.get("refresh", {})
        providers = [
            {
                "name": name,
                "type": types.get(name, "cloudflare-access"),
                **({"revision": str(revisions[name])} if name in revisions else {}),
                **(
                    {"credential_expires_at_ms": {refreshed[name]["key"]: expires}}
                    if (expires := refreshed.get(name, {}).get("expires_at_ms"))
                    else {}
                ),
            }
            for name in state["providers"]
        ]
        print(json.dumps({"providers": providers}))
    case ["sandbox", "get", name, "-o", "json"]:
        if "get-fails" in behaviours():
            print("error: the gateway is not reachable", file=sys.stderr)
            sys.exit(1)
        if "get-gateway-not-found" in behaviours():
            said = (
                "code: 'The service is currently unavailable', message: "
                '"tcp connect error: gateway endpoint not found"'
            )
            print(f"\x1b[31mError:\x1b[0m   \u00d7 {said}", file=sys.stderr)
            sys.exit(1)
        state = load()
        sweep(state)
        found = state["sandboxes"].get(name)
        if found is not None and found.pop("rolls_back", False):
            gone(state, name)  # this answer is the last before the rollback
            save(state)
        if found is not None and found.get("phase") == "Ready":
            busy = claim_busy(state, name, found)
            if busy is not None:
                found = {**found, "phase": "Provisioning", "message": busy}
        if found is None:
            # As OpenShell 0.1.12's CLI reports the gateway's NotFound (babbage, 2026-12-12).
            said = "code: 'Some requested entity was not found', message: \"sandbox not found\""
            print(f"\x1b[31mError:\x1b[0m   \u00d7 {said}", file=sys.stderr)
            sys.exit(1)
        # As OpenShell 0.1.10 prints it: its labels at the top level, its policy as the
        # authored document, and no providers.
        shown = {key: value for key, value in found.items() if key not in HIDDEN}
        if isinstance(found.get("policy"), str):
            shown["policy"] = found.get("policy_document") or document(found["policy"])
        print(json.dumps({"name": name, **shown}))
    case ["sandbox", "list", "--page-size", size, *rest] if rest[-2:] == ["-o", "json"]:
        state = load()
        sweep(state)
        start = int(rest[1]) if rest[:1] == ["--page-token"] else 0
        names = sorted(state["sandboxes"])
        page = names[start : start + int(size)]
        listed = [
            {
                "name": listed_name,
                "id": state["sandboxes"][listed_name].get("id"),
                "phase": state["sandboxes"][listed_name].get("phase"),
                "labels": state["sandboxes"][listed_name].get("labels", {}),
            }
            for listed_name in page
        ]
        following = start + len(page)
        token = str(following) if following < len(names) else ""
        print(json.dumps({"sandboxes": listed, "next_page_token": token}))
    case [
        "sandbox", "create", "--name", name, "--from", image, "--policy", policy,
        "--provider", provider, "--no-auto-providers", "--detach", "--", *command,
    ]:  # fmt: skip
        if not Path(policy).is_file():
            sys.exit(2)
        if "create-fails" in behaviours():
            print(f"error: sandbox {name} already exists", file=sys.stderr)
            sys.exit(1)
        state = load()
        state["sandboxes"][name] = {
            "id": uuid.uuid4().hex,
            "phase": "Ready",
            "image": image,
            "providers": [provider],
            "policy": Path(policy).read_text(),
            "policy_document": document(Path(policy).read_text()),
        }
        state.setdefault("created", []).append({"name": name, "driver_config": None, "labels": {}})
        save(state)
        note(f"sandbox create {name} {image} provider {provider} {' '.join(command)}")
    case ["sandbox", "create", "--name", name, "--from", image, "--policy", policy, *rest] if (
        rest and rest[0] in ("--no-auto-providers", "--driver-config-json", "--provider", "--label")
    ):
        placement = rest[:2] if rest[:1] == ["--driver-config-json"] else []
        tail = rest[len(placement) :]
        attached: list[str] = []
        while tail[:1] == ["--provider"] and len(tail) > 1:
            attached.append(tail[1])
            tail = tail[2:]
        labels: dict[str, str] = {}
        while tail[:1] == ["--label"] and len(tail) > 1:
            key, _, value = tail[1].partition("=")
            labels[key] = value
            tail = tail[2:]
        if tail[:3] != ["--no-auto-providers", "--detach", "--"]:
            print(f"openshell: unexpected arguments {args}", file=sys.stderr)
            sys.exit(64)
        command = tail[3:]
        if "create-fails" in behaviours():
            print("error: create failed", file=sys.stderr)
            sys.exit(1)
        if "create-silent" in behaviours():
            sys.exit(1)
        state = load()
        sweep(state)
        if name.startswith("ss-conn-") and counted(state, "fail_connector_create"):
            print("error: the gateway refused the create", file=sys.stderr)
            sys.exit(1)
        if record := state.get("record"):
            seen = Path(record).read_text() if Path(record).exists() else "none"
            note(f"record at create {seen.strip()}")
        phase = "Provisioning" if "create-provisioning" in behaviours() else "Ready"
        made: dict[str, Any] = {"id": uuid.uuid4().hex, "phase": phase, "image": image}
        if "create-rolls-back" in behaviours():
            made |= {
                "phase": "Provisioning",
                "message": "sandbox did not become ready within the bootstrap grace",
                "rolls_back": True,
            }
        if placement:
            made["driver_config"] = placement[-1]
            made["policy"] = Path(policy).read_text()
            volumes = json.loads(placement[-1])["kubernetes"].get("volumes", [])
            if volumes:
                made["claim"] = volumes[0]["persistent_volume_claim"]["claim_name"]
        if labels:
            made["labels"] = labels
            made["policy"] = Path(policy).read_text()
        if attached:
            missing = [provider for provider in attached if provider not in state["providers"]]
            if missing:
                print(f"error: provider '{missing[0]}' not found", file=sys.stderr)
                sys.exit(1)
            made["providers"] = attached
            made["policy"] = Path(policy).read_text()
        if "policy" in made:
            made["policy_document"] = document(made["policy"])
        state["sandboxes"][name] = made
        state.setdefault("created", []).append(
            {
                "name": name,
                "driver_config": placement[-1] if placement else None,
                "labels": labels,
                "claim": made.get("claim"),
            }
        )
        save(state)
        with_providers = "".join(f" provider {provider}" for provider in attached)
        note(f"sandbox create {name} {image}{with_providers} {' '.join(command)}")
        if "create-pending" in behaviours():
            print("error: timed out waiting for the gateway", file=sys.stderr)
            sys.exit(1)
    case ["sandbox", "exec", "-n", name, "--no-tty", "--no-login-shell", "--", *command] if (
        name.startswith("ss-fetch-")
    ):
        fetch(name, command)
    case ["sandbox", "exec", "-n", name, "--no-tty", "--no-login-shell", "--", *command] if (
        name.startswith("ss-auth-")
    ):
        auth(name, command)
    case ["sandbox", "exec", "-n", name, "--no-tty", "--no-login-shell", "--", *command]:
        note(f"exec {name} {' '.join(command)}")
        if RUNTIME in command:
            runtime(name)
        if CONNECTOR in command:
            connector(name)
        if command[:2] == ["chmod", "600"]:
            for remote in command[2:]:
                copied = uploads(name) / Path(remote).name
                if copied.exists():
                    copied.chmod(0o600)
    case ["sandbox", "upload", "--no-git-ignore", name, local, remote]:
        if not Path(local).is_file():
            sys.exit(2)
        if name.startswith("ss-conn-") and counted(load(), "fail_connector_upload"):
            print("error: the upload failed", file=sys.stderr)
            sys.exit(1)
        uploads(name).mkdir(parents=True, exist_ok=True)
        shutil.copyfile(local, uploads(name) / Path(remote).name)
        note(f"upload {name} {Path(local).name} {remote}")
    case ["sandbox", "delete", name]:
        state = load()
        sweep(state)
        if counted(state, "refuse_delete"):
            print("error: the gateway refused the delete", file=sys.stderr)
            sys.exit(1)
        sandbox = state["sandboxes"].get(name)
        if (
            "delete-ignored" not in behaviours()
            and name not in state.get("undeletable", [])
            and sandbox is not None
        ):
            delay = float(state.get("delete_delay", 0))
            if delay > 0:
                sandbox["phase"] = "Deleting"
                sandbox.setdefault("deleting_until", time.time() + delay)
            else:
                gone(state, name)
        save(state)
        note(f"sandbox delete {name}")
    case ["forward", "service", "--target-port", "8080", "--local", local, _]:
        forward(local)
    case _:
        print(f"openshell: unexpected arguments {args}", file=sys.stderr)
        sys.exit(64)
