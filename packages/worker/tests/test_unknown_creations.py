# SPDX-License-Identifier: MIT
"""Creations with an unknown outcome are reconciled on confirmed absence (B3).

Against the fake ``openshell`` of ``test_environments``: a creation whose response was
lost before any identity appeared stays ``creating`` until two gateway reads, at least
``creation_recheck`` apart and past ``creation_grace``, find no trace of its sandbox.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sandbox_science.contracts import EnvironmentState, ErrorKind
from sandbox_science.testing import FakeClock, eventually
from sandbox_science.worker.backends import OpenShellBackend
from sandbox_science.worker.cli import main
from sandbox_science.worker.environments import CREATION_UNKNOWN
from sandbox_science.worker.errors import WorkerError
from sandbox_science.worker.state_lock import StateLock
from sandbox_science.worker.unknown_creations import (
    CREATION_ROLLED_BACK,
    ENVIRONMENT_LABEL,
    CreationReconciler,
)

from .test_environments import IMAGE, TARGETS, Setup

pytestmark = pytest.mark.slow

GRACE = 420.0
RECHECK = 30.0


@pytest.fixture
def paused(tmp_path: Path) -> Setup:
    return Setup(tmp_path, clock=FakeClock(datetime.now(UTC)))


async def lost(setup: Setup, environment_id: str = "env-1") -> None:
    """A creation whose response is lost before the gateway shows any sandbox."""
    setup.fake.update(fail_create=True)
    with pytest.raises(WorkerError, match="could not start"):
        await setup.environments.create(setup.request(environment_id))
    setup.fake.update(fail_create=False)
    info = setup.environments.get(environment_id)
    assert info.state is EnvironmentState.CREATING
    assert info.sandbox_id is None


def label(setup: Setup) -> None:
    """Turn on ``label_environments`` for the setup's pool."""
    environments = setup.environments
    environments.settings = environments.settings.model_copy(update={"label_environments": True})


def no_sandbox_touched(setup: Setup) -> None:
    for command in ("delete", "stop", "start"):
        assert setup.fake.calls("sandbox", command) == []


async def test_one_read_past_the_grace_stays_inconclusive(paused: Setup) -> None:
    await lost(paused)
    original = paused.environments.get("env-1")
    with pytest.raises(WorkerError, match="ended less than the creation grace") as young:
        await paused.environments.delete("env-1")
    assert young.value.kind is ErrorKind.UNAVAILABLE
    assert "creation outcome is unknown" in young.value.message
    assert paused.fake.calls("sandbox", "list") == []
    assert paused.environments.records.observations(original) == ()

    paused.fake_clock().advance(GRACE + 1)
    with pytest.raises(WorkerError, match=r"seen absent once, at .*a second read after"):
        await paused.environments.delete("env-1")
    assert paused.environments.get("env-1") == original
    assert "env-1" in paused.environments.records.live(["p1"])
    [seen] = paused.environments.records.observations(original)
    assert seen.observed_at == paused.fake_clock().now()
    assert seen.listed == 0
    # A second read too soon confirms nothing either.
    paused.fake_clock().advance(RECHECK - 1)
    result = await paused.environments.reconcile_creation("env-1")
    assert result.action == "inconclusive"
    assert "seen absent 2 times since" in result.message
    assert result.retry_at == seen.observed_at + timedelta(seconds=RECHECK)
    assert paused.environments.get("env-1").state is EnvironmentState.CREATING
    no_sandbox_touched(paused)


async def test_two_reads_past_the_grace_confirm_absence(paused: Setup) -> None:
    other, _ = await paused.environments.create(paused.request("env-2"))
    await lost(paused)
    original = paused.environments.get("env-1")
    paused.fake_clock().advance(GRACE + 1)
    first = await paused.environments.reconcile_creation("env-1")
    assert first.action == "inconclusive"
    paused.fake_clock().advance(RECHECK)
    second = await paused.environments.reconcile_creation("env-1")
    assert second.action == "rolled_back"
    assert CREATION_ROLLED_BACK in second.message
    deleted = paused.environments.get("env-1")
    assert deleted.state is EnvironmentState.DELETED
    records = paused.environments.records
    assert records.deletion_confirmed(original)
    reconciled = records.reconciliation("env-1")
    assert reconciled is not None
    assert reconciled[:2] == (original.sandbox, CREATION_ROLLED_BACK)
    assert reconciled[3] == 2
    assert records.observations(original) == ()  # forgotten with the record's other reads
    assert "env-1" not in records.live(["p1"])
    no_sandbox_touched(paused)
    assert other.sandbox in paused.fake.read()["sandboxes"]
    # The ID is free again, under a new sandbox name.
    again, created = await paused.environments.create(paused.request())
    assert created
    assert again.state is EnvironmentState.READY
    assert again.sandbox != original.sandbox


@pytest.mark.parametrize("where", ["get", "list"])
async def test_a_sandbox_that_appears_between_reads_is_adopted_never_deleted(
    paused: Setup, where: str
) -> None:
    await lost(paused)
    original = paused.environments.get("env-1")
    paused.fake_clock().advance(GRACE + 1)
    assert (await paused.environments.reconcile_creation("env-1")).action == "inconclusive"
    # The disconnected upstream creation completes after the first read.
    if where == "get":
        paused.fake.update(sandboxes={original.sandbox: {"id": "late-id", "phase": "Ready"}})
    else:  # listed only, as a listing may run ahead of the name's lookup
        paused.fake.update(extra_listed=[{"id": "late-id", "name": original.sandbox}])
    paused.fake_clock().advance(RECHECK)
    result = await paused.environments.reconcile_creation("env-1")
    assert result.action == "adopted"
    adopted = paused.environments.get("env-1")
    assert adopted.state is EnvironmentState.CREATING
    assert adopted.sandbox_id == "late-id"
    no_sandbox_touched(paused)
    assert not paused.environments.records.deletion_confirmed(adopted)
    again = await paused.environments.reconcile_creation("env-1")
    assert again.action == "skipped"
    assert "deletes it by identity" in again.message


@pytest.mark.parametrize("problem", ["paged", "labels", "nameless", "incomplete"])
async def test_a_listing_that_cannot_show_absence_confirms_nothing(
    paused: Setup, problem: str
) -> None:
    await lost(paused)
    original = paused.environments.get("env-1")
    if problem == "paged":
        paused.fake.update(endless_pages=True)
        reason = "more than 32 pages"
    elif problem == "labels":
        label(paused)
        other = {"id": "x", "name": "ss-other", "labels": {ENVIRONMENT_LABEL: "env-1"}}
        paused.fake.update(extra_listed=[other])
        reason = f"carries {ENVIRONMENT_LABEL}=env-1"
    elif problem == "nameless":
        paused.fake.update(extra_listed=[{"name": original.sandbox}])
        reason = "without an identity"
    else:  # another gateway or workspace, or a gateway rebuilding its index
        ready, _ = await paused.environments.create(paused.request("env-ready"))
        paused.fake.update(list_empty=True)
        reason = f"listing incomplete: the worker's sandboxes {ready.sandbox} are not listed"
    for _ in range(3):
        paused.fake_clock().advance(GRACE)
        result = await paused.environments.reconcile_creation("env-1")
        assert result.action == "inconclusive"
        assert reason in result.message
    assert paused.environments.records.observations(original) == ()
    assert paused.environments.get("env-1").state is EnvironmentState.CREATING


async def test_gateway_failures_count_as_no_read(paused: Setup) -> None:
    await lost(paused)
    paused.fake_clock().advance(GRACE + 1)
    paused.fake.update(fail_list=True)
    with pytest.raises(WorkerError, match="synthetic gateway unavailable"):
        await paused.environments.reconcile_creation("env-1")
    assert paused.environments.records.observations(paused.environments.get("env-1")) == ()


async def test_delete_succeeds_by_the_same_rule(paused: Setup) -> None:
    await lost(paused)
    paused.fake_clock().advance(GRACE + 1)
    with pytest.raises(WorkerError, match="seen absent once"):
        await paused.environments.delete("env-1")
    paused.fake_clock().advance(RECHECK)
    deleted = await paused.environments.delete("env-1")
    assert deleted.state is EnvironmentState.DELETED
    reconciled = paused.environments.records.reconciliation("env-1")
    assert reconciled is not None
    assert reconciled[1] == CREATION_ROLLED_BACK
    no_sandbox_touched(paused)


DRIVER_REFUSAL = (
    "code: 'Client specified an invalid argument', message: \"invalid kubernetes"
    " driver_config: unknown field `labels`, expected one of `node_selector`,"
    ' `runtime_class_name`, `tolerations`, `priority_class_name`"'
)
"""A refusal as OpenShell's CLI reports one: ``code: '<the code's description>', message:
"<the gateway's>"``, the form of every CLI on babbage from 0.1.3 to 0.1.12 (2026-12-12)."""


@pytest.mark.parametrize(
    "refusal",
    [
        DRIVER_REFUSAL,
        # Two refusals 0.1.12's CLI printed on babbage, framed and wrapped by miette: a name
        # over 19 characters, and a message with apostrophes of its own.
        "\x1b[31mError:\x1b[0m   \u00d7 code: 'Client specified an invalid argument',"
        ' message: "name exceeds\n  │ maximum length (22 > 19)"',
        "Error:   \u00d7 code: 'Client specified an invalid argument', message: \"filesystem\n"
        "  │ read_only path '/var/log' cannot be removed on a live sandbox\"",
        # FailedPrecondition's description has an apostrophe.
        "code: 'The system is not in a state required for the operation's execution',"
        " message: \"provider 'x' not found\"",
        "code: 'The system is not in a state required for the\n  │ operation's execution'",
        "code: 'The caller does not have permission to execute the specified operation'",
        "code: 'The request does not have valid authentication credentials', message: \"x\"",
        # 0.1.11's create writes its tries of a busy gateway before the report.
        "gateway busy (MUTATION_LOCK_TIMEOUT); retrying in 2s (attempt 1, budget 58s left)\n"
        "Error:   \u00d7 code: 'Client specified an invalid argument', message: \"x\"",
        # Forms accepted before, which no CLI on babbage prints.
        "status: 'Client specified an invalid argument', self: \"invalid kubernetes\"",
        "status: FailedPrecondition, message: \"provider 'x' not found\"",
        "status: 'The caller does not have permission to execute the specified operation'",
    ],
)
async def test_a_creation_the_gateway_refused_is_rolled_back_at_once(
    paused: Setup, refusal: str
) -> None:
    other, _ = await paused.environments.create(paused.request("env-2"))
    paused.fake.update(create_refused=refusal)
    with pytest.raises(WorkerError, match="failed"):
        await paused.environments.create(paused.request("env-1"))
    paused.fake.update(create_refused=None)
    # No grace and no second read: the creation's own cleanup confirmed absence.
    deleted = paused.environments.get("env-1")
    assert deleted.state is EnvironmentState.DELETED
    reconciled = paused.environments.records.reconciliation("env-1")
    assert reconciled is not None
    assert reconciled[1] == CREATION_ROLLED_BACK
    assert "env-1" not in paused.environments.records.live(["p1"])
    no_sandbox_touched(paused)
    assert other.sandbox in paused.fake.read()["sandboxes"]


@pytest.mark.parametrize(
    "failure",
    [
        "code: 'The service is currently unavailable', message: \"x\"",
        # The status at the head of the report decides, not one a message quotes.
        "code: 'Internal error', message: \"code: 'Client specified an invalid argument',"
        ' message: \\"x\\""',
        "code: 'Deadline expired before operation could complete'",
        "code: 'Some entity that we attempted to create already exists', message: \"x\"",
        # As 0.1.12's CLI says them on babbage: a stopped gateway, and a name already taken.
        "Error:   \u00d7 connect error: transport error",
        "Error:   \u00d7 sandbox 'up10' already exists\n  │\n  │ hint: delete it first with:"
        " openshell sandbox delete <name>\n  │ or use a different name",
        # As 0.1.14's say a failed connection, by its source: with the cause, and a
        # certificate it does not trust as an error of its own.
        "Error:   \u00d7 connect error: transport error: tcp connect error: Connection refused\n"
        "  │ (os error 111)",
        "Error:   \u00d7 TLS error: gateway TLS connection failed: transport error: invalid peer\n"
        "  │ certificate: UnknownIssuer",
        # A create that gave up on its own retries of a busy gateway (0.1.11) has no status:
        # the report is the last status's message and the count (create_retry.rs).
        "Error:   \u00d7 acquire sandbox mutation lock timed out waiting for a concurrent"
        " mutation; retry the request (create retry stopped after 5 create attempts)",
        # A status is the report's only at its head: not one a report without a status
        # quotes, nor what follows a word that ends in "code:".
        "Error:   \u00d7 sandbox 'x' already exists (holder status unavailable: code: 'Client"
        ' specified an invalid argument\', message: "x")',
        "Error:   \u00d7 the driver exited with code: PermissionDenied",
        "Error:   \u00d7 bad unicode: InvalidArgument",
        "gateway busy; status: FailedPrecondition is not what the gateway said",
        "status: 'The service is currently unavailable'",
        "status: 'Internal error', self: \"status: 'Client specified an invalid argument'\"",
        "status: 'Deadline expired before operation could complete'",
    ],
)
async def test_any_other_failure_leaves_the_outcome_unknown(paused: Setup, failure: str) -> None:
    paused.fake.update(create_refused=failure)
    with pytest.raises(WorkerError, match="failed"):
        await paused.environments.create(paused.request("env-1"))
    paused.fake.update(create_refused=None)
    assert paused.environments.get("env-1").state is EnvironmentState.CREATING
    result = await paused.environments.reconcile_creation("env-1")
    assert result.action == "inconclusive"
    assert "less than the creation grace" in result.message


async def test_a_refused_creation_whose_listing_cannot_show_absence_waits(
    paused: Setup,
) -> None:
    await paused.environments.create(paused.request("env-2"))
    paused.fake.update(create_refused=DRIVER_REFUSAL, list_empty=True)
    with pytest.raises(WorkerError, match="failed"):
        await paused.environments.create(paused.request("env-1"))
    paused.fake.update(create_refused=None)
    assert paused.environments.get("env-1").state is EnvironmentState.CREATING
    result = await paused.environments.reconcile_creation("env-1")
    assert result.action == "inconclusive"
    paused.fake.update(list_empty=False)
    result = await paused.environments.reconcile_creation("env-1")
    assert result.action == "rolled_back"


async def test_a_retried_creation_replaces_a_confirmed_absence(paused: Setup) -> None:
    await lost(paused)
    original = paused.environments.get("env-1")
    paused.fake_clock().advance(GRACE + 1)
    with pytest.raises(WorkerError, match="seen absent once"):
        await paused.environments.create(paused.request())
    paused.fake_clock().advance(RECHECK)
    replacement, created = await paused.environments.create(paused.request())
    assert created
    assert replacement.sandbox != original.sandbox
    assert paused.fake.calls("sandbox", "delete") == []


async def test_the_automatic_pass_clears_unknown_outcomes(paused: Setup) -> None:
    clock = paused.fake_clock()
    ready, _ = await paused.environments.create(paused.request("env-ready"))
    await lost(paused)
    reconciler = CreationReconciler(paused.environments, RECHECK, clock=clock)
    task = asyncio.create_task(reconciler.run())
    try:
        # Younger than the grace: the passes make no read.
        for _ in range(int(GRACE // RECHECK) - 1):
            await eventually(lambda: clock.sleepers == 1)
            clock.advance(RECHECK)
        await eventually(lambda: clock.sleepers == 1)
        assert paused.fake.calls("sandbox", "list") == []
        clock.advance(2 * RECHECK)  # past the grace: the first read
        await eventually(lambda: len(paused.fake.calls("sandbox", "list")) == 1)
        await eventually(lambda: clock.sleepers == 1)
        assert paused.environments.get("env-1").state is EnvironmentState.CREATING
        clock.advance(RECHECK)  # the second
        await eventually(lambda: paused.environments.get("env-1").state is EnvironmentState.DELETED)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert paused.environments.get("env-ready") == ready
    no_sandbox_touched(paused)


async def test_the_pass_skips_young_records_identities_and_busy_environments(
    paused: Setup, caplog: pytest.LogCaptureFixture
) -> None:
    await lost(paused)
    await lost(paused, "env-2")
    paused.fake_clock().advance(GRACE + 1)
    await lost(paused, "env-young")
    paused.fake.update(fail_create_after=True, fail_delete=True)
    with pytest.raises(WorkerError, match="creation response lost"):
        await paused.environments.create(paused.request("env-identity"))
    paused.fake.update(fail_create_after=False, fail_delete=False)
    assert paused.environments.get("env-identity").sandbox_id is not None
    # A deletion of env-2 under way holds its lock; the pass leaves env-2 to it.
    assert (await paused.environments.reconcile_creation("env-2")).action == "inconclusive"
    paused.fake_clock().advance(RECHECK)
    holding, go = asyncio.Event(), asyncio.Event()

    async def hold(environment_id: str) -> None:
        if environment_id == "env-2":
            holding.set()
            await go.wait()

    paused.environments.required_deleting.append(hold)
    deletion = asyncio.create_task(paused.environments.delete("env-2"))
    await holding.wait()
    results = await paused.environments.reconcile_creations()
    go.set()
    assert (await deletion).state is EnvironmentState.DELETED
    assert [(r.environment_id, r.action) for r in results] == [("env-1", "inconclusive")]
    assert paused.environments.get("env-young").state is EnvironmentState.CREATING
    # The creation still unknown past the grace is a record of its own (D103's alert).
    unknown = [r for r in caplog.records if getattr(r, "event", None) == CREATION_UNKNOWN]
    assert [(getattr(r, "environment", None), r.levelname) for r in unknown] == [
        ("env-1", "WARNING")
    ]
    assert getattr(unknown[0], "project", None)


# The operator command.


def settings_file(setup: Setup, recheck: float = RECHECK) -> Path:
    path = setup.tmp / "worker.toml"
    path.write_text(
        f'token_file = "worker.token"\nstate_dir = "{setup.state_dir}"\n\n'
        f'[openshell]\nisolation_tier = 3\ncli = "{setup.fake.cli}"\n'
        f'env = {{FAKE_OPENSHELL_STATE = "{setup.fake.path}", PATH = "{os.environ["PATH"]}"}}\n\n'
        "[openshell.environments]\n"
        f'policy_store = "{setup.tmp / "middleware"}"\ntargets = "{TARGETS}"\n'
        f'ceiling = "{setup.tmp / "pool-ceiling.yaml"}"\nprofiles = {{minimal = "{IMAGE}"}}\n'
        f"creation_recheck = {recheck}\n"
    )
    return path


def lost_long_ago(setup: Setup, environment_id: str = "env-1", age: float = GRACE + 60) -> None:
    """A creation with an unknown outcome, recorded ``age`` seconds ago."""
    asyncio.run(lost(setup, environment_id))
    info = setup.environments.get(environment_id)
    old = datetime.now(UTC) - timedelta(seconds=age)
    setup.environments.records.save(info.model_copy(update={"created_at": old, "updated_at": old}))
    setup.environments.records.create_ended(info, old)


def test_the_command_lists_creating_environments(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    setup = Setup(tmp_path)
    asyncio.run(setup.environments.create(setup.request("env-ready")))
    lost_long_ago(setup)
    settings = settings_file(setup)
    assert main(["environments", "list", "--settings", str(settings), "--state", "creating"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 1
    assert out[0].startswith("env-1 creating project p1 session sandbox ss-")
    assert "(no identity)" in out[0]
    assert out[0].endswith("seen absent 0 times")
    assert main(["environments", "list", "--settings", str(settings)]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 2


def test_the_command_refuses_without_waiting_then_confirms(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    setup = Setup(tmp_path)
    lost_long_ago(setup)
    settings = str(settings_file(setup))
    assert main(["environments", "reconcile", "--settings", settings, "--no-wait", "env-1"]) == 1
    out = capsys.readouterr().out
    assert out.startswith("inconclusive: sandbox creation outcome is unknown")
    assert "seen absent once, at " in out
    assert "a second read after " in out
    assert setup.environments.get("env-1").state is EnvironmentState.CREATING
    assert main(["environments", "list", "--settings", settings, "--state", "creating"]) == 0
    assert "seen absent 1 times, last at " in capsys.readouterr().out


def test_the_command_waits_for_the_second_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    setup = Setup(tmp_path)
    lost_long_ago(setup)
    settings = str(settings_file(setup, recheck=1))
    assert main(["environments", "reconcile", "--settings", settings, "env-1"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("waiting: ")
    assert "seen absent once" in out[0]
    assert out[1].startswith("rolled_back: ")
    assert f"env-1 is deleted ({CREATION_ROLLED_BACK})" in out[1]
    assert setup.environments.get("env-1").state is EnvironmentState.DELETED
    no_sandbox_touched(setup)


def test_the_command_adopts_a_sandbox_that_exists(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    setup = Setup(tmp_path)
    lost_long_ago(setup)
    sandbox = setup.environments.get("env-1").sandbox
    setup.fake.update(sandboxes={sandbox: {"id": "late-id", "phase": "Ready"}})
    assert (
        main(["environments", "reconcile", "--settings", str(settings_file(setup)), "env-1"]) == 0
    )
    out = capsys.readouterr().out
    assert out.startswith(f"adopted: sandbox {sandbox} exists with identity late-id")
    assert setup.environments.get("env-1").sandbox_id == "late-id"
    no_sandbox_touched(setup)


def test_the_command_refuses_a_young_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    setup = Setup(tmp_path)
    lost_long_ago(setup, age=60)
    assert (
        main(["environments", "reconcile", "--settings", str(settings_file(setup)), "env-1"]) == 1
    )
    out = capsys.readouterr().out
    assert out.startswith("inconclusive: ")
    assert "ended less than the creation grace (420 s) ago" in out
    assert setup.fake.calls("sandbox", "list") == []


def test_the_command_refuses_while_the_worker_runs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    setup = Setup(tmp_path)
    lost_long_ago(setup)
    with StateLock(setup.state_dir):
        code = main(["environments", "reconcile", "--settings", str(settings_file(setup)), "env-1"])
    assert code == 1
    error = capsys.readouterr().err
    assert "another worker uses the state directory" in error
    assert "reconciles creating environments itself every 30 s" in error
    assert setup.environments.get("env-1").state is EnvironmentState.CREATING


def test_the_command_reports_other_states(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    setup = Setup(tmp_path)
    asyncio.run(setup.environments.create(setup.request()))
    settings = str(settings_file(setup))
    assert main(["environments", "reconcile", "--settings", settings, "env-1"]) == 1
    assert capsys.readouterr().out == "skipped: env-1 is ready, not creating\n"
    assert main(["environments", "reconcile", "--settings", settings, "nope"]) == 1
    assert "no environment 'nope'" in capsys.readouterr().err


# Review fixes: the grace from the command's end, complete listings, the monotonic
# clock, deferred deletion hooks, the environment label and paged listings.


async def test_the_grace_counts_from_the_end_of_the_create_command(paused: Setup) -> None:
    clock = paused.fake_clock()
    gate = paused.tmp / "create-gate"
    paused.fake.update(create_gate=str(gate), fail_create=True)
    creation = asyncio.create_task(paused.environments.create(paused.request()))
    await eventually(lambda: Path(f"{gate}.started").exists())
    clock.advance(600)  # the command runs to create_timeout, beyond the grace
    gate.touch()
    with pytest.raises(WorkerError, match="could not start"):
        await creation
    paused.fake.update(create_gate=None, fail_create=False)
    clock.advance(GRACE - 1)  # past created_at + grace, not past the command's end + grace
    young = await paused.environments.reconcile_creation("env-1")
    assert young.action == "inconclusive"
    assert "ended less than the creation grace" in young.message
    assert paused.fake.calls("sandbox", "list") == []
    clock.advance(1)
    assert (await paused.environments.reconcile_creation("env-1")).action == "inconclusive"
    clock.advance(RECHECK)
    assert (await paused.environments.reconcile_creation("env-1")).action == "rolled_back"


async def test_a_command_end_not_recorded_waits_for_a_running_worker(paused: Setup) -> None:
    await lost(paused)
    info = paused.environments.get("env-1")
    # As a worker that stopped while the command ran leaves it.
    with sqlite3.connect(paused.state_dir / "environments.sqlite3") as db:
        db.execute("DELETE FROM creation_commands")
    paused.fake_clock().advance(3600)
    refused = await paused.environments.reconcile_creation("env-1")
    assert refused.action == "inconclusive"
    assert "the end of its create command is not recorded" in refused.message
    assert paused.fake.calls("sandbox", "list") == []
    # A running worker counts it as ended when it started serving: the stopped worker's
    # commands ended with it.
    paused.environments.serving_since = paused.fake_clock().now()
    young = await paused.environments.reconcile_creation("env-1")
    assert "ended less than the creation grace" in young.message
    paused.fake_clock().advance(GRACE)
    assert (await paused.environments.reconcile_creation("env-1")).action == "inconclusive"
    assert paused.environments.records.observations(info) != ()


class SteppedClock(FakeClock):
    """A fake clock whose wall time can also jump without its monotonic time."""

    def __init__(self, start: datetime) -> None:
        super().__init__(start)
        self.offset = timedelta()

    def now(self) -> datetime:
        return super().now() + self.offset


async def test_a_wall_clock_step_does_not_shorten_the_recheck(tmp_path: Path) -> None:
    clock = SteppedClock(datetime.now(UTC))
    setup = Setup(tmp_path, clock=clock)
    await lost(setup)
    clock.advance(GRACE + 1)
    assert (await setup.environments.reconcile_creation("env-1")).action == "inconclusive"
    clock.offset += timedelta(seconds=2 * RECHECK)  # the wall clock steps forward
    stepped = await setup.environments.reconcile_creation("env-1")
    assert stepped.action == "inconclusive"
    assert stepped.retry_at is not None
    assert stepped.retry_at >= clock.now() + timedelta(seconds=RECHECK - 1)
    clock.advance(RECHECK)
    assert (await setup.environments.reconcile_creation("env-1")).action == "rolled_back"


async def test_a_slow_first_listing_does_not_make_the_due_read_early(
    paused: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first listing takes 5 s, the second none. A read made when the first said it
    was due confirms: each read takes its wall and monotonic times together."""
    await lost(paused)
    clock = paused.fake_clock()
    clock.advance(GRACE + 1)
    cli = paused.environments.cli
    listing = cli.sandboxes
    delays = [5.0]

    async def sandboxes() -> tuple[list[dict[str, object]], bool]:
        if delays:
            clock.advance(delays.pop())
        return await listing()

    monkeypatch.setattr(cli, "sandboxes", sandboxes)
    first = await paused.environments.reconcile_creation("env-1")
    assert first.action == "inconclusive"
    assert first.retry_at is not None
    clock.advance((first.retry_at - clock.now()).total_seconds())
    assert (await paused.environments.reconcile_creation("env-1")).action == "rolled_back"


async def test_offline_deletion_hooks_run_when_the_worker_starts(paused: Setup) -> None:
    await lost(paused)
    await lost(paused, "env-2")
    original = paused.environments.get("env-1")
    paused.environments.hooks_deferred = True  # as the offline command sets it
    paused.fake_clock().advance(GRACE + 1)
    for environment_id in ("env-1", "env-2"):
        await paused.environments.reconcile_creation(environment_id)
    paused.fake_clock().advance(RECHECK)
    for environment_id in ("env-1", "env-2"):
        assert (await paused.environments.reconcile_creation(environment_id)).action == (
            "rolled_back"
        )
    records = paused.environments.records
    assert {entry[0] for entry in records.hooks_pending()} == {"env-1", "env-2"}
    # env-2 is created again before the worker starts: its reuse ran the hooks.
    paused.environments.hooks_deferred = False
    await paused.environments.create(paused.request("env-2"))
    told: dict[str, list[str]] = {"deleted": [], "confirmed": [], "required": []}

    def hook(kind: str) -> Callable[[str], Awaitable[None]]:
        async def tell(environment_id: str) -> None:
            told[kind].append(environment_id)

        return tell

    paused.environments.deleted.append(hook("deleted"))
    paused.environments.confirmed_deleted.append(hook("confirmed"))
    paused.environments.required_deleted.append(hook("required"))
    assert await paused.environments.run_pending_hooks() == ["env-1"]
    assert told == {"deleted": ["env-1"], "confirmed": ["env-1"], "required": ["env-1"]}
    assert records.hooks_pending() == []
    assert await paused.environments.run_pending_hooks() == []
    assert records.reconciliation("env-1") is not None
    assert paused.environments.get("env-1").sandbox == original.sandbox


def test_the_command_defers_its_deletion_hooks(tmp_path: Path) -> None:
    setup = Setup(tmp_path)
    lost_long_ago(setup)
    settings = str(settings_file(setup, recheck=1))
    assert main(["environments", "reconcile", "--settings", settings, "env-1"]) == 0
    assert [entry[0] for entry in setup.environments.records.hooks_pending()] == ["env-1"]


def test_inherited_openshell_variables_do_not_reach_the_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = Setup(tmp_path)
    monkeypatch.setenv("OPENSHELL_GATEWAY", "another-gateway")
    monkeypatch.setenv("OPENSHELL_WORKSPACE", "another-workspace")
    settings = setup.settings.model_copy(update={"env": {"OPENSHELL_LOCAL_TLS_DIR": "/tls"}})
    env = OpenShellBackend(settings, setup.state_dir).cli_env()
    assert "OPENSHELL_GATEWAY" not in env
    assert "OPENSHELL_WORKSPACE" not in env
    assert env["OPENSHELL_LOCAL_TLS_DIR"] == "/tls"
    assert env["PATH"] == os.environ["PATH"]


def test_the_cli_inherits_no_ssh_agent_or_x_display(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = Setup(tmp_path)
    for name in ("SSH_AUTH_SOCK", "DISPLAY", "XAUTHORITY"):
        monkeypatch.setenv(name, f"/worker/{name.lower()}")
    env = OpenShellBackend(setup.settings, setup.state_dir).cli_env()
    assert not {"SSH_AUTH_SOCK", "DISPLAY", "XAUTHORITY"} & set(env)
    assert env["PATH"] == os.environ["PATH"]


async def test_creations_carry_no_label_by_default(paused: Setup) -> None:
    await paused.environments.create(paused.request())
    [create] = paused.fake.calls("sandbox", "create")
    assert "--label" not in create
    # Nor does reconciliation look for one: a labelled stranger does not block.
    await lost(paused, "env-2")
    stranger = {"id": "x", "name": "ss-other", "labels": {ENVIRONMENT_LABEL: "env-2"}}
    paused.fake.update(extra_listed=[stranger])
    paused.fake_clock().advance(GRACE + 1)
    await paused.environments.reconcile_creation("env-2")
    paused.fake_clock().advance(RECHECK)
    assert (await paused.environments.reconcile_creation("env-2")).action == "rolled_back"


async def test_creations_carry_the_environment_label(paused: Setup) -> None:
    label(paused)
    await paused.environments.create(paused.request())
    long = "e" * 64
    await paused.environments.create(paused.request(long))
    first, second = paused.fake.calls("sandbox", "create")
    assert f"{ENVIRONMENT_LABEL}=env-1" in first
    assert "--label" not in second  # no valid Kubernetes label value


async def test_a_common_label_value_or_an_owned_sandbox_does_not_block(paused: Setup) -> None:
    label(paused)
    other, _ = await paused.environments.create(paused.request("env-other"))
    await lost(paused)
    paused.fake.update(
        extra_listed=[
            {"id": "a", "name": "ss-app", "labels": {"app": "env-1", "team": "env-1"}},
            {"id": "b", "name": "ss-meta", "metadata": {"name": "env-1"}},
        ]
    )
    # A sandbox of the worker's own carrying the label (as a job sandbox might).
    state = paused.fake.read()
    state["sandboxes"][other.sandbox]["labels"] = {ENVIRONMENT_LABEL: "env-1"}
    paused.fake.write(state)
    paused.fake_clock().advance(GRACE + 1)
    assert (await paused.environments.reconcile_creation("env-1")).action == "inconclusive"
    paused.fake_clock().advance(RECHECK)
    assert (await paused.environments.reconcile_creation("env-1")).action == "rolled_back"


async def test_a_listing_of_many_pages_is_read_through(paused: Setup) -> None:
    await lost(paused)
    many = [{"id": f"id-{n}", "name": f"ss-{n:016x}"} for n in range(250)]
    paused.fake.update(extra_listed=many)
    paused.fake_clock().advance(GRACE + 1)
    assert (await paused.environments.reconcile_creation("env-1")).action == "inconclusive"
    pages = paused.fake.calls("sandbox", "list")
    assert len(pages) == 3
    assert pages[1][2:6] == ["--page-size", "100", "--page-token", "100"]
    [seen] = paused.environments.records.observations(paused.environments.get("env-1"))
    assert seen.listed == 250
    paused.fake_clock().advance(RECHECK)
    assert (await paused.environments.reconcile_creation("env-1")).action == "rolled_back"
