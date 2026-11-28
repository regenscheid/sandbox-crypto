# SPDX-License-Identifier: MIT
"""Command line: run the service, and manage the policy store until the orchestrator does.

```
sandbox-science-policy-middleware serve --settings middleware.toml
sandbox-science-policy-middleware store --state-dir DIR --policy policy.yaml
sandbox-science-policy-middleware bind --state-dir DIR --sandbox ID --policy policy.yaml \
    [--project ID]
sandbox-science-policy-middleware unbind --state-dir DIR --sandbox ID
sandbox-science-policy-middleware pending --settings middleware.toml [--request SEQ]
sandbox-science-policy-middleware approve --settings middleware.toml --request SEQ \
    [--scope host] [--for HOURS]
sandbox-science-policy-middleware deny --settings middleware.toml --request SEQ
sandbox-science-policy-middleware accept-tools --settings middleware.toml --server NAME
```

``accept-tools`` records that a server whose tool list drifted has had its classification
reviewed and accepted again: its non-read calls stop asking (D103). Holds of a session's
calls are permission requests too: ``approve`` clears one, ``deny`` leaves its session
stopped, as the workspace's card does.

The gateway asks the middleware to validate a compiled sandbox policy before it
creates the sandbox, so store the project policy first; bind the sandbox once
OpenShell has assigned its id. A sandbox compiled for MCP calls (``compile_agent_mcp``)
is bound with ``--project``, its compiled config's project, or its requests are refused.
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from types import FrameType

import grpc

from sandbox_science.contracts.logs import configure_logging
from sandbox_science.event_store import EventStore, EventStoreError, Record, StoreReader
from sandbox_science.policy import HardFloor, PolicyLoadError, load_ceiling
from sandbox_science.policy.approvals import ALL_SCOPES, KINDS
from sandbox_science.policy.approvals import commands as approval_commands
from sandbox_science.policy.approvals.commands import Check
from sandbox_science.policy.detection import ACCEPTED_RECORD, RECORD_KINDS
from sandbox_science.policy.loader import read_limited

from .archives import CacheArchiveLookup
from .auth import (
    Authenticator,
    TokenAuthenticator,
    UnverifiedCallers,
    default_audience,
    load_public_key,
)
from .errors import MiddlewareError, SettingsError, StoreError
from .evaluator import PolicyMiddleware
from .events import OPERATOR, STORE_TIMEOUT, StoreSink
from .inspection import INSPECTION_STATE, Bounds, Inspection
from .mcp import ToolListings, load_tool_pins
from .service import MiddlewareService, build_server
from .settings import Settings, load_settings
from .store import PolicyStore

_log = logging.getLogger("sandbox_science.policy_middleware")


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point of ``sandbox-science-policy-middleware``."""
    parser = argparse.ArgumentParser(prog="sandbox-science-policy-middleware")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="run the middleware service")
    serve.add_argument("--settings", type=Path, required=True)
    serve.add_argument("--log-level", default="INFO")
    store = commands.add_parser(
        "store", help="store a policy, before creating sandboxes compiled from it"
    )
    store.add_argument("--state-dir", type=Path, required=True)
    store.add_argument("--policy", type=Path, required=True)
    bind = commands.add_parser("bind", help="store a policy and bind a sandbox to it")
    bind.add_argument("--state-dir", type=Path, required=True)
    bind.add_argument("--sandbox", required=True)
    bind.add_argument("--policy", type=Path, required=True)
    bind.add_argument(
        "--project", help="the project of a sandbox that calls MCP servers, as its config names"
    )
    unbind = commands.add_parser("unbind", help="remove a sandbox's binding")
    unbind.add_argument("--state-dir", type=Path, required=True)
    unbind.add_argument("--sandbox", required=True)
    pending = commands.add_parser("pending", help="list permission requests nobody answered")
    pending.add_argument("--settings", type=Path, required=True)
    pending.add_argument(
        "--request",
        type=int,
        help="show this request in full, answered or not, with every package file it lists",
    )
    accept = commands.add_parser(
        "accept-tools",
        help="accept a drifted MCP server's classification again, so its calls stop asking",
    )
    accept.add_argument("--settings", type=Path, required=True)
    accept.add_argument("--server", required=True)
    for name, text in (("approve", "approve a permission request"), ("deny", "deny one")):
        answer = commands.add_parser(name, help=text)
        answer.add_argument("--settings", type=Path, required=True)
        answer.add_argument("--request", type=int, required=True, help="its sequence number")
        if name == "approve":
            answer.add_argument(
                "--scope",
                choices=ALL_SCOPES,
                help="request (the default), or host: any path on its host with its method; "
                "a provisioning operation's request takes files, its exact file set",
            )
            answer.add_argument("--for", dest="hours", type=float, default=8.0, help="hours")
    args = parser.parse_args(argv)
    try:
        match args.command:
            case "serve":
                configure_logging("middleware", level=args.log_level)
                return _serve(load_settings(args.settings))
            case "store":
                loaded = PolicyStore(args.state_dir).add_policy(read_limited(args.policy))
                print(f"stored {loaded.policy.metadata.name} {loaded.digest}")
                return 0
            case "bind":
                store = PolicyStore(args.state_dir)
                loaded = store.add_policy(read_limited(args.policy))
                store.bind(args.sandbox, loaded.digest, project=args.project)
                print(f"bound {args.sandbox} to {loaded.policy.metadata.name} {loaded.digest}")
                return 0
            case "unbind":
                removed = PolicyStore(args.state_dir).unbind(args.sandbox)
                print(f"unbound {args.sandbox}" if removed else f"{args.sandbox} was not bound")
                return 0
            case "accept-tools":
                path = load_settings(args.settings).event_store_path
                with EventStore(path) as events:
                    seq = events.append(ACCEPTED_RECORD, OPERATOR, {"server": args.server}).seq
                print(f"accepted the tool list of {args.server} as record {seq}")
                return 0
            case "pending":
                path = load_settings(args.settings).event_store_path
                return approval_commands.pending(_read_records(path, 0), args.request)
            case _:
                path = load_settings(args.settings).event_store_path
                hours = getattr(args, "hours", None)
                return _answer(
                    path, args.command, args.request, getattr(args, "scope", None), hours
                )
    except (MiddlewareError, StoreError, PolicyLoadError, EventStoreError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _read_records(path: Path, after: int) -> list[Record]:
    """Permission requests and answers (holds among them) and tool-list drifts and their
    acceptances after ``after``, read with a connection of this thread's own; the store's
    other records are left in it."""
    with StoreReader(path) as reader:
        return list(reader.records(after=after, kinds=RECORD_KINDS))


def _answer(path: Path, command: str, seq: int, scope: str | None, hours: float | None) -> int:
    """Append an approval or a denial of permission request ``seq``, only while it has not
    ended: the check and the record are one store transaction, since the worker's answers,
    refusals and supersessions take a lock of its own that this process does not."""

    def append(kind: str, payload: dict[str, object], after: int, check: Check) -> int:
        with EventStore(path) as events:
            return events.append_checked(
                kind, OPERATOR, payload, after=after, kinds=KINDS, check=check
            ).seq

    return approval_commands.answer(
        _read_records(path, 0),
        append,
        seq,
        approve=command == "approve",
        scope=scope,
        hours=hours,
        now=datetime.now(UTC),
    )


def _serve(settings: Settings) -> int:
    ceiling = load_ceiling(settings.ceiling)
    with EventStore(settings.event_store_path, timeout=STORE_TIMEOUT) as events:
        _log.info("recording escalations, alerts and monitor findings in %s", events.path)
        sink = StoreSink(events)
        middleware = PolicyMiddleware(
            PolicyStore(settings.state_dir),
            ceiling=ceiling,
            floor=HardFloor(frozenset(settings.admin_hosts), frozenset(settings.owner_addresses)),
            events=sink,
            requests=partial(_read_records, settings.event_store_path),
            archives=(
                CacheArchiveLookup(settings.package_cache_url)
                if settings.package_cache_url is not None
                else None
            ),
            listings=(
                load_tool_pins(settings.mcp_tool_pins)
                if settings.mcp_tool_pins is not None
                else ToolListings()
                if settings.mcp_listings
                else None
            ),
            response_statuses=settings.response_statuses,
            cache_attribution_key=settings.cache_attribution_key(),
            listing_report_grace=timedelta(seconds=settings.listing_report_grace),
            inspection=(
                Inspection(
                    sink,
                    bounds=Bounds(
                        argument_bytes=settings.inspect.argument_bytes,
                        answer_bytes=settings.inspect.answer_bytes,
                        run_bytes=settings.inspect.run_bytes,
                    ),
                    patterns=settings.inspect.patterns,
                    defaults=settings.inspect.defaults,
                )
                if settings.inspect.enabled
                else None
            ),
        )
        record_inspection_state(sink, settings)
        middleware.prime_approvals()
        try:
            return _run(settings, middleware)
        finally:
            if middleware.inspection is not None:
                middleware.inspection.flush()  # the answers queued before the stop


def record_inspection_state(sink: StoreSink, settings: Settings) -> None:
    """Record, as the middleware starts, whether MCP traffic inspection is on and with
    which bounds (``mcp-inspection-state``): the deployment's status, which the worker's
    monitor figures show. A store that cannot take it is logged."""
    inspect = settings.inspect
    enabled = inspect.enabled and settings.mcp_listings_on
    _log.info("MCP traffic inspection is %s", "on" if enabled else "off")
    try:
        sink.record(
            INSPECTION_STATE,
            {
                "enabled": enabled,
                "configured": inspect.enabled,
                "argument_bytes": inspect.argument_bytes,
                "answer_bytes": inspect.answer_bytes,
                "run_bytes": inspect.run_bytes,
                "response_streams": settings.response_streams,
                "sandbox_streams": settings.sandbox_streams,
                "patterns": len(inspect.patterns),
                "defaults": inspect.defaults,
            },
        )
    except Exception:
        _log.exception("could not record the MCP traffic inspection state")


def _run(settings: Settings, middleware: PolicyMiddleware) -> int:
    authenticator: Authenticator
    audience = ""
    if settings.tokens is not None:
        audience = settings.tokens.audience or default_audience(settings.registration)
        authenticator = TokenAuthenticator(
            public_key=load_public_key(settings.tokens.public_key),
            gateway_id=settings.tokens.gateway_id,
            audience=audience,
            leeway=timedelta(seconds=settings.tokens.leeway_seconds),
        )
    else:
        _log.warning("accepting unauthenticated calls (allow_unauthenticated = true)")
        authenticator = UnverifiedCallers()
    credentials = None
    if settings.tls is not None:
        try:
            credentials = grpc.ssl_server_credentials(
                [(settings.tls.private_key.read_bytes(), settings.tls.certificate.read_bytes())]
            )
        except OSError as exc:
            raise SettingsError(f"cannot read the TLS certificate or key: {exc}") from exc
    service = MiddlewareService(
        middleware,
        authenticator,
        max_payload_bytes=settings.max_payload_bytes,
        expected_audience=audience,
        response_streams=settings.response_streams,
        sandbox_streams=settings.sandbox_streams,
    )
    server, port = build_server(
        service, listen=settings.listen, workers=settings.workers, credentials=credentials
    )
    stopped = threading.Event()

    def stop(signum: int, frame: FrameType | None) -> None:
        del frame
        _log.info("received signal %d, stopping", signum)
        stopped.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    server.start()
    _log.info(
        "serving %s on %s (port %d, %s)",
        settings.registration,
        settings.listen,
        port,
        "TLS" if credentials is not None else "plaintext",
    )
    stopped.wait()
    server.stop(grace=5).wait()
    return 0


if __name__ == "__main__":
    sys.exit(main())
