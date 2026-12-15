# SPDX-License-Identifier: MIT
"""The operator's ``managed`` commands of ``sandbox-science-harness``
(docs/specs/managed-connectors-and-skills.md, MC-7 to MC-9): the managed servers,
credentials, connector projects, assignments and skill sources in the control store of
``--state-dir``, changed through the same operations as the web app's, and ``apply`` of a
declarative file, with its dry run. Each prints JSON, and each change is attributed to
the login name the command runs under, as ``cli:<name>``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any, cast

from pydantic import BaseModel, ValidationError

from .control import ControlError, ControlStore
from .control.errors import INVALID_REQUEST
from .control.store import store_path
from .managed import (
    INTERACTIVE,
    Actor,
    Assignment,
    ManagedRecords,
    Project,
    Server,
    Source,
    declared,
    fetches,
    owner,
    pins,
)
from .managed.credentials import from_environment, from_file, seal
from .managed.records import KINDS


def managed(args: argparse.Namespace) -> int:
    with contextlib.closing(ControlStore(store_path(args.state_dir))) as control:
        records = ManagedRecords(control)
        try:
            shown = _action(records, args, Actor(way="cli", name=_login()))
        except ControlError as error:
            print(f"error: {error.kind}: {error.message}", file=sys.stderr)
            return 1
        except ValidationError as error:
            problems = "; ".join(
                f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in error.errors()
            )
            print(f"error: {INVALID_REQUEST}: {problems}", file=sys.stderr)
            return 1
    print(json.dumps(shown, indent=2))
    return 0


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
            server = cast(Server, records.record("server", args.name).body)
            names = dict(_pairs(args.from_env or []))
            values = from_file(args.from_file, server.keys()) if args.from_file else None
            return seal(args.name, values or from_environment(names, server.keys()))
        case "credential", "withdraw":
            return _shown(records.remove(actor, "credential", args.name, expected=expected))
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
            return _shown(records.remove(actor, kind, args.name, expected=expected))
        case "detach", _:
            return _shown(records.detach(actor, args.kind, args.name, expected=expected))
        case "undo", _:
            return _shown(records.undo(actor, args.event))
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
            adopt = frozenset(args.adopt)
            if args.dry_run:
                return _shown(declared.plan(records, found, digest, adopt))
            made = declared.apply(
                records, found, digest, by=actor.shown, expected=args.plan, adopt=adopt
            )
            return _shown(made)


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
    setting = verbs.add_parser("set", parents=[common], help="from a private file or variables")
    setting.add_argument("name", metavar="SERVER")
    given = setting.add_mutually_exclusive_group(required=True)
    given.add_argument("--from-file", type=Path, help="KEY=VALUE lines, yours and mode 600")
    given.add_argument("--from-env", action="append", metavar="KEY=VARIABLE")
    verbs.add_parser("withdraw", parents=[changed]).add_argument("name", metavar="SERVER")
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
