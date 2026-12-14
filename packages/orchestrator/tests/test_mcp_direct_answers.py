# SPDX-License-Identifier: MIT
"""A held call answered while the client checks the middleware's word on it (D98).

The direct path's fixtures (``test_mcp_direct``): a fake OpenShell, the real policy
middleware, and the production check of a held call over the real worker's confirmation
route. The answer is given between the middleware's refusal of the call's next try and the
client's check of that refusal, which is where a real answer can land.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import cast

import pytest

from sandbox_science.orchestrator import connectors as connectors_module
from sandbox_science.orchestrator.connectors import Connectors
from sandbox_science.orchestrator.mcp_direct import HeldCall
from sandbox_science.orchestrator.notices import CONNECTOR_RESULT

from .test_mcp_direct import (
    ESCALATED_TOOL,
    SERVER,
    Gateway,
    client,
    held_request,
    spoofed_call,
)
from .test_mcp_direct import events as events
from .test_mcp_direct import gateway as gateway
from .test_mcp_direct import worker_check as worker_check


@pytest.mark.parametrize("answer", ["deny", "approve"])
async def test_an_answer_that_lands_as_a_held_try_is_checked_is_the_calls_answer(
    gateway: Gateway, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    """DA-10, D98: the user's answer to a held call's request, or the workspace relay's
    denial of a request a parent withdrew, can land after the middleware refused the call's
    next try as still held and before the client checked that refusal. The call then ends
    as its request was answered, denied or run, never as an unconfirmed server error."""
    monkeypatch.setattr(connectors_module, "APPROVAL_POLL", (0.05, 0.05))
    checks: list[tuple[int, str]] = []

    async def answered_meanwhile(request: int, reason: str, call: HeldCall) -> bool:
        checks.append((request, reason))
        if checks.count((request, "approval_required")) == 2:
            # The second try was refused as held; its request is answered before its check.
            (gateway.deny if answer == "deny" else gateway.approve)(request)
        return await gateway.check(request, reason, call)

    direct = client(replace(gateway, check=answered_meanwhile))
    heard: list[dict[str, object] | None] = []

    async def on_approval(wait: dict[str, object] | None) -> None:
        heard.append(wait)

    connectors = Connectors(direct, [SERVER], session="s-1", on_approval=on_approval)
    try:
        await connectors.load()
        text, record = await connectors.call(ESCALATED_TOOL, {"url": "https://a.example"})
    finally:
        await direct.close()
    request = cast(int, record["permission_request"])
    assert checks[:2] == [(request, "approval_required")] * 2
    assert "unconfirmed_request" not in record
    assert heard[-1] is None  # the wait ended
    if answer == "deny":
        assert (record["error"], json.loads(text)["error"]["kind"]) == (
            "approval_denied",
            "approval_denied",
        )
        assert gateway.reached == []
    else:
        assert "error" not in record
        assert text == f"{CONNECTOR_RESULT.text}{ESCALATED_TOOL} ran"
        assert gateway.reached == [ESCALATED_TOOL]


async def test_a_server_cannot_end_a_call_denied_with_another_calls_denied_request(
    gateway: Gateway,
) -> None:
    """The answer a held try's refusal is taken for is the control side's for this call: a
    server that names another call's denied request as holding this one is the server's
    error, never this call's denial."""
    first = await held_request(gateway, {"url": "https://example.org/a"})
    second = await held_request(gateway, {"url": "https://example.org/b"})
    gateway.deny(first)
    gateway.approve(second)  # so the second call reaches the server
    error, record, heard = await spoofed_call(
        gateway, f"approval_required_r{first}", ESCALATED_TOOL, {"url": "https://example.org/b"}
    )
    assert error["kind"] == "server_error"
    assert record["unconfirmed_request"] == first
    assert heard == []  # no card, no wait
    assert gateway.reached == [ESCALATED_TOOL]
