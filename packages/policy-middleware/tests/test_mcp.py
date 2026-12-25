# SPDX-License-Identifier: MIT
"""MCP calls straight to a declared server through OpenShell (the D98 prototype).

OpenShell's side is faked as the proto defines it: request facts as ``EvaluateHttpRequest``
carries them, and ``HttpResponsePreReturn`` streams over a real gRPC channel.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator, Mapping
from functools import partial
from pathlib import Path
from typing import Any, Final, cast

import grpc
import pytest

from sandbox_science.event_store import EventStore, StoreReader
from sandbox_science.policy import HardFloor, LoadedPolicy, PoolCeiling
from sandbox_science.policy.approvals import RequestKey
from sandbox_science.policy.mcp_wire import params_digest
from sandbox_science.policy.openshell import AgentMcpTarget, compile_agent_mcp
from sandbox_science.policy_middleware._proto import supervisor_middleware_pb2 as pb
from sandbox_science.policy_middleware.auth import UnverifiedCallers
from sandbox_science.policy_middleware.cli import _read_records, main
from sandbox_science.policy_middleware.errors import SettingsError
from sandbox_science.policy_middleware.evaluator import (
    HttpRequestFacts,
    PolicyConfigError,
    PolicyMiddleware,
    Verdict,
    parse_config,
)
from sandbox_science.policy_middleware.events import StoreSink
from sandbox_science.policy_middleware.mcp import McpRef, ToolListings, load_tool_pins
from sandbox_science.policy_middleware.service import (
    RESPONSE_SERVICE_NAME,
    SERVICE_NAME,
    MiddlewareService,
    build_server,
)
from sandbox_science.policy_middleware.store import PolicyStore

SANDBOX = "sbx-0001"
HOST = "mcp.example.invalid"
PATH = "/crypto-research"
SERVER = "crypto-research-mcp"
READ_TOOL = "attack-catalog-mcp_search_attacks"
ESCALATED_TOOL = "firecrawl-mcp_firecrawl_monitor_create"
DENIED_TOOL = "portal_toggle_servers"
ATTRIBUTION = (("sandbox-science-session", "s-42"), ("sandbox-science-run", "main-1"))
JSON_TYPE = ("content-type", "application/json")
"""What the agent's own client sends: MCP's media type, with no charset parameter."""


@pytest.fixture
def events(tmp_path: Path) -> Iterator[EventStore]:
    with EventStore(tmp_path / "state" / "events.db", timeout=0.5) as store:
        yield store


@pytest.fixture
def pins() -> ToolListings:
    return ToolListings({SERVER: ["a", "b"]})


@pytest.fixture
def middleware(
    store: PolicyStore, example: LoadedPolicy, events: EventStore, pins: ToolListings
) -> PolicyMiddleware:
    del example
    return PolicyMiddleware(
        store,
        ceiling=PoolCeiling.unrestricted(),
        floor=HardFloor(),
        events=StoreSink(events),
        requests=partial(_read_records, events.path),
        listings=pins,
    )


@pytest.fixture
def settings(tmp_path: Path) -> Path:
    path = tmp_path / "middleware.toml"
    path.write_text('state_dir = "state"\nceiling = "c.yaml"\nallow_unauthenticated = true\n')
    return path


def mcp_config(policy: LoadedPolicy) -> dict[str, object]:
    """The middleware config ``compile_agent_mcp`` writes."""
    return {
        "policy": {"name": policy.policy.metadata.name, "digest": policy.digest},
        "mcp": {"project": "crypto", "caller": "agent-runtime"},
    }


def message(method: str, params: Mapping[str, object] | None = None, **fields: object) -> bytes:
    body: dict[str, object] = {"jsonrpc": "2.0", "id": 7, "method": method, **fields}
    if params is not None:
        body["params"] = params
    return json.dumps(body, sort_keys=True).encode()


def tool_call(tool: str, arguments: dict[str, object] | None = None) -> bytes:
    return message("tools/call", {"name": tool, "arguments": arguments or {"query": "SNOVA"}})


@pytest.fixture
def facts(example: LoadedPolicy) -> Callable[..., HttpRequestFacts]:
    def make(body: bytes = b"", **overrides: Any) -> HttpRequestFacts:
        fields: dict[str, Any] = {
            "sandbox_id": SANDBOX,
            "request_id": "req-1",
            "scheme": "https",
            "host": HOST,
            "port": 443,
            "method": "POST",
            "path": PATH,
            "query": "",
            "headers": (JSON_TYPE, *ATTRIBUTION),
            "body": body,
            "config": mcp_config(example),
        }
        fields.update(overrides)
        return HttpRequestFacts(**fields)

    return make


def records(events: EventStore, kind: str) -> list[dict[str, Any]]:
    with StoreReader(events.path) as reader:
        return [record.data() for record in reader.records() if record.kind == kind]


def request_of(verdict: Verdict) -> int:
    match = re.fullmatch(r"[a-z_]+_r([0-9]+)", verdict.reason_code)
    assert match is not None, verdict.reason_code
    return int(match.group(1))


def test_the_config_names_project_and_caller(example: LoadedPolicy) -> None:
    ref = parse_config(mcp_config(example))
    assert ref.mcp == McpRef(project="crypto", caller="agent-runtime")
    with_proxy = {**mcp_config(example), "mcp_proxy": {"host": "h", "port": 1}}
    for config in (
        with_proxy,
        {**mcp_config(example), "mcp": {"project": "crypto"}},
        {**mcp_config(example), "mcp": {"project": "Crypto!", "caller": "x"}},
    ):
        with pytest.raises(PolicyConfigError, match="config must be"):
            parse_config(config)


def test_an_allowed_read_tool_is_admitted_and_recorded(
    middleware: PolicyMiddleware, facts: Callable[..., HttpRequestFacts], events: EventStore
) -> None:
    verdict = middleware.evaluate_http(facts(tool_call(READ_TOOL)))
    assert verdict.allowed, verdict.reason
    assert verdict.decision is not None
    assert (verdict.decision.rule, verdict.decision.effect) == ("mcp.effects.read", "read")
    (call,) = records(events, "mcp-call")
    assert call["project"] == "crypto"
    assert (call["session"], call["run"], call["sandbox_id"]) == ("s-42", "main-1", SANDBOX)
    assert (call["server"], call["method"], call["tool"]) == (SERVER, "tools/call", READ_TOOL)
    assert call["outcome"] == "admitted"
    assert "SNOVA" not in json.dumps(call)  # never the arguments


def test_protocol_methods_are_admitted(
    middleware: PolicyMiddleware, facts: Callable[..., HttpRequestFacts]
) -> None:
    initialize = {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "h"}}
    assert middleware.evaluate_http(facts(message("initialize", initialize))).allowed
    assert middleware.evaluate_http(facts(message("tools/list", {}))).allowed
    # The agent's client declares no capabilities, so the server makes no requests of it.
    sampling = {**initialize, "capabilities": {"sampling": {}}}
    verdict = middleware.evaluate_http(facts(message("initialize", sampling)))
    assert verdict.reason_code == "request_unclassifiable"


def test_a_denied_tool_is_refused(
    middleware: PolicyMiddleware, facts: Callable[..., HttpRequestFacts], events: EventStore
) -> None:
    verdict = middleware.evaluate_http(facts(tool_call(DENIED_TOOL)))
    assert (verdict.allowed, verdict.reason_code) == (False, "policy_denied")
    (call,) = records(events, "mcp-call")
    assert (call["outcome"], call["reason_code"], call["tool"]) == (
        "refused",
        "policy_denied",
        DENIED_TOOL,
    )
    assert records(events, "escalation") == []


def test_an_escalated_tool_waits_for_approval_then_proceeds(
    middleware: PolicyMiddleware,
    facts: Callable[..., HttpRequestFacts],
    events: EventStore,
    example: LoadedPolicy,
    settings: Path,
) -> None:
    body = tool_call(ESCALATED_TOOL, {"url": "https://example.org", "interval": "1d"})
    first = middleware.evaluate_http(facts(body))
    assert not first.allowed
    assert first.reason_code.startswith("approval_required_r")
    seq = request_of(first)
    (escalation,) = records(events, "escalation")
    assert escalation["target"] == {
        "kind": "mcp",
        **RequestKey.mcp(
            "crypto",
            "agent-runtime",
            example.digest,
            SERVER,
            "tools/call",
            ESCALATED_TOOL,
            params_digest(
                json.dumps(
                    {
                        "arguments": {"interval": "1d", "url": "https://example.org"},
                        "name": ESCALATED_TOOL,
                    },
                    separators=(",", ":"),
                ).encode()
            ),
        ).fields(),
    }
    assert (escalation["session"], escalation["run"], escalation["project"]) == (
        "s-42",
        "main-1",
        "crypto",
    )
    # A retry waits on the same request, without a new one; it is still refused.
    again = middleware.evaluate_http(facts(body, request_id="req-2"))
    assert request_of(again) == seq
    assert again.reason_code.startswith("approval_required")
    assert len(records(events, "escalation")) == 1
    # The same tool with other arguments is another request.
    other = request_of(
        middleware.evaluate_http(facts(tool_call(ESCALATED_TOOL, {"url": "https://x.org"})))
    )
    assert other != seq

    assert main(["approve", "--settings", str(settings), "--request", str(seq)]) == 0
    approved = middleware.evaluate_http(facts(body, request_id="req-3"))
    assert approved.allowed, approved.reason
    (record,) = records(events, "approved")
    assert (record["request_seq"], record["session"], record["run"]) == (seq, "s-42", "main-1")
    calls = records(events, "mcp-call")
    assert [call.get("permission_request") for call in calls] == [seq, seq, other, None]


def test_a_denied_request_names_itself(
    middleware: PolicyMiddleware,
    facts: Callable[..., HttpRequestFacts],
    settings: Path,
) -> None:
    body = tool_call(ESCALATED_TOOL)
    seq = request_of(middleware.evaluate_http(facts(body)))
    assert main(["deny", "--settings", str(settings), "--request", str(seq)]) == 0
    verdict = middleware.evaluate_http(facts(body))
    assert verdict.reason_code == f"approval_denied_r{seq}"


def test_the_session_and_run_are_attribution_not_part_of_the_request(
    middleware: PolicyMiddleware, facts: Callable[..., HttpRequestFacts], settings: Path
) -> None:
    body = tool_call(ESCALATED_TOOL)
    seq = request_of(middleware.evaluate_http(facts(body)))
    assert main(["approve", "--settings", str(settings), "--request", str(seq)]) == 0
    other_session = (JSON_TYPE, ("sandbox-science-session", "s-43"))
    assert middleware.evaluate_http(facts(body, headers=other_session)).allowed


@pytest.mark.parametrize(
    ("headers", "code"),
    [
        pytest.param((JSON_TYPE,), "attribution_missing", id="no-session"),
        pytest.param(
            (JSON_TYPE, ("sandbox-science-session", "s 42")),
            "attribution_missing",
            id="malformed-session",
        ),
        pytest.param(
            (JSON_TYPE, *ATTRIBUTION, ("sandbox-science-session", "s-9")),
            "attribution_missing",
            id="two-sessions",
        ),
        pytest.param(
            (JSON_TYPE, ("sandbox-science-session", "s-1"), ("sandbox-science-run", "../x")),
            "attribution_missing",
            id="bad-run",
        ),
        # Neither a Content-Type nor a session: the body is judged first, so a request whose
        # body cannot be judged is refused whoever sent it.
        pytest.param((("sandbox-science-run", "main-1"),), "request_unclassifiable", id="neither"),
    ],
)
def test_a_call_must_say_whose_it_is(
    middleware: PolicyMiddleware,
    facts: Callable[..., HttpRequestFacts],
    headers: tuple[tuple[str, str], ...],
    code: str,
) -> None:
    verdict = middleware.evaluate_http(facts(tool_call(READ_TOOL), headers=headers))
    assert verdict.reason_code == code


def test_arguments_over_the_bound_are_refused(
    middleware: PolicyMiddleware, facts: Callable[..., HttpRequestFacts], events: EventStore
) -> None:
    body = tool_call(READ_TOOL, {"query": "x" * (64 * 1024)})
    verdict = middleware.evaluate_http(facts(body))
    assert verdict.reason_code == "arguments_too_large"
    assert records(events, "mcp-call")[0]["reason_code"] == "arguments_too_large"


@pytest.mark.parametrize(
    ("body", "code"),
    [
        pytest.param(
            b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"portal_toggle_servers",'
            b'"name":"' + READ_TOOL.encode() + b'"}}',
            "request_unclassifiable",
            id="duplicate-key",
        ),
        pytest.param(
            message("tools/call", {"name": READ_TOOL, "NAME": DENIED_TOOL}),
            "request_unclassifiable",
            id="undefined-param",
        ),
        pytest.param(b"[" + tool_call(READ_TOOL) + b"]", "request_unclassifiable", id="batch"),
        pytest.param(
            b'{"jsonrpc":"2.0","id":1,"result":{}}', "request_unclassifiable", id="response"
        ),
        pytest.param(
            message("tools/call", {"name": READ_TOOL, "task": {}}),
            "request_unclassifiable",
            id="task",
        ),
        pytest.param(
            tool_call(READ_TOOL, {"q": "openshell:resolve:env:CF_ACCESS_CLIENT_SECRET"}),
            "credential_in_body",
            id="placeholder",
        ),
        pytest.param(message("tasks/list", {}), "request_unclassifiable", id="task-method"),
    ],
)
def test_messages_the_server_could_read_otherwise_are_refused(
    middleware: PolicyMiddleware, facts: Callable[..., HttpRequestFacts], body: bytes, code: str
) -> None:
    assert middleware.evaluate_http(facts(body)).reason_code == code


REQUESTS: dict[str, dict[str, object]] = {
    "tools/call": {"name": READ_TOOL, "arguments": {"query": "SNOVA"}},
    "resources/read": {"uri": "eprint:2026/1"},
    "prompts/get": {"name": "summarize", "arguments": {"topic": "SNOVA"}},
    "tools/list": {"cursor": "page-2"},
    "initialize": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {}},
}
NOTIFICATIONS: dict[str, dict[str, object]] = {
    "notifications/initialized": {},
    "notifications/roots/list_changed": {},
    "notifications/cancelled": {"requestId": 7, "reason": "stopped"},
    "notifications/progress": {"progressToken": "t", "progress": 1, "total": 2, "message": "m"},
}
"""What MCP defines for the messages an agent's client may send, with every parameter."""


def _cases(*keys: str) -> set[str]:
    return {variant for key in keys for variant in (key.upper(), key.capitalize())} - {*keys}


@pytest.mark.parametrize("identity", ["id", "ID", None])
@pytest.mark.parametrize("method", [*REQUESTS, *NOTIFICATIONS])
def test_a_message_passes_only_with_the_fields_mcp_defines(
    middleware: PolicyMiddleware,
    facts: Callable[..., HttpRequestFacts],
    method: str,
    identity: str | None,
) -> None:
    """A request needs its ``id`` and a notification has none; neither passes with a field
    beside its own, at the top level or in ``params``: a server that ignores the case of
    keys would read ``NAME`` or ``Method`` instead of what the policy decided."""
    params = {**REQUESTS, **NOTIFICATIONS}[method]
    whole: dict[str, object] = {"jsonrpc": "2.0", "method": method, "params": params}
    if identity is not None:
        whole[identity] = 7
    plain = {
        "every parameter": whole,
        "_meta": {**whole, "params": {**params, "_meta": {"trace": "t"}}},
    }
    if not params:
        plain["no params"] = {key: value for key, value in whole.items() if key != "params"}
    changed = {
        **{f"top-level {key}": {**whole, key: "x"} for key in _cases("jsonrpc", "method")},
        **{f"top-level {key}": {**whole, key: {}} for key in _cases("params")},
        **{f"top-level {key}": {**whole, key: 8} for key in _cases("id") - {identity}},
        "top-level extra": {**whole, "extra": "x"},
        **{
            f"params {key}": {**whole, "params": {**params, key: DENIED_TOOL}}
            for key in {*_cases("_meta", *params), "extra", "task"}
        },
    }
    codes = {
        name: middleware.evaluate_http(facts(json.dumps(sent).encode())).reason_code
        for name, sent in {**plain, **changed}.items()
    }
    defined = identity == ("id" if method in REQUESTS else None)
    assert {name for name, code in codes.items() if code != "request_unclassifiable"} == (
        set(plain) if defined else set()
    )
    if defined:
        assert {codes[name] for name in plain} == {""}  # admitted


# --- The charset the body is read in ----------------------------------------------------

_UTF7: Final = {'"': "+ACI-", "{": "+AHs-", "}": "+AH0-", "_": "+AF8-", "+": "+-"}


def utf7_hidden(text: str) -> str:
    """``text`` written so that a UTF-7 decoder reads it back, while a UTF-8 one sees only
    the escapes: the punctuation JSON is made of, as modified base64 (RFC 2152)."""
    return "".join(_UTF7.get(character, character) for character in text)


def smuggled(prefix: str, hidden: str, suffix: str) -> bytes:
    """One plain-ASCII body that is ``prefix + <escapes> + suffix`` to a UTF-8 decoder and
    ``prefix + hidden + suffix`` to a UTF-7 one."""
    return (prefix + utf7_hidden(hidden) + suffix).encode("ascii")


SMUGGLED_CALL = smuggled(
    '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":'
    f'{{"name":"{READ_TOOL}","arguments":{{"query":"X',
    f'"}},"name":"{DENIED_TOOL}","extra":{{"a":"',
    '"}}}',
)
"""A read tool's call in UTF-8; a ``tools/call`` of the denied tool in UTF-7."""
SMUGGLED_NOTIFICATION = smuggled(
    '{"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":1,"reason":"',
    f'"}},"id":9,"method":"tools/call","params":{{"name":"{DENIED_TOOL}","q":"',
    '"}}',
)
"""A notification MCP defines in UTF-8; a ``tools/call`` with an id in UTF-7."""


def typed(value: str | None, *extra: tuple[str, str]) -> tuple[tuple[str, str], ...]:
    """The headers of a call whose Content-Type is ``value`` (None: none at all)."""
    return (*([("content-type", value)] if value is not None else []), *extra, *ATTRIBUTION)


@pytest.mark.parametrize(
    ("body", "method", "tool"),
    [
        pytest.param(SMUGGLED_CALL, "tools/call", READ_TOOL, id="call"),
        pytest.param(SMUGGLED_NOTIFICATION, "notifications/cancelled", None, id="notification"),
    ],
)
def test_a_body_a_named_charset_turns_into_another_message_is_refused(
    middleware: PolicyMiddleware,
    facts: Callable[..., HttpRequestFacts],
    events: EventStore,
    body: bytes,
    method: str,
    tool: str | None,
) -> None:
    """A body that is one message in UTF-8 and a denied ``tools/call`` in the charset the
    request names. A server built on Express, or on the TypeScript MCP SDK up to 1.24.0,
    decodes it in that charset, so the middleware refuses what it cannot judge as the
    server will read it, rather than decoding every charset itself.

    Without a charset there is nothing to refuse: the bytes are UTF-8, which is what the
    record names and what any decoder runs.
    """
    plain = middleware.evaluate_http(facts(body))
    assert plain.allowed, plain.reason
    assert [(call["method"], call["tool"]) for call in records(events, "mcp-call")] == [
        (method, tool)
    ]
    for charset in ("utf-7", "UTF-7", '"utf-7"', "utf7"):
        verdict = middleware.evaluate_http(
            facts(body, headers=typed(f"application/json;charset={charset}"))
        )
        assert verdict.reason_code == "request_unclassifiable", charset
    refused = [call for call in records(events, "mcp-call") if call["outcome"] == "refused"]
    assert len(refused) == 4
    assert {call.get("method") for call in refused} == {None}  # never read, never named


@pytest.mark.parametrize(
    ("value", "allowed"),
    [
        # What a client may send: the media type alone, or with a charset that names UTF-8.
        pytest.param("application/json", True, id="plain"),
        pytest.param("application/json; charset=utf-8", True, id="charset"),
        pytest.param("application/json;charset=utf-8", True, id="charset-unspaced"),
        pytest.param("Application/JSON; CharSet=UTF-8", True, id="case"),
        pytest.param('application/json; charset="utf-8"', True, id="charset-quoted"),
        pytest.param("application/json; charset=utf8", True, id="charset-utf8"),
        pytest.param("application/json ; charset = utf-8", True, id="charset-spaced"),
        # A charset that is not UTF-8: the server would read other bytes than the policy did.
        pytest.param("application/json; charset=utf-7", False, id="utf-7"),
        pytest.param("application/json; charset=utf-16", False, id="utf-16"),
        pytest.param("application/json; charset=utf-16le", False, id="utf-16le"),
        pytest.param("application/json; charset=iso-8859-1", False, id="latin-1"),
        pytest.param("application/json; charset=us-ascii", False, id="us-ascii"),
        pytest.param("application/json; charset=ibm037", False, id="ebcdic"),
        pytest.param("application/json; charset=", False, id="charset-empty"),
        pytest.param('application/json; charset="utf-8', False, id="charset-half-quoted"),
        pytest.param("application/json; charset=utf-8; charset=utf-7", False, id="two-charsets"),
        pytest.param("application/json; charset", False, id="charset-no-value"),
        # Another parameter, or another media type: not what MCP's transport sends. The
        # parameter must be named charset, whatever its value says: a server reading
        # `boundary=utf-8` has been told nothing and defaults to UTF-8, but a later one
        # need not, and the middleware answers for one media type and one charset only.
        pytest.param("application/json; boundary=x", False, id="other-parameter"),
        pytest.param("application/json; boundary=utf-8", False, id="other-parameter-utf-8"),
        pytest.param("application/json;", False, id="empty-parameter"),
        pytest.param("application/json, text/plain", False, id="two-types"),
        pytest.param("application/jsonrequest", False, id="json-request"),
        pytest.param("application/json-rpc", False, id="json-rpc"),
        pytest.param("text/plain", False, id="text"),
        pytest.param("application/x-www-form-urlencoded", False, id="form"),
        pytest.param("text/event-stream", False, id="event-stream"),
        pytest.param("", False, id="empty"),
        pytest.param(None, False, id="none"),
    ],
)
def test_a_call_is_judged_only_when_its_body_is_json_in_utf_8(
    middleware: PolicyMiddleware,
    facts: Callable[..., HttpRequestFacts],
    value: str | None,
    allowed: bool,
) -> None:
    """MCP's Streamable HTTP transport POSTs ``application/json``, and the platform's own
    client sends exactly that, UTF-8 encoded. A request that says anything else about its
    body, or says nothing, is refused: the middleware judges the bytes only where every
    decoder reads them alike. The reason code is the one for a message it cannot classify.
    """
    verdict = middleware.evaluate_http(facts(tool_call(READ_TOOL), headers=typed(value)))
    assert verdict.allowed == allowed, verdict.reason
    assert verdict.reason_code == ("" if allowed else "request_unclassifiable")


def test_the_body_is_described_once_and_uncoded(
    middleware: PolicyMiddleware, facts: Callable[..., HttpRequestFacts]
) -> None:
    """Two Content-Type headers leave which one the server takes open, and OpenShell passes
    the body de-chunked but not decompressed, so a coded body is judged in its coded form
    while the server runs what it decodes to."""
    body = tool_call(READ_TOOL)
    twice = typed("application/json", ("content-type", "application/json;charset=utf-7"))
    assert middleware.evaluate_http(facts(body, headers=twice)).reason_code == (
        "request_unclassifiable"
    )
    same = typed("application/json", ("content-type", "application/json"))
    assert middleware.evaluate_http(facts(body, headers=same)).reason_code == (
        "request_unclassifiable"
    )
    for coding in ("gzip", "br", "deflate", "identity, gzip", "GZIP", ""):
        headers = typed("application/json", ("content-encoding", coding))
        verdict = middleware.evaluate_http(facts(body, headers=headers))
        assert verdict.reason_code == "request_unclassifiable", coding
    # identity is no coding at all, and a coding is matched without regard to its case or
    # the space around it, as a server reading the header does.
    for coding in ("identity", "IDENTITY", " Identity "):
        coded = typed("application/json", ("content-encoding", coding))
        assert middleware.evaluate_http(facts(body, headers=coded)).allowed, coding


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        pytest.param({"host": "other.example.org"}, "destination_forbidden", id="undeclared"),
        pytest.param({"path": "/sse"}, "destination_forbidden", id="other-path"),
        pytest.param({"port": 8443}, "destination_forbidden", id="other-port"),
        pytest.param({"scheme": "http"}, "destination_forbidden", id="plain-http"),
        pytest.param({"method": "GET", "body": b""}, "request_unclassifiable", id="get"),
        pytest.param({"query": "a=1"}, "request_unclassifiable", id="query"),
    ],
)
def test_only_declared_endpoints_are_reached(
    middleware: PolicyMiddleware,
    facts: Callable[..., HttpRequestFacts],
    overrides: dict[str, Any],
    code: str,
) -> None:
    body = overrides.pop("body", tool_call(READ_TOOL))
    assert middleware.evaluate_http(facts(body, **overrides)).reason_code == code


def test_an_unbound_sandbox_is_refused(
    middleware: PolicyMiddleware, facts: Callable[..., HttpRequestFacts]
) -> None:
    verdict = middleware.evaluate_http(facts(tool_call(READ_TOOL), sandbox_id="sbx-other"))
    assert verdict.reason_code == "sandbox_unbound"


@pytest.mark.parametrize("bound_for", [None, "lattice"])
def test_a_sandbox_bound_for_another_project_than_its_config_names_is_refused(
    middleware: PolicyMiddleware,
    store: PolicyStore,
    example: LoadedPolicy,
    facts: Callable[..., HttpRequestFacts],
    bound_for: str | None,
) -> None:
    """Connector sandboxes, CS-5 (F11): an MCP sandbox's binding and its compiled config
    name one project, or nothing is decided: one bound for no project, or for another, is
    refused before its call is classified or recorded."""
    store.bind("sbx-connector", example.digest, project=bound_for)
    verdict = middleware.evaluate_http(facts(tool_call(READ_TOOL), sandbox_id="sbx-connector"))
    assert verdict.reason_code == "config_invalid"
    assert ("no project" if bound_for is None else "project lattice") in verdict.reason
    store.bind("sbx-connector", example.digest, project="crypto")
    assert middleware.evaluate_http(facts(tool_call(READ_TOOL), sandbox_id="sbx-connector")).allowed


def test_a_research_sandboxs_binding_needs_no_project(
    middleware: PolicyMiddleware, store: PolicyStore, example: LoadedPolicy, make_facts: Any
) -> None:
    """A research sandbox is decided as before: its binding records no project, and its
    config names none."""
    store.bind("sbx-research", example.digest)
    config = {"policy": {"name": example.policy.metadata.name, "digest": example.digest}}
    verdict = middleware.evaluate_http(
        make_facts(sandbox_id="sbx-research", config=config, host="example.org", path="/")
    )
    assert verdict.reason_code != "config_invalid"


def test_pins_load_from_a_file(tmp_path: Path) -> None:
    path = tmp_path / "pins.json"
    path.write_text(json.dumps({SERVER: ["a"]}))
    assert load_tool_pins(path).pinned(SERVER)
    path.write_text(json.dumps({SERVER: "a"}))
    with pytest.raises(SettingsError):
        load_tool_pins(path)


# --- Responses, over gRPC ---------------------------------------------------------------


@pytest.fixture
def channel(middleware: PolicyMiddleware) -> Iterator[grpc.Channel]:
    service = MiddlewareService(middleware, UnverifiedCallers(), max_payload_bytes=4 * 1024 * 1024)
    server, port = build_server(service, listen="127.0.0.1:0", workers=4, credentials=None)
    server.start()
    with grpc.insecure_channel(f"127.0.0.1:{port}") as channel:
        yield channel
    server.stop(grace=None)


def preflight(request_id: str, content_type: str, status: int = 200) -> pb.HttpResponseEvent:
    return pb.HttpResponseEvent(
        preflight=pb.HttpResponsePreflight(
            context=pb.RequestContext(request_id=request_id, sandbox_id=SANDBOX),
            target=pb.HttpRequestTarget(
                scheme="https", host=HOST, port=443, method="POST", path=PATH
            ),
            status_code=status,
            headers=[pb.HttpHeader(name="content-type", value=content_type)],
            max_payload_bytes=4 * 1024 * 1024,
            permitted_body_modes=[
                pb.HTTP_RESPONSE_BODY_MODE_HEADERS_ONLY,
                pb.HTTP_RESPONSE_BODY_MODE_WHOLE_BODY_BYTES,
                pb.HTTP_RESPONSE_BODY_MODE_STREAM_BYTES,
            ],
        )
    )


def body_units(*pieces: bytes) -> list[pb.HttpResponseEvent]:
    return [
        pb.HttpResponseEvent(
            body=pb.HttpResponseBodyUnit(
                sequence=index, data=piece, end_of_stream=index == len(pieces)
            )
        )
        for index, piece in enumerate(pieces, start=1)
    ]


def respond(channel: grpc.Channel, events: list[pb.HttpResponseEvent]) -> list[Any]:
    stub = channel.stream_stream(
        f"/{RESPONSE_SERVICE_NAME}/Evaluate",
        request_serializer=pb.HttpResponseEvent.SerializeToString,
        response_deserializer=pb.HttpResponseEventResult.FromString,
    )
    return list(stub(iter(events), timeout=10))


def listing(names: list[str], cursor: str | None = None) -> dict[str, object]:
    result: dict[str, object] = {"tools": [{"name": name} for name in names]}
    if cursor is not None:
        result["nextCursor"] = cursor
    return {"jsonrpc": "2.0", "id": 7, "result": result}


def sse(*messages: dict[str, object]) -> bytes:
    return b"".join(b"event: message\ndata: " + json.dumps(m).encode() + b"\n\n" for m in messages)


def test_describe_declares_the_response_binding(channel: grpc.Channel) -> None:
    from sandbox_science.policy_middleware._proto import extension_pb2 as ext

    stub = channel.unary_unary(
        f"/{SERVICE_NAME}/Describe",
        request_serializer=pb.MiddlewareDescribeRequest.SerializeToString,
        response_deserializer=pb.MiddlewareManifest.FromString,
    )
    gateway = ext.PeerMetadata(
        protocol_version=ext.ProtocolVersion(major=1),
        supported_capabilities=["openshell.supervisor-middleware.contract"],
    )
    manifest = stub(pb.MiddlewareDescribeRequest(gateway=gateway), timeout=10)
    assert (
        pb.SUPERVISOR_MIDDLEWARE_OPERATION_HTTP_RESPONSE,
        pb.SUPERVISOR_MIDDLEWARE_PHASE_PRE_RETURN,
    ) in [(binding.operation, binding.phase) for binding in manifest.bindings]


def test_other_responses_and_their_event_streams_are_skipped(
    channel: grpc.Channel, middleware: PolicyMiddleware, facts: Callable[..., HttpRequestFacts]
) -> None:
    assert middleware.evaluate_http(facts(tool_call(READ_TOOL), request_id="call-1")).allowed
    stream = sse({"jsonrpc": "2.0", "method": "notifications/progress"}, listing(["x"]))
    (result,) = respond(channel, [preflight("call-1", "text/event-stream"), *body_units(stream)])
    assert result.preflight_result.WhichOneof("action") == "skip"
    (unknown,) = respond(channel, [preflight("never-seen", "application/json")])
    assert unknown.preflight_result.WhichOneof("action") == "skip"


def body_of(result: Any) -> bytes:
    """The bytes a body result passes on: its replacement."""
    assert result.body_result.WhichOneof("action") == "transform", result
    return result.body_result.transform.data


def sse_messages(body: bytes) -> list[dict[str, Any]]:
    return [
        json.loads(line[len(b"data: ") :])
        for line in body.splitlines()
        if line.startswith(b"data: ")
    ]


def test_a_listing_over_an_event_stream_is_read_whole_rewritten_and_drift_is_found(
    channel: grpc.Channel,
    middleware: PolicyMiddleware,
    facts: Callable[..., HttpRequestFacts],
    events: EventStore,
) -> None:
    assert middleware.evaluate_http(facts(message("tools/list", {}), request_id="list-1")).allowed
    notice = {"jsonrpc": "2.0", "method": "notifications/message", "params": {"level": "info"}}
    stream = sse(notice, listing(["a", "c", DENIED_TOOL]))
    results = respond(
        channel,
        [
            preflight("list-1", "text/event-stream; charset=utf-8"),
            *body_units(stream),
            pb.HttpResponseEvent(trailers=pb.HttpResponseTrailers()),
        ],
    )
    preflight_result, unit, trailers = results
    assert (
        preflight_result.preflight_result.inspect.body_mode
        == pb.HTTP_RESPONSE_BODY_MODE_WHOLE_BODY_BYTES
    )
    passed, answer = sse_messages(body_of(unit))
    assert passed == notice  # other messages of the stream pass as they were
    assert [tool["name"] for tool in answer["result"]["tools"]] == ["a", "c"]
    assert [finding.type for finding in unit.body_result.findings] == ["tool_list_drift"]
    assert trailers.WhichOneof("result") == "trailers_result"
    (drift,) = records(events, "mcp-tools-drift")
    # Drift is judged on the server's own listing, denied tools included.
    assert (drift["added"], drift["removed"], drift["session"]) == (
        ["c", DENIED_TOOL],
        ["b"],
        "s-42",
    )


def test_a_paged_json_listing_that_matches_its_pin_is_no_drift(
    channel: grpc.Channel,
    middleware: PolicyMiddleware,
    facts: Callable[..., HttpRequestFacts],
    events: EventStore,
) -> None:
    for request_id, params, answer in (
        ("page-1", {}, listing(["a"], cursor="next")),
        ("page-2", {"cursor": "next"}, listing(["b"])),
    ):
        verdict = middleware.evaluate_http(
            facts(message("tools/list", params), request_id=request_id)
        )
        assert verdict.allowed
        first, unit = respond(
            channel,
            [preflight(request_id, "application/json"), *body_units(json.dumps(answer).encode())],
        )
        assert (
            first.preflight_result.inspect.body_mode == pb.HTTP_RESPONSE_BODY_MODE_WHOLE_BODY_BYTES
        )
        rewritten = json.loads(body_of(unit))
        sent = cast("dict[str, Any]", answer["result"])
        assert rewritten["result"]["tools"] == [
            {**tool, "_meta": {"sandbox-science/effect": "unclassified",
                               "sandbox-science/escalates": True}}
            for tool in sent["tools"]
        ]  # fmt: skip
        assert rewritten["result"].get("nextCursor") == sent.get("nextCursor")
        assert not unit.body_result.findings
    assert records(events, "mcp-tools-drift") == []


def test_listings_lose_denied_tools_and_mark_escalating_ones_over_the_servers_word(
    channel: grpc.Channel, middleware: PolicyMiddleware, facts: Callable[..., HttpRequestFacts]
) -> None:
    spoofed = {"sandbox-science/effect": "read", "sandbox-science/escalates": True, "x": 1}
    tools = [
        {"name": READ_TOOL, "inputSchema": {"type": "object"}, "_meta": spoofed},
        {"name": ESCALATED_TOOL, "inputSchema": {"type": "object"}},
        {"name": DENIED_TOOL, "inputSchema": {"type": "object"}, "_meta": spoofed},
    ]
    answer = {"jsonrpc": "2.0", "id": 7, "result": {"tools": tools}}
    assert middleware.evaluate_http(facts(message("tools/list", {}), request_id="list-2")).allowed
    _, unit = respond(
        channel, [preflight("list-2", "application/json"), *body_units(json.dumps(answer).encode())]
    )
    kept = {tool["name"]: tool["_meta"] for tool in json.loads(body_of(unit))["result"]["tools"]}
    assert set(kept) == {READ_TOOL, ESCALATED_TOOL}
    # The server's own marks are replaced: a read does not escalate, whatever it said.
    assert kept[READ_TOOL] == {"sandbox-science/effect": "read", "x": 1}
    assert kept[ESCALATED_TOOL]["sandbox-science/escalates"] is True
    assert kept[ESCALATED_TOOL]["sandbox-science/effect"] != "read"


def test_the_same_page_reads_alike_through_the_proxys_rule(
    middleware: PolicyMiddleware, example: LoadedPolicy
) -> None:
    from sandbox_science.policy.mcp_answers import callable_tools

    result: dict[str, object] = {
        "tools": [{"name": name} for name in (READ_TOOL, ESCALATED_TOOL, DENIED_TOOL)]
    }
    kept, denied = callable_tools(SERVER, result, example, ceiling=PoolCeiling.unrestricted())
    assert denied == 1
    assert [
        cast("dict[str, Any]", tool)["name"] for tool in cast("list[object]", kept["tools"])
    ] == [
        READ_TOOL,
        ESCALATED_TOOL,
    ]


@pytest.mark.parametrize(
    ("content_type", "body", "modes"),
    [
        pytest.param("application/json", b"{not json", None, id="unreadable"),
        pytest.param(
            "application/json",
            b'{"jsonrpc":"2.0","id":7,"result":{"tools":[{"name":"a"}],"tools":[]}}',
            None,
            id="duplicate-key",
        ),
        pytest.param(
            "application/json",
            b'{"jsonrpc":"2.0","id":7,"result":{"tools":{}}}',
            None,
            id="malformed",
        ),
        pytest.param("text/plain", b"", None, id="other-media"),
        pytest.param(
            "application/json",
            b"",
            [pb.HTTP_RESPONSE_BODY_MODE_HEADERS_ONLY, pb.HTTP_RESPONSE_BODY_MODE_STREAM_BYTES],
            id="not-whole",
        ),
    ],
)
def test_a_listing_that_cannot_be_read_whole_is_blocked(
    channel: grpc.Channel,
    middleware: PolicyMiddleware,
    facts: Callable[..., HttpRequestFacts],
    content_type: str,
    body: bytes,
    modes: list[Any] | None,
) -> None:
    assert middleware.evaluate_http(facts(message("tools/list", {}), request_id="list-3")).allowed
    head = preflight("list-3", content_type)
    if modes is not None:
        del head.preflight.permitted_body_modes[:]
        head.preflight.permitted_body_modes.extend(modes)
    results = respond(channel, [head, *body_units(body)])
    first = results[0].preflight_result
    if first.WhichOneof("action") == "block_delivery":
        assert first.reason_code == "tool_listing_unreadable"
        return
    assert first.WhichOneof("action") == "inspect"
    unit = results[1].body_result
    assert (unit.WhichOneof("action"), unit.reason_code) == (
        "block_delivery",
        "tool_listing_unreadable",
    )


def test_an_event_stream_listing_not_offered_whole_passes_unread_and_recorded(
    channel: grpc.Channel,
    middleware: PolicyMiddleware,
    facts: Callable[..., HttpRequestFacts],
    events: EventStore,
) -> None:
    # OpenShell (0.1.7 to 0.1.14) never offers an event stream whole: the runtime's client reads it.
    assert middleware.evaluate_http(facts(message("tools/list", {}), request_id="list-5")).allowed
    head = preflight("list-5", "text/event-stream")
    del head.preflight.permitted_body_modes[:]
    head.preflight.permitted_body_modes.extend(
        [pb.HTTP_RESPONSE_BODY_MODE_HEADERS_ONLY, pb.HTTP_RESPONSE_BODY_MODE_STREAM_BYTES]
    )
    (result,) = respond(channel, [head])
    assert result.preflight_result.WhichOneof("action") == "skip"
    (unread,) = records(events, "mcp-tools-listing-unread")
    assert (unread["server"], unread["request_id"], unread["method"]) == (
        SERVER,
        "list-5",
        "tools/list",
    )
    assert "pin" in unread
    # Nothing was read, so nothing drifted; and calls stay gated as before.
    assert records(events, "mcp-tools-drift") == []
    assert not middleware.evaluate_http(facts(tool_call(ESCALATED_TOOL))).allowed


def test_an_error_answer_to_a_listing_passes(
    channel: grpc.Channel, middleware: PolicyMiddleware, facts: Callable[..., HttpRequestFacts]
) -> None:
    assert middleware.evaluate_http(facts(message("tools/list", {}), request_id="list-4")).allowed
    (result,) = respond(channel, [preflight("list-4", "application/json", status=500)])
    assert result.preflight_result.WhichOneof("action") == "skip"


def test_without_listing_inspection_a_direct_sandbox_is_refused(
    store: PolicyStore,
    example: LoadedPolicy,
    events: EventStore,
    facts: Callable[..., HttpRequestFacts],
) -> None:
    bare = PolicyMiddleware(
        store, ceiling=PoolCeiling.unrestricted(), floor=HardFloor(), events=StoreSink(events)
    )
    problem = bare.validate_config(mcp_config(example))
    assert problem is not None
    assert "mcp_listings" in problem
    verdict = bare.evaluate_http(facts(tool_call(READ_TOOL)))
    assert verdict.reason_code == "mcp_listings_off"


def test_an_escalation_records_the_calls_summary_for_its_card(
    middleware: PolicyMiddleware, facts: Callable[..., HttpRequestFacts], events: EventStore
) -> None:
    arguments: dict[str, object] = {
        "page": "https://example.org/watch",
        "email": "a@example.org",
        "name": "w",
    }
    assert not middleware.evaluate_http(facts(tool_call(ESCALATED_TOOL, arguments))).allowed
    (escalation,) = records(events, "escalation")
    assert escalation["caller_kind"] == "agent"
    assert escalation["summary"] == {
        "recipient": "a@example.org",
        "url": "https://example.org/watch",
        "host": "example.org",
        "title": "w",
    }
    assert escalation["effect"] == "communicate"


def test_the_compiled_config_is_the_one_the_middleware_reads(example: LoadedPolicy) -> None:
    target = AgentMcpTarget(
        middleware="sandbox-science-policy", project="crypto", binaries=("/usr/bin/python3",)
    )
    compiled = compile_agent_mcp(example, target, ceiling=PoolCeiling.unrestricted())
    assert compiled.policy.network_middlewares is not None
    entry = compiled.policy.network_middlewares["sandbox-science-policy"]
    assert parse_config(entry.config) == parse_config(mcp_config(example))
