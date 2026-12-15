# SPDX-License-Identifier: MIT
"""The operator's ``managed`` commands of ``sandbox-science-harness``
(docs/specs/managed-connectors-and-skills.md, MC-7 to MC-9): the managed servers,
credentials, connector projects, assignments and skill sources in the control store of
``--state-dir``, changed through the same operations as the web app's, and ``apply`` of a
declarative file, with its dry run. Each prints JSON, and each change is attributed to
the login name the command runs under, as ``cli:<name>``. A credential is read from a
private file or named environment variables, sealed in this process to the registrar's
public key (``key`` prints it), and stored only as its envelope, which no command prints.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import json
import os
import select
import sys
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qsl, urlsplit, urlunsplit

from pydantic import BaseModel, ValidationError

from sandbox_science.contracts.oauth import server_of
from sandbox_science.contracts.sealing import Envelope, SealingKey

from .control import ControlError, ControlStore
from .control.errors import INVALID_REQUEST, UNAVAILABLE
from .control.store import store_path
from .managed import (
    INTERACTIVE,
    Actor,
    Assignment,
    ManagedRecords,
    Project,
    Server,
    Source,
    connections,
    credentials,
    declared,
    fetches,
    owner,
    pins,
)
from .managed.credentials import from_environment, from_file
from .managed.records import KINDS


def managed(args: argparse.Namespace) -> int:
    if args.action == "seal":
        return _printed(lambda: _sealed(args))
    with contextlib.closing(ControlStore(store_path(args.state_dir))) as control:
        records = ManagedRecords(control)
        return _printed(lambda: _action(records, args, Actor(way="cli", name=_login())))


def _printed(made: Callable[[], object]) -> int:
    """``made``'s answer as JSON, or its refusal as an error line."""
    try:
        shown = made()
    except ControlError as error:
        print(f"error: {error.kind}: {error.message}", file=sys.stderr)
        return 1
    except ValidationError as error:
        problems = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in error.errors())
        print(f"error: {INVALID_REQUEST}: {problems}", file=sys.stderr)
        return 1
    print(json.dumps(shown, indent=2))
    return 0


NOT_REVOKED = (
    "note: this is not a revocation (MC-23): a connector sandbox already running may keep the "
    "old value for the connections it opens; revoke it upstream if it must stop working"
)


def _sealed(args: argparse.Namespace) -> object:
    """``seal``: a server's credential sealed on the operator's machine, with no control
    store, to the key ``managed key`` printed, for the server ``managed show server``
    printed; only the envelope it prints goes to the deployment (``credential set
    --envelope -``), so that no value enters control's container (MC-9, MC-21)."""
    shown, record = _object(args.key), _object(args.server).get("record", {})
    key = SealingKey.model_validate({k: shown.get(k) for k in ("deployment", "key")})
    if shown.get("id") not in (None, key.id):
        raise ControlError(INVALID_REQUEST, f"{args.key} names another key's ID")
    if not isinstance(record, dict):
        raise ControlError(INVALID_REQUEST, f"{args.server} is not server {args.name} shown")
    record = cast(dict[str, Any], record)
    if record.get("kind") != "server" or record.get("name") != args.name:
        raise ControlError(INVALID_REQUEST, f"{args.server} is not server {args.name} shown")
    server = Server.model_validate(record.get("body"))
    names = dict(_pairs(args.from_env or []))
    values = from_file(args.from_file, server.keys()) if args.from_file else None
    values = values or from_environment(names, server.keys())
    return credentials.seal_for(key, args.name, server, values).model_dump(mode="json")


def _object(path: Path) -> dict[str, Any]:
    """A small JSON object from a file, or standard input for ``-``."""
    try:
        found = json.loads(_bounded(path))
    except ValueError:
        raise ControlError(INVALID_REQUEST, f"{path} is not JSON") from None
    if not isinstance(found, dict):
        raise ControlError(INVALID_REQUEST, f"{path} is not a JSON object")
    return cast(dict[str, Any], found)


def _bounded(path: Path) -> bytes:
    """A small JSON file's bytes, or standard input's for ``-``."""
    try:
        raw = sys.stdin.buffer.read(65537) if str(path) == "-" else path.read_bytes()[:65537]
    except OSError as error:
        raise ControlError(INVALID_REQUEST, f"cannot read {path}: {error.strerror}") from None
    if len(raw) > 65536:
        raise ControlError(INVALID_REQUEST, f"{path} is over 64 KiB")
    return raw


def _action(records: ManagedRecords, args: argparse.Namespace, actor: Actor) -> object:
    expected = args.expected if "expected" in args else 0
    match args.action, getattr(args, "verb", None):
        case "list", _:
            return _shown(records.records(args.kind, removed=args.removed))
        case "show", _:
            found = records.record(args.kind, args.name)
            label = found.owner.removeprefix("file:") if found.owner != INTERACTIVE else None
            events = records.events(kind=args.kind, name=args.name, limit=20)
            applied = records.applied(label) if label is not None else None
            return {"record": _shown(found), "applied": applied, "events": _shown(events)}
        case "events", _:
            return _shown(records.events(kind=args.kind, name=args.name, limit=args.limit))
        case "server", "add":
            body = _server(args, None)
            return _shown(records.add(actor, "server", args.name, body, expected=expected))
        case "server", "change":
            body = _server(args, cast(Server, records.record("server", args.name).body))
            return _shown(records.change(actor, "server", args.name, body, expected=expected))
        case "server", "disable":
            return _shown(records.disable(actor, args.name, expected=expected))
        case "server", "restore":
            return _shown(records.restore(actor, args.name, expected=expected))
        case "credential", "set":
            if args.envelope is not None:
                try:
                    envelope = Envelope.model_validate_json(_bounded(args.envelope))
                except ValidationError:  # never its text, which would repeat the envelope
                    raise ControlError(INVALID_REQUEST, "that is not a sealed envelope") from None
            else:
                server = cast(Server, records.record("server", args.name).body)
                names = dict(_pairs(args.from_env or []))
                values = from_file(args.from_file, server.keys()) if args.from_file else None
                values = values or from_environment(names, server.keys())
                envelope = credentials.seal(records, args.name, values)
            made = credentials.set_sealed(records, actor, args.name, envelope, expected=expected)
            if expected:
                print(NOT_REVOKED, file=sys.stderr)  # a rotation
            return _shown(made)
        case "key", _:
            key = credentials.sealing_key(credentials.state_dir(records))
            return {**key.model_dump(mode="json"), "id": key.id}
        case "credential", "withdraw":
            made = records.remove(actor, "credential", args.name, expected=expected)
            print(NOT_REVOKED, file=sys.stderr)
            return _shown(made)
        case "project", "add":
            return _shown(records.add(actor, "project", args.name, Project(), expected=expected))
        case "assign", _:
            name = f"{args.project}/{args.server}"
            return _shown(records.add(actor, "assignment", name, Assignment(), expected=expected))
        case "unassign", _:
            name = f"{args.project}/{args.server}"
            return _shown(records.remove(actor, "assignment", name, expected=expected))
        case "source", "add":
            body = _source(args, None)
            return _shown(records.add(actor, "source", args.name, body, expected=expected))
        case "source", "change":
            body = _source(args, cast(Source, records.record("source", args.name).body))
            return _shown(records.change(actor, "source", args.name, body, expected=expected))
        case ("server" | "project" | "source") as kind, "remove":
            made = records.remove(actor, kind, args.name, expected=expected)
            if kind == "server":
                print(
                    f"{NOT_REVOKED}; its policy entries are the operator's to remove",
                    file=sys.stderr,
                )
            return _shown(made)
        case "detach", _:
            return _shown(records.detach(actor, args.kind, args.name, expected=expected))
        case "undo", _:
            return _shown(records.undo(actor, args.event))
        case "connect" | "reconnect", _:
            return _connected(records, actor, args)
        case "disconnect", _:
            made = connections.disconnect(records, actor, args.server, expected=expected)
            print(_disconnected(made), file=sys.stderr)
            return _shown(made)
        case "connection", _:
            return _shown(connections.connection(records, args.server))
        case "fetch", _:
            if args.cancel:
                return _shown(fetches.cancel(records, actor, args.source))
            return _shown(fetches.ask(records, actor, args.source, args.ref))
        case "fetches", _:
            return _shown(fetches.fetches(records, args.source, limit=args.limit))
        case "pin", _:
            made = pins.pin(records, actor, args.project, args.source, args.revision)
            return asdict(made)
        case "unpin", _:
            return asdict(pins.unpin(records, actor, args.project, args.source))
        case "fetch-owner", _:
            hosts = frozenset(host.lower() for host in args.source_host)
            made = owner.own(records, hosts, owner.runner(args), budget=args.pass_budget)
            return _shown(asyncio.run(made))
        case _:
            found, digest = declared.load(args.file)
            adopt, rotate = frozenset(args.adopt), frozenset(args.rotate)
            sealer = _sealer(records)
            if args.dry_run:
                made = declared.plan(records, found, digest, adopt, rotate=rotate, sealer=sealer)
                return _shown(made)
            made = declared.apply(
                records, found, digest, by=actor.shown, expected=args.plan, adopt=adopt,
                rotate=rotate, sealer=sealer,
            )  # fmt: skip
            return _shown(made)


def _connected(records: ManagedRecords, actor: Actor, args: argparse.Namespace) -> object:
    """``connect``: an attempt, once the registrar's discovery and registration stand for
    the server's redirect URI on the workspace, which it waits for (MC-55). The
    authorization URL, which holds the attempt's state, is printed on standard error alone,
    for the operator to open: an admin's session takes the answer only once it confirms it
    completes the attempt (a claim), and with ``--wait`` the operator may instead paste here
    the address the browser was sent back to, which completes it from the CLI; ``--wait``
    waits until the connection is made or the attempt ends."""
    origin = connections.recorded_callback(credentials.state_dir(records))
    deadline = time.monotonic() + args.timeout
    expected = args.expected
    while True:
        made = connections.connect(
            records, actor, args.server, expected=expected, origin=origin,
            scopes=args.scope or (),
        )  # fmt: skip
        if made.url is not None:
            break
        # Its discovery is the registrar's: waited for, then the attempt is made.
        found = _until(records, args.server, deadline, lambda c: c.step != "discovering")
        if found.connection.step != "ready":
            return _shown(found)
        expected = found.revision
    print(
        "This URL holds the attempt's state, which completes it: open it yourself, by "
        f"{made.expires}, and share it with no one:\n    {made.url}",
        file=sys.stderr,
        flush=True,
    )
    if not args.wait:
        print(
            "Then confirm the connection on the page the browser is sent back to, signed in "
            "to the workspace as an admin.",
            file=sys.stderr,
            flush=True,
        )
        return {**_shown_dict(made.shown), "expires": made.expires}
    print(
        "Then confirm it on the page the browser is sent back to, signed in to the workspace "
        "as an admin; or paste here the address that page shows, and press Enter:",
        file=sys.stderr,
        flush=True,
    )
    attempt = made.shown.connection.attempt

    def pasted(line: str) -> None:
        state, values = _returned(line, args.server)
        connections.callback(
            records, actor, state, server=args.server, code=values.get("code"),
            iss=values.get("iss"), error=values.get("error"),
        )  # fmt: skip

    return _shown(
        _until(
            records, args.server, deadline + connections.EXCHANGE_SECONDS,
            lambda c: c.attempt != attempt, pasted=pasted,
        )
    )  # fmt: skip


def _returned(line: str, server: str) -> tuple[str, dict[str, str]]:
    """The state and the answer of the address the browser was sent back to, which must be
    ``server``'s redirect URI; never repeated in a refusal."""
    parts = urlsplit(line.strip())
    try:
        path_server = server_of(urlunsplit((parts.scheme, parts.netloc, parts.path, "", "")))
    except ValueError:
        path_server = None
    if path_server != server:
        raise ControlError(INVALID_REQUEST, f"that is not an address of server {server}'s callback")
    found = dict(parse_qsl(parts.query))
    state = found.get("state")
    if not state:
        raise ControlError(INVALID_REQUEST, "that address carries no state")
    return state, {name: found[name] for name in ("code", "iss", "error") if name in found}


def _until(
    records: ManagedRecords,
    server: str,
    deadline: float,
    done: Callable[[connections.ConnectionShown], bool],
    pasted: Callable[[str], None] | None = None,
) -> connections.Shown:
    """The server's connection once ``done`` holds of it, read every second until
    ``deadline``; refused past it. With ``pasted``, each line pasted on standard input
    meanwhile is given to it, a refusal of one said and waited past."""
    reading = pasted is not None
    while True:
        found = connections.connection(records, server)
        if done(found.connection):
            return found
        if time.monotonic() > deadline:
            raise ControlError(
                UNAVAILABLE, f"server {server}'s connection is still {found.connection.step}"
            )
        line = _line(1.0) if reading else None
        if line is None:
            if not reading:
                time.sleep(1.0)
            continue
        if not line:
            reading = False  # its end: the wait goes on in the browser alone
            continue
        if not line.strip():
            continue
        assert pasted is not None  # noqa: S101 - reading only with it
        try:
            pasted(line)
        except ControlError as error:
            print(f"error: {error.kind}: {error.message}", file=sys.stderr, flush=True)


def _line(timeout: float) -> str | None:
    """A line of standard input, once one comes within ``timeout``; ``""`` at its end;
    None meanwhile, or when it cannot be waited on."""
    try:
        ready, _, _ = select.select([sys.stdin], [], [], timeout)
    except (OSError, TypeError, ValueError):
        time.sleep(timeout)
        return None
    if not ready:
        return None
    return sys.stdin.readline(8192)


def _disconnected(found: connections.Shown) -> str:
    named = (
        f"; its metadata states a revocation endpoint for clients, {found.revocation_endpoint}, "
        "which nothing here calls"
        if found.revocation_endpoint
        else ""
    )
    return (
        "note: disconnecting is no revocation: the gateway held the refresh token and nothing "
        f"of ours does, so {connections.UPSTREAM}{named}"
    )


def _shown_dict(found: BaseModel) -> dict[str, Any]:
    return found.model_dump(mode="json", warnings=False)


def _sealer(records: ManagedRecords) -> declared.Sealer:
    """Reads a server's credential file, the operator's own and private, and seals it in
    this process (MC-9): no value leaves it."""

    def sealed(name: str, server: Server, path: Path) -> Envelope:
        key = credentials.sealing_key(credentials.state_dir(records))
        return credentials.seal_for(key, name, server, from_file(path, server.keys()))

    return sealed


def _shown(found: BaseModel | list[Any]) -> object:
    """``found`` as JSON; a record that no longer parses as it is stored, unchecked."""
    if isinstance(found, list):
        return [
            item.model_dump(mode="json", warnings=False) for item in cast(list[BaseModel], found)
        ]
    return found.model_dump(mode="json", warnings=False)


def _pass_budget(value: str) -> int:
    """A fetch's pass budget, bounded as the launcher's and control's settings bound it."""
    try:
        budget = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number of tokens: {value!r}") from None
    if not 1 <= budget <= 100_000_000:
        raise argparse.ArgumentTypeError("a pass budget is 1 to 100,000,000 tokens")
    return budget


def _login() -> str:
    """The operator's login name, which every change of theirs names."""
    try:
        return getpass.getuser()
    except (OSError, KeyError):
        return f"uid-{os.getuid()}"


def _pairs(items: list[str]) -> list[tuple[str, str]]:
    pairs = [item.partition("=") for item in items]
    if any(not equals or not key for key, equals, _ in pairs):
        raise ControlError(INVALID_REQUEST, "give each as NAME=VALUE")
    return [(key, value) for key, _, value in pairs]


def _server(args: argparse.Namespace, base: Server | None) -> Server:
    """A server from the options, each replacing ``base``'s field when given."""
    fields: dict[str, object] = base.model_dump() if base is not None else {}
    for field in ("url", "revision", "auth", "scheme", "provider", "about", "index"):
        if (value := getattr(args, field)) is not None:
            fields[field] = value
    if args.header is not None:
        fields["headers"] = dict(_pairs(args.header))
    if args.scope is not None:
        fields["scopes"] = args.scope
    if args.behind is not None:
        listed: set[str] = set(args.index_behind or ())
        fields["behind"] = {
            name: {"about": about, "index": name in listed} for name, about in _pairs(args.behind)
        }
    return Server.model_validate(fields)


def _source(args: argparse.Namespace, base: Source | None) -> Source:
    fields: dict[str, object] = base.model_dump() if base is not None else {}
    if args.git is not None or args.archive is not None:
        git = args.git is not None
        fields.update(kind="git" if git else "archive")
        fields.update(origin=args.git if git else str(args.archive.absolute()))
    for field in ("ref", "path", "model_pass"):
        if (value := getattr(args, field)) is not None:
            fields[field] = value
    return Source.model_validate(fields)


def add_parser(commands: Any) -> None:
    command = commands.add_parser(
        "managed", help="the managed connectors and skill sources, and apply of a file"
    )
    actions = command.add_subparsers(dest="action", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--state-dir", type=Path, required=True)
    changed = argparse.ArgumentParser(add_help=False, parents=[common])
    changed.add_argument(
        "--expected", type=int, default=0, help="the record's revision read (0: none yet)"
    )
    listed = actions.add_parser("list", parents=[common], help="the records")
    listed.add_argument("--kind", choices=KINDS)
    listed.add_argument("--removed", action="store_true", help="with the tombstones")
    shown = actions.add_parser("show", parents=[common], help="a record and its latest events")
    shown.add_argument("kind", choices=KINDS)
    shown.add_argument("name")
    events = actions.add_parser("events", parents=[common], help="the events, newest first")
    events.add_argument("--kind", choices=KINDS)
    events.add_argument("--name")
    events.add_argument("--limit", type=int, default=100)
    server = actions.add_parser("server", help="a deployment's MCP server")
    verbs = server.add_subparsers(dest="verb", required=True)
    for verb in ("add", "change"):
        options = verbs.add_parser(verb, parents=[changed])
        options.add_argument("name")
        options.add_argument("--url", help="https://…; by default the project policy's")
        options.add_argument("--revision", help="the MCP revision, such as 2025-11-25")
        options.add_argument("--auth", choices=("headers", "bearer", "oauth", "none"))
        options.add_argument("--header", action="append", metavar="HEADER=KEY")
        options.add_argument("--scheme", help="bearer: the scheme, such as Bearer")
        options.add_argument("--scope", action="append", help="oauth: a scope to ask")
        options.add_argument("--provider", help="an adopted provider (default ss-mcp-NAME)")
        options.add_argument("--about", help="what it is for, at most 200 characters")
        options.add_argument("--index", action=argparse.BooleanOptionalAction)
        options.add_argument("--behind", action="append", metavar="SERVER=ABOUT")
        options.add_argument("--index-behind", action="append", metavar="SERVER")
    for verb in ("disable", "restore", "remove"):
        verbs.add_parser(verb, parents=[changed]).add_argument("name")
    credential = actions.add_parser("credential", help="a server's credential, never echoed")
    verbs = credential.add_subparsers(dest="verb", required=True)
    setting = verbs.add_parser(
        "set", parents=[changed], help="sealed from a private file or variables; a rotation"
    )
    setting.add_argument("name", metavar="SERVER")
    given = setting.add_mutually_exclusive_group(required=True)
    given.add_argument("--from-file", type=Path, help="KEY=VALUE lines, yours and mode 600")
    given.add_argument("--from-env", action="append", metavar="KEY=VARIABLE")
    given.add_argument(
        "--envelope", type=Path, metavar="FILE", help="sealed elsewhere (managed seal); - for stdin"
    )
    verbs.add_parser("withdraw", parents=[changed]).add_argument("name", metavar="SERVER")
    sealing = actions.add_parser(
        "seal", help="seal a credential on this machine, for credential set --envelope"
    )
    sealing.add_argument("name", metavar="SERVER")
    sealing.add_argument("--key", type=Path, required=True, help="what managed key printed")
    sealing.add_argument(
        "--server", type=Path, required=True, help="what managed show server SERVER printed"
    )
    values = sealing.add_mutually_exclusive_group(required=True)
    values.add_argument("--from-file", type=Path, help="KEY=VALUE lines, yours and mode 600")
    values.add_argument("--from-env", action="append", metavar="KEY=VARIABLE")
    actions.add_parser(
        "key", parents=[common], help="the registrar's public key, which credentials are sealed to"
    )
    project = actions.add_parser("project", help="a project that gets a connector sandbox")
    verbs = project.add_subparsers(dest="verb", required=True)
    for verb in ("add", "remove"):
        verbs.add_parser(verb, parents=[changed]).add_argument("name", metavar="PROJECT")
    for verb in ("assign", "unassign"):
        pair = actions.add_parser(verb, parents=[changed], help=f"{verb} a server for a project")
        pair.add_argument("project")
        pair.add_argument("server")
    source = actions.add_parser("source", help="a skill-pack source")
    verbs = source.add_subparsers(dest="verb", required=True)
    for verb in ("add", "change"):
        options = verbs.add_parser(verb, parents=[changed])
        options.add_argument("name")
        origin = options.add_mutually_exclusive_group(required=verb == "add")
        origin.add_argument("--git", help="a git URL, or a repository's path")
        origin.add_argument("--archive", type=Path, help="a .tar or .zip file")
        options.add_argument("--ref", help="a branch, a tag or a full commit hash")
        options.add_argument("--path", help="the pack's directory")
        options.add_argument("--model-pass", action=argparse.BooleanOptionalAction)
    verbs.add_parser("remove", parents=[changed]).add_argument("name")
    detach = actions.add_parser(
        "detach", parents=[changed], help="make a file's record interactive"
    )
    detach.add_argument("kind", choices=KINDS)
    detach.add_argument("name")
    undo = actions.add_parser("undo", parents=[common], help="the inverse of a latest change")
    undo.add_argument("event", type=int)
    for verb in ("connect", "reconnect"):
        connecting = actions.add_parser(
            verb,
            parents=[changed],
            help="sign an oauth server in: prints the authorization URL on standard error"
            if verb == "connect"
            else "connect a connected server again, asking the scopes it lacks",
        )
        connecting.add_argument("server")
        connecting.add_argument("--scope", action="append", help="a scope to ask besides")
        connecting.add_argument(
            "--wait",
            action="store_true",
            help="wait until it is connected or the attempt ends, taking on standard input "
            "the address the callback page shows when the workspace takes no answer",
        )
        connecting.add_argument(
            "--timeout", type=float, default=600.0, help="seconds to wait, at most"
        )
    disconnecting = actions.add_parser(
        "disconnect", parents=[changed], help="disconnect an oauth server (no revocation)"
    )
    disconnecting.add_argument("server")
    connection = actions.add_parser(
        "connection", parents=[common], help="an oauth server's connection, never a token"
    )
    connection.add_argument("server")
    fetch = actions.add_parser("fetch", parents=[common], help="ask a fetch of a git source")
    fetch.add_argument("source")
    asked = fetch.add_mutually_exclusive_group()
    asked.add_argument("--ref", help="a branch, a tag or a full commit hash (default: its own)")
    asked.add_argument("--cancel", action="store_true", help="end its open fetch instead")
    listed = actions.add_parser("fetches", parents=[common], help="the fetches, newest first")
    listed.add_argument("--source")
    listed.add_argument("--limit", type=int, default=100)
    pinning = actions.add_parser("pin", parents=[common], help="pin a fetched revision")
    pinning.add_argument("project")
    pinning.add_argument("source")
    pinning.add_argument("revision", nargs="?", help="12+ hex digits (default: the latest)")
    unpinning = actions.add_parser("unpin", parents=[common], help="unpin a source")
    unpinning.add_argument("project")
    unpinning.add_argument("source")
    owning = actions.add_parser(
        "fetch-owner", parents=[common], help="on a host: make the open fetches (the launcher's)"
    )
    owning.add_argument("--source-host", action="append", default=[], metavar="HOST")
    owning.add_argument("--model-url")
    owning.add_argument("--api-key-file", type=Path)
    owning.add_argument("--metadata-model")
    owning.add_argument("--embedding-model")
    owning.add_argument(
        "--pass-budget",
        type=_pass_budget,
        default=fetches.PASS_TOKENS,
        help="tokens a fetch's pass may take by its estimate (MC-39)",
    )
    applying = actions.add_parser("apply", parents=[common], help="apply a declarative file")
    applying.add_argument("file", type=Path)
    applying.add_argument("--dry-run", action="store_true", help="print the plan only")
    applying.add_argument("--plan", help="the dry run's plan digest, which must still hold")
    applying.add_argument("--adopt", action="append", default=[], metavar="NAME")
    applying.add_argument(
        "--rotate",
        action="append",
        default=[],
        metavar="SERVER",
        help="seal the server's credential_file again, though it stands",
    )
