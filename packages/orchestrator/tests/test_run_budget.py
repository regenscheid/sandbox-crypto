# SPDX-License-Identifier: MIT
"""Spending during a run (run-service spec RS-6a, RS-6c and RS-6d, as the owner decided
on 2026-10-15: spending is mostly enforced upstream, by the gateway's own budget, and a
project's own limit is an optional daily cost, as the gateway reports it).

With no limit, as by default, nothing stops a run for spending but the gateway (D102).
With a limit, the model-call journal refuses the next paid call once the project's calls
over the last 24 hours reached it, or once the run's own calls reached its part of it,
and the run stops ``gateway_budget``, as at the gateway's own refusal, with the local
reason in ``summaries.budget``. What arrives after that waits, as after that refusal.

The scripted gateway reports a call's cost in LiteLLM's header when its reply has one.
"""

from __future__ import annotations

from sandbox_science.contracts import ExecutionContext
from sandbox_science.orchestrator import service as service_module
from sandbox_science.orchestrator.jobstate import JobState
from sandbox_science.orchestrator.runstate import WINDOW
from sandbox_science.testing import eventually

from .loop_harness import PROJECT, SESSION, Harness, Reply, call
from .loop_harness import gateway as gateway
from .loop_harness import harness as harness
from .loop_harness import worker as worker
from .test_run_service import ended, names, post, refusal, runs, serving, states


async def test_without_a_limit_nothing_stops_a_run_for_its_cost(harness: Harness) -> None:
    post(harness, "m-1", "Read the plan, then answer.")
    replies = (Reply(calls=[call("plan_read")], cost="1000"), Reply("Done.", cost="1000"))
    async with serving(harness, *replies, run_share=0.5):
        (record,) = await ended(harness)
    assert (record.stopped, record.final_text) == ("answered", "Done.")
    assert len(harness.gateway.main) == 2


async def test_a_run_that_reaches_the_limit_stops_before_its_next_call(
    harness: Harness,
) -> None:
    runs(harness).set_cost_limit(PROJECT, 0.01)  # reached by the first call
    post(harness, "m-1", "Read the plan, then answer.")
    replies = (Reply(calls=[call("plan_read")], cost="0.02"), Reply("Never sent."))
    async with serving(harness, *replies):
        (record,) = await ended(harness)
    assert (record.stopped, record.failure, record.final_text) == ("gateway_budget", None, None)
    assert refusal(record).startswith("model_budget: the project's local")
    assert len(harness.gateway.main) == 1
    assert [tool["tool"] for tool in record.tools] == ["plan_read"]  # its call still ran
    assert states(harness) == {"m-1": "delivered"}
    stopped = runs(harness).events(PROJECT, SESSION, names(harness)[0])[-1]
    assert stopped.data["stopped"] == "gateway_budget"


async def test_a_call_without_a_known_cost_remains_visible_but_does_not_stop_the_run(
    harness: Harness,
) -> None:
    """An unknown charge does not prove the local limit was reached; LiteLLM's
    upstream budget remains the primary paid-call control."""
    runs(harness).set_cost_limit(PROJECT, 1000)
    post(harness, "m-1", "Read the plan, then answer.")
    async with serving(harness, Reply(calls=[call("plan_read")]), Reply("Done.", cost="0.5")):
        (record,) = await ended(harness)
    assert (record.stopped, record.final_text) == ("answered", "Done.")
    assert len(harness.gateway.main) == 2
    assert runs(harness).unpriced_calls(PROJECT, record.started_at - WINDOW) == 1
    assert not runs(harness).over_cost_limit(PROJECT, record.ended_at)
    runs(harness).set_cost_limit(PROJECT, None)
    assert not runs(harness).over_cost_limit(PROJECT, record.ended_at)


async def test_a_gateway_that_refuses_for_its_budget_ends_the_run_and_the_session_waits(
    harness: Harness,
) -> None:
    """RS-6d: the gateway's own budget, as LiteLLM keeps it for the key. The refused call
    is not tried again, the run ends there, and the message waits, no run starting for it
    until the session's wait is over."""
    refusal = '{"error":{"message":"Budget has been exceeded! Current cost: 5.1, Max budget: 5.0","type":"budget_exceeded","param":null,"code":"400"}}'  # noqa: E501
    post(harness, "m-1", "Are you there?")
    replies = (Reply(status=400, error=refusal), Reply("Never sent."))
    async with serving(harness, *replies) as service:
        (record,) = await ended(harness)
        await eventually(lambda: (PROJECT, SESSION) in service.waiting_until)
        waited = service.waiting_until[PROJECT, SESSION] - service.clock.monotonic()
        assert waited > service_module.MAX_WAIT - 60
        assert len(names(harness)) == 1  # no other run starts for the waiting message
    assert (record.stopped, record.failure, record.final_text) == ("gateway_budget", None, None)
    assert len(harness.gateway.main) == 1
    assert states(harness) == {"m-1": "held"}  # original work needs explicit Resume
    stopped = runs(harness).events(PROJECT, SESSION, names(harness)[0])[-1]
    assert stopped.data["stopped"] == "gateway_budget"


async def test_what_arrives_after_the_limit_is_reached_waits(harness: Harness) -> None:
    """An answer stands; an input already offered to this budget-stopped work remains
    held for its explicit Resume, without a fresh root or another paid call."""
    runs(harness).set_cost_limit(PROJECT, 0.01)

    async def another() -> None:
        post(harness, "m-2", "And one more thing.")

    post(harness, "m-1", "A quick question.")
    replies = (Reply("The answer.", before=another, cost="0.02"), Reply("Never sent."))
    async with serving(harness, *replies):
        (record,) = await ended(harness)
        await eventually(lambda: states(harness).get("m-2") == "held", timeout=10)
    assert (record.stopped, record.final_text) == ("gateway_budget", "The answer.")
    assert len(harness.gateway.main) == 1
    assert record.delivered["messages"] == ["m-1"]
    assert states(harness) == {"m-1": "delivered", "m-2": "held"}
    (held,) = [m for m in runs(harness).messages(PROJECT, SESSION) if m.message_id == "m-2"]
    assert held.reason == "interrupted"
    assert held.offered == names(harness)[0]
    assert held.run is None
    assert runs(harness).over_cost_limit(PROJECT, record.ended_at)
    assert len(names(harness)) == 1


async def test_a_run_stops_once_it_has_used_its_part_of_the_limit(harness: Harness) -> None:
    runs(harness).set_cost_limit(PROJECT, 1.0)
    post(harness, "m-1", "Read the plan, then answer.")
    replies = (Reply(calls=[call("plan_read")], cost="0.6"), Reply("Never sent."))
    async with serving(harness, *replies, run_share=0.5):
        (record,) = await ended(harness)
    assert (record.stopped, record.final_text) == ("gateway_budget", None)
    assert "used its share (50%)" in refusal(record)
    assert len(harness.gateway.main) == 1
    assert not runs(harness).over_cost_limit(PROJECT, record.ended_at)  # the day's is not


async def test_a_run_within_its_limit_goes_on(harness: Harness) -> None:
    runs(harness).set_cost_limit(PROJECT, 1.0)
    post(harness, "m-1", "Read the plan, then answer.")
    replies = (Reply(calls=[call("plan_read")], cost="0.1"), Reply("Done.", cost="0.1"))
    async with serving(harness, *replies, run_share=0.5):
        (record,) = await ended(harness)
    assert (record.stopped, record.final_text) == ("answered", "Done.")
    assert record.usage is not None
    assert [usage.cost for usage in record.usage] == [0.1, 0.1]


async def test_a_limit_counts_what_the_watcher_and_reviewer_spent(harness: Harness) -> None:
    """Lab 40, B5: their calls count in the project's cost, so a limit they reached
    refuses the next paid call, as MAIN's calls would; no gateway call is made."""
    runs(harness).set_cost_limit(PROJECT, 0.01)
    jobs = JobState(harness.state)
    try:
        context = ExecutionContext(project_id=PROJECT, session_id=SESSION, environment_id="e")
        call = jobs.reserve(context, "run-1", "exe-1", "watcher", {}, 60, 0)
        assert call is not None
        jobs.finish_call(call, "fine", "small", 10, 2, 0.02)
    finally:
        jobs.close()
    post(harness, "m-1", "Are you there?")
    async with serving(harness, Reply("Never sent.")):
        (record,) = await ended(harness)
    assert record.stopped == "gateway_budget"
    assert harness.gateway.main == []
