# SPDX-License-Identifier: MIT
# ruff: noqa: F811 - the fixtures shared with test_checkpoint_jobs are parameters here
"""Restoring a kept checkpoint into a fresh environment, offline against the fake store
the checkpoint tests use: the tree digest, the plan that creates and holds the target, the
restore Job's writing, the worker's verification, retries, discards and refusals; who asked
in every record; and the upload bucket's expiry."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest

from sandbox_science.contracts import (
    TERMINAL_STATES,
    EnvironmentInfo,
    EnvironmentRequest,
    EnvironmentState,
    ErrorInfo,
    ErrorKind,
    Execution,
    ExecutionContext,
    ExecutionState,
    Location,
    Result,
)
from sandbox_science.contracts.workspace_checkpoint import RestorePlan
from sandbox_science.worker import checkpoint_jobs_cli, checkpoint_remote, checkpoint_restore
from sandbox_science.worker.checkpoint_capture import capture_upload
from sandbox_science.worker.checkpoint_jobs import inventory, verify
from sandbox_science.worker.checkpoint_records import (
    CheckpointRecords,
    HeldError,
    RecordError,
    begin_start,
)
from sandbox_science.worker.checkpoint_tree import describe, tree_index
from sandbox_science.worker.cli import main
from sandbox_science.worker.environments import EnvironmentRecords
from sandbox_science.worker.settings import Settings

from .test_checkpoint_jobs import (  # noqa: F401 - fixtures
    KEPT,
    UPLOAD,
    Garage,
    garage,
    planned,
    retained,
    save_environment,
    stopped,
    workspace,
)

TARGET = "e-restored"
TARGET_SANDBOX = "ss-restore-target"


def private(root: Path) -> Path:
    """The workspace as OpenShell 0.1.13 and later make it: a directory of its claim that
    only the sandbox's user may enter, with no sentinel."""
    (root / ".openshell-initialized").unlink()
    root.chmod(0o700)
    return root


def kept_checkpoint(
    tmp_path: Path, settings: Settings, *, subdirectory: bool = False
) -> tuple[str, Path]:
    """A kept checkpoint of a workspace with nested modes, a hardlink and a symlink."""
    plan = planned(settings)
    root = workspace(tmp_path / "source")
    if subdirectory:
        private(root)
    (root / "research" / "private").mkdir(mode=0o750)
    (root / "research" / "private" / "key.txt").write_text("test-only data")
    (root / "research" / "private" / "key.txt").chmod(0o600)
    os.link(root / "research" / "notes", root / "research" / "notes-again")
    (root / "research" / "empty").write_bytes(b"")
    (root / "research" / "tool").write_text("#!/bin/sh\n")
    (root / "research" / "tool").chmod(0o4755)  # set-user-ID is never restored
    (root / ".sandbox-science-prefix").mkdir()
    (root / ".sandbox-science-prefix" / ".sandbox-science-prefix-id").write_text("prefix-test")
    identity, _, _ = capture_upload(
        root, plan.source, UPLOAD, plan.capture, subdirectory=subdirectory
    )
    verify(settings, plan.checkpoint_id, identity, UPLOAD, "upload", "test-operator")
    checkpoint_remote.promote(UPLOAD, KEPT, identity)
    verify(settings, plan.checkpoint_id, identity, KEPT, "kept", "test-operator")
    return identity, root


def seeded(root: Path) -> Path:
    """A fresh workspace as OpenShell seeds it: the image's home and its sentinel."""
    root.mkdir()
    (root / ".openshell-initialized").write_bytes(b"initialized\n")
    (root / ".sandbox-science-prefix").mkdir()
    (root / ".sandbox-science-prefix" / "layer.txt").write_text("from the image")
    locked = root / "image-docs"
    locked.mkdir()
    (locked / "readme").write_text("seeded")
    locked.chmod(0o555)
    return root


class Created:
    """The worker's environment creation, as the local API would do it."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.requests: list[EnvironmentRequest] = []

    def __call__(self, settings: Settings, request: EnvironmentRequest) -> EnvironmentInfo:
        self.requests.append(request)
        save_environment(settings, request.environment_id, TARGET_SANDBOX, EnvironmentState.READY)
        records = EnvironmentRecords(settings.state_dir / "environments.sqlite3")
        try:
            info = records.get(request.environment_id)
        finally:
            records.close()
        assert info is not None
        return info


def suspended(settings: Settings, environment_id: str) -> bool:
    save_environment(settings, environment_id, TARGET_SANDBOX, EnvironmentState.STOPPED)
    return True


def restore_plan(settings: Settings, manifest: str, **options: Any) -> RestorePlan:
    return checkpoint_restore.plan(
        settings,
        manifest,
        options.pop("target", TARGET),
        KEPT,
        "test-operator",
        create=options.pop("create", None) or Created(settings),
        suspend=options.pop("suspend", suspended),
        **options,
    )


def attempted(settings: Settings, restore_id: str, actor: str) -> str:
    """A new attempt, with its Job journaled as the operator's command does."""
    nonce = checkpoint_restore.attempt(settings, restore_id, actor)
    checkpoint_restore.record(
        settings, restore_id, "job", actor, {"job": "research-restore-t", "attempt": nonce}
    )
    return nonce


def blocked(settings: Settings, environment: str = TARGET) -> bool:
    try:
        begin_start(settings.state_dir, environment, datetime.now(UTC), TARGET_SANDBOX)
    except HeldError:
        return True
    return False


# The tree digest


def test_the_archive_and_the_disk_give_one_tree_digest(tmp_path, garage, retained, stopped):
    identity, root = kept_checkpoint(tmp_path, retained)
    source = checkpoint_jobs_source(retained, identity)
    with tree_index() as tree:
        checkpoint_remote.verify(KEPT, identity, source, tree=tree)
        expected = tree.digest()
    assert describe(root) == expected
    # Any difference in bytes, mode, an extra entry or a broken hardlink shows.
    mode = (root / "research" / "empty").stat().st_mode & 0o7777
    (root / "research" / "empty").chmod(0o640 if mode != 0o640 else 0o600)
    assert describe(root) != expected
    (root / "research" / "empty").chmod(mode)
    assert describe(root) == expected
    (root / "stray").write_text("x")
    assert describe(root) != expected
    assert describe(root, exclude=frozenset({"stray"})) == expected
    (root / "research" / "notes-again").unlink()
    (root / "research" / "notes-again").write_text("retained result")
    assert describe(root, exclude=frozenset({"stray"})) != expected


def checkpoint_jobs_source(settings: Settings, manifest: str) -> Any:
    records = CheckpointRecords(settings.state_dir)
    try:
        return records.receipt(manifest).source
    finally:
        records.close()


# The whole restore


def test_a_kept_checkpoint_is_restored_into_a_fresh_held_environment(
    tmp_path, garage, retained, stopped
):
    identity, original = kept_checkpoint(tmp_path, retained)
    create = Created(retained)
    plan = restore_plan(retained, identity, create=create)
    assert create.requests[0].project_id == "p"
    assert create.requests[0].policy == plan.source.policy
    assert plan.target.environment_id == TARGET
    assert plan.target.prefix_identity is None
    assert blocked(retained)  # held from the plan on, with no expiry
    # A checkpoint of the target meanwhile is refused.
    with pytest.raises(RecordError, match="not verified"):
        CheckpointRecords(retained.state_dir).place(
            planned_like(retained, TARGET), datetime.now(UTC), "op"
        )
    volume = seeded(tmp_path / "target")
    nonce = attempted(retained, plan.restore_id, "test-operator")
    tree, receipt = checkpoint_restore.write(volume, plan, KEPT)
    assert receipt is not None
    assert receipt.members > 5
    assert describe(volume) == describe(original) == tree == plan.tree_sha256
    assert (volume / "research" / "tool").stat().st_mode & 0o7777 == 0o755
    assert not (volume / checkpoint_restore.MARKER).exists()
    assert not (volume / "image-docs").exists()  # the seed is gone
    checkpoint_restore.verify(retained, plan.restore_id, nonce, tree, "test-operator")
    assert not blocked(retained)
    found = inventory(retained)
    assert [(r.restore_id, r.state) for r in found.restores] == [(plan.restore_id, "restored")]
    records = CheckpointRecords(retained.state_dir)
    try:
        journal = [(o.kind, o.phase, o.actor) for o in records.operations()]
    finally:
        records.close()
    assert journal == [
        ("restore", "intent", "test-operator"),
        ("restore", "attempt", "test-operator"),
        ("restore", "job", "test-operator"),
        ("restore", "verified", "test-operator"),
    ]


def planned_like(settings: Settings, environment: str) -> Any:
    """A checkpoint plan of another environment, for the hold records alone."""
    plan = planned_source(settings)
    return plan.model_copy(
        update={
            "checkpoint_id": "ckpt-" + "f" * 24,
            "source": plan.source.model_copy(
                update={"environment_id": environment, "sandbox": TARGET_SANDBOX}
            ),
        }
    )


def planned_source(settings: Settings) -> Any:
    records = CheckpointRecords(settings.state_dir)
    try:
        row = records.db.execute("SELECT checkpoint_id FROM holds LIMIT 1").fetchone()
        return records.hold(str(row[0])).plan
    finally:
        records.close()


def test_a_wrong_tree_fails_keeps_the_target_held_and_a_retry_finishes(
    tmp_path, garage, retained, stopped
):
    identity, original = kept_checkpoint(tmp_path, retained)
    plan = restore_plan(retained, identity)
    nonce = attempted(retained, plan.restore_id, "op")
    with pytest.raises(RecordError, match="differs"):
        checkpoint_restore.verify(retained, plan.restore_id, nonce, "0" * 64, "op")
    assert blocked(retained)
    # The failure voided the attempt: even the right tree is not accepted under it.
    with pytest.raises(RecordError, match="current Job attempt"):
        checkpoint_restore.verify(retained, plan.restore_id, nonce, plan.tree_sha256, "op")
    # A partial tree from an interrupted Job: the marker lets the retry empty it again.
    volume = seeded(tmp_path / "target")
    garage.unavailable.add(sorted(garage.keys(KEPT.bucket, "chunks"))[2])
    with pytest.raises(OSError, match="request failed"):
        checkpoint_restore.write(volume, plan, KEPT)
    assert (volume / checkpoint_restore.MARKER).read_text().strip() == plan.restore_id
    garage.unavailable.clear()
    again = checkpoint_restore.resume(retained, plan.restore_id, "op")
    assert again == plan
    first = attempted(retained, plan.restore_id, "op")
    tree, _ = checkpoint_restore.write(volume, again, KEPT)
    assert tree == describe(original)
    # A later attempt supersedes an earlier one's report.
    latest = attempted(retained, plan.restore_id, "op")
    with pytest.raises(RecordError, match="current Job attempt"):
        checkpoint_restore.verify(retained, plan.restore_id, first, tree, "op")
    # The volume is complete and its prefix has an identity: the retry only reports it.
    reported, receipt = checkpoint_restore.write(volume, again, KEPT)
    assert (reported, receipt) == (plan.tree_sha256, None)
    checkpoint_restore.verify(retained, plan.restore_id, latest, reported, "op")
    assert not blocked(retained)
    with pytest.raises(RecordError, match="restored"):
        checkpoint_restore.resume(retained, plan.restore_id, "op")


def test_a_resume_rechecks_that_the_target_is_still_fresh_and_stopped(
    tmp_path, garage, retained, stopped
):
    identity, _ = kept_checkpoint(tmp_path, retained)
    plan = restore_plan(retained, identity)
    stopped[:] = ["Running"]
    with pytest.raises(ValueError, match="not confirmed Stopped"):
        checkpoint_restore.resume(retained, plan.restore_id, "op")
    stopped[:] = ["Stopped"]
    db = sqlite3.connect(retained.state_dir / "worker.sqlite3")
    db.execute("INSERT INTO executions VALUES ('x1','op1','d',?,'s',1,'{}','legacy')", (TARGET,))
    db.commit()
    db.close()
    with pytest.raises(RecordError, match="something ran"):
        checkpoint_restore.resume(retained, plan.restore_id, "op")


def recorded(settings: Settings, execution: Execution) -> None:
    """An execution as the worker's store records it."""
    db = sqlite3.connect(settings.state_dir / "worker.sqlite3")
    db.execute(
        "INSERT INTO executions VALUES (?,?,'d',?,'s',?,?,'legacy')",
        (
            execution.execution_id,
            execution.operation_id,
            execution.context.environment_id,
            int(execution.state in TERMINAL_STATES),
            execution.model_dump_json(),
        ),
    )
    db.commit()
    db.close()


def execution(number: int, state: ExecutionState, **fields: Any) -> Execution:
    return Execution(
        execution_id=f"exe-{number}",
        attempt_id=f"att-{number}",
        operation_id=f"op-{number}",
        kind="shell",
        context=ExecutionContext(project_id="p", session_id="s", environment_id=TARGET),
        state=state,
        submitted_at=datetime.now(UTC),
        **fields,
    )


def test_a_request_the_held_target_refused_never_counts_as_having_run(
    tmp_path, garage, retained, stopped
):
    """The drill's own check that the held target refuses to start must not block
    ``--resume``: such a request ends failed without ever reaching an executor."""
    identity, _ = kept_checkpoint(tmp_path, retained)
    plan = restore_plan(retained, identity)
    refused = Result(
        error=ErrorInfo(
            kind=ErrorKind.UNAVAILABLE,
            message=f"environment {TARGET} is held stopped while a workspace checkpoint is"
            " restored into it; try again after that",
        )
    )
    recorded(
        retained, execution(1, ExecutionState.FAILED, ended_at=datetime.now(UTC), result=refused)
    )
    recorded(retained, execution(2, ExecutionState.CANCELLED, ended_at=datetime.now(UTC)))
    assert checkpoint_restore.resume(retained, plan.restore_id, "op") == plan
    nonce = attempted(retained, plan.restore_id, "op")
    checkpoint_restore.verify(retained, plan.restore_id, nonce, plan.tree_sha256, "op")
    assert not blocked(retained)


@pytest.mark.parametrize(
    "fields",
    [
        {"state": ExecutionState.QUEUED},  # still under way: it may yet reach its executor
        {"state": ExecutionState.SUCCEEDED, "started_at": datetime.now(UTC)},
        {"state": ExecutionState.FAILED, "started_at": datetime.now(UTC)},
        {  # reached an executor, ended before it reported running
            "state": ExecutionState.FAILED,
            "location": Location(pool_id="pool", backend="openshell", hostname="h"),
        },
        {"state": ExecutionState.LOST},
    ],
)
def test_an_execution_that_may_have_run_blocks_the_resume(
    tmp_path, garage, retained, stopped, fields
):
    identity, _ = kept_checkpoint(tmp_path, retained)
    plan = restore_plan(retained, identity)
    recorded(retained, execution(1, **fields))
    with pytest.raises(RecordError, match="something ran"):
        checkpoint_restore.resume(retained, plan.restore_id, "op")


def test_the_job_refuses_a_volume_that_is_not_a_fresh_seed(tmp_path, garage, retained, stopped):
    identity, _ = kept_checkpoint(tmp_path, retained)
    plan = restore_plan(retained, identity)
    used = seeded(tmp_path / "used")
    (used / ".sandbox-science-prefix" / ".sandbox-science-prefix-id").write_text("prefix-x")
    with pytest.raises(ValueError, match="not a fresh workspace"):
        checkpoint_restore.write(used, plan, KEPT)
    assert (used / "image-docs" / "readme").exists()  # nothing was removed
    other = seeded(tmp_path / "other")
    (other / checkpoint_restore.MARKER).write_text("rst-" + "0" * 24 + "\n")
    with pytest.raises(ValueError, match="another restore"):
        checkpoint_restore.write(other, plan, KEPT)
    bare = tmp_path / "bare"
    bare.mkdir()
    with pytest.raises(ValueError, match="not an initialized workspace"):
        checkpoint_restore.write(bare, plan, KEPT)


@pytest.mark.parametrize("nested", [False, True])
def test_a_directory_of_a_claim_takes_a_checkpoint_of_either_layout(
    tmp_path, garage, retained, stopped, nested
):
    """The sentinel of a sandbox made by OpenShell 0.1.12 comes back as a file like any
    other."""
    identity, original = kept_checkpoint(tmp_path, retained, subdirectory=nested)
    plan = restore_plan(retained, identity)
    volume = private(seeded(tmp_path / "target"))
    with pytest.raises(ValueError, match="not an initialized workspace"):
        checkpoint_restore.write(volume, plan, KEPT)  # not told that it is a directory
    assert (volume / "image-docs").exists()  # nothing was removed
    tree, _ = checkpoint_restore.write(volume, plan, KEPT, subdirectory=True)
    assert tree == describe(volume) == describe(original) == plan.tree_sha256
    assert (volume / ".openshell-initialized").exists() is not nested
    assert stat.S_IMODE(volume.stat().st_mode) == 0o700


def test_a_claims_root_takes_no_checkpoint_without_openshells_sentinel(
    tmp_path, garage, retained, stopped
):
    """OpenShell 0.1.12 would copy the image's files over the restored ones at the next
    start, and fail: the restore fails first, and its target never starts."""
    identity, _ = kept_checkpoint(tmp_path, retained, subdirectory=True)
    plan = restore_plan(retained, identity)
    with pytest.raises(FileNotFoundError, match="openshell-initialized"):
        checkpoint_restore.write(seeded(tmp_path / "target"), plan, KEPT)
    assert blocked(retained)


def test_a_restore_needs_a_kept_checkpoint_intact_in_the_kept_bucket(
    tmp_path, garage, retained, stopped
):
    identity, _ = kept_checkpoint(tmp_path, retained)
    create = Created(retained)
    with pytest.raises(RecordError, match="no checkpoint"):
        restore_plan(retained, "a" * 64, create=create)
    chunk = next(k for b, k in garage.objects if b == KEPT.bucket and "/chunks/" in k)
    good = garage.objects[(KEPT.bucket, chunk)]
    garage.objects[(KEPT.bucket, chunk)] = b"x" * len(good)
    with pytest.raises(ValueError, match="differ"):
        restore_plan(retained, identity, create=create)
    assert create.requests == []  # refused before anything was created
    garage.objects[(KEPT.bucket, chunk)] = good
    records = CheckpointRecords(retained.state_dir)
    records.forget(identity, datetime.now(UTC), "op", volume_gone=True)
    records.close()
    with pytest.raises(RecordError, match="deleting, not kept"):
        restore_plan(retained, identity, create=create)


@pytest.mark.parametrize("state", [EnvironmentState.READY, EnvironmentState.STOPPED])
def test_a_restore_never_goes_into_an_existing_environment(
    tmp_path, garage, retained, stopped, state
):
    identity, _ = kept_checkpoint(tmp_path, retained)
    save_environment(retained, TARGET, "ss-someone-else", state)
    create = Created(retained)
    with pytest.raises(RecordError, match="exists"):
        restore_plan(retained, identity, create=create)
    with pytest.raises(RecordError, match="exists"):
        restore_plan(retained, identity, create=create, target="e")  # the source itself
    assert create.requests == []


def test_a_deleted_environment_is_created_again_for_its_restore(
    tmp_path, garage, retained, stopped
):
    """The environment a session names, lost with its volume, comes back under its ID."""
    identity, _ = kept_checkpoint(tmp_path, retained)
    save_environment(retained, "e", "ss-checkpoint-test", EnvironmentState.DELETED)
    plan = checkpoint_restore.plan(
        retained, identity, "e", KEPT, "op", create=Created(retained), suspend=suspended
    )
    assert plan.target.environment_id == plan.source.environment_id == "e"
    assert plan.target.sandbox == TARGET_SANDBOX != plan.source.sandbox


def test_a_plan_that_finds_something_ran_is_cancelled_and_holds_nothing(
    tmp_path, garage, retained, stopped
):
    identity, _ = kept_checkpoint(tmp_path, retained)

    created = Created(retained)

    def ran(settings: Settings, request: EnvironmentRequest) -> EnvironmentInfo:
        """Someone used the new environment before the plan held it."""
        info = created(settings, request)
        db = sqlite3.connect(settings.state_dir / "worker.sqlite3")
        db.execute(
            "INSERT INTO executions VALUES ('x1','op1','d',?,'s',1,'{}','legacy')",
            (request.environment_id,),
        )
        db.commit()
        db.close()
        return info

    with pytest.raises(RecordError, match="something ran"):
        restore_plan(retained, identity, create=ran)
    assert not blocked(retained)
    assert [r.state for r in inventory(retained).restores] == ["cancelled"]


def test_a_discarded_restore_deletes_its_target_and_holds_it_no_more(
    tmp_path, garage, retained, stopped
):
    from sandbox_science.worker.checkpoint_records import restore_refusing_deletion

    identity, _ = kept_checkpoint(tmp_path, retained)
    plan = restore_plan(retained, identity)
    assert restore_refusing_deletion(retained.state_dir, TARGET, TARGET_SANDBOX) == plan.restore_id
    deleted: list[str] = []

    def delete(settings: Settings, environment_id: str) -> None:
        # The discard marks the restore first, so the deletion guard lets it through,
        # while the sandbox stays held.
        assert restore_refusing_deletion(settings.state_dir, environment_id, TARGET_SANDBOX) is None
        assert blocked(settings)
        deleted.append(environment_id)

    assert checkpoint_restore.discard(retained, plan.restore_id, "op", "bad volume", delete=delete)
    assert deleted == [TARGET]
    assert not blocked(retained)
    with pytest.raises(RecordError, match="cancelled"):
        checkpoint_restore.verify(retained, plan.restore_id, "0" * 32, "0" * 64, "op")
    records = CheckpointRecords(retained.state_dir)
    try:
        assert [o.phase for o in records.operations()][-2:] == ["discarding", "cancelled"]
        assert records.operations()[-1].detail == {"reason": "bad volume", "deleted": True}
    finally:
        records.close()


def test_a_discard_never_deletes_an_environment_the_restore_no_longer_owns(
    tmp_path, garage, retained, stopped
):
    """The target was deleted and created again with another sandbox: the stale restore
    only ends, and no longer blocks the ID."""
    identity, _ = kept_checkpoint(tmp_path, retained)
    plan = restore_plan(retained, identity)
    save_environment(retained, TARGET, "ss-a-later-sandbox", EnvironmentState.READY)

    def delete(_settings: Settings, _environment_id: str) -> None:
        raise AssertionError("not the restore's environment")

    assert not checkpoint_restore.discard(retained, plan.restore_id, "op", "stale", delete=delete)
    assert [r.state for r in inventory(retained).restores] == ["cancelled"]
    save_environment(retained, TARGET, "ss-a-later-sandbox", EnvironmentState.DELETED)
    assert restore_plan(retained, identity).restore_id != plan.restore_id  # the ID is free


def test_a_held_restore_target_holds_only_its_own_sandbox(tmp_path, garage, retained, stopped):
    identity, _ = kept_checkpoint(tmp_path, retained)
    restore_plan(retained, identity)
    assert blocked(retained)
    begin_start(retained.state_dir, TARGET, datetime.now(UTC), "ss-a-later-sandbox")
    with pytest.raises(HeldError, match="restored into it"):
        begin_start(retained.state_dir, TARGET, datetime.now(UTC))


# The commands


def test_the_restore_job_command_reads_its_plan_and_storage_from_its_environment(
    tmp_path, garage, retained, stopped, monkeypatch, capsys
):
    identity, original = kept_checkpoint(tmp_path, retained)
    plan = restore_plan(retained, identity)
    log = tmp_path / "termination-log"
    monkeypatch.setattr(checkpoint_jobs_cli, "TERMINATION_LOG", log)
    monkeypatch.setenv(checkpoint_jobs_cli.RESTORE_VARIABLE, plan.model_dump_json())
    monkeypatch.setenv(checkpoint_jobs_cli.STORAGE_VARIABLE, KEPT.model_dump_json())
    volume = seeded(tmp_path / "target")
    assert main(["checkpoint", "restore-write", "--workspace", str(volume)]) == 1
    assert "SS_RESTORE_ATTEMPT" in capsys.readouterr().err
    nonce = attempted(retained, plan.restore_id, "op")
    monkeypatch.setenv(checkpoint_jobs_cli.ATTEMPT_VARIABLE, nonce)
    assert main(["checkpoint", "restore-write", "--workspace", str(volume)]) == 0
    line = capsys.readouterr().out.splitlines()[0]
    tree = line.split()[0].removeprefix("restore_tree=")
    assert tree == describe(original)
    assert log.read_text() == f"restore_tree={tree} restore_attempt={nonce}\n"
    assert f"restore_id={plan.restore_id}" in line


def test_both_jobs_commands_are_told_of_a_directory_of_the_claim(
    tmp_path, garage, retained, stopped, monkeypatch, capsys
):
    plan = planned(retained)
    monkeypatch.setattr(checkpoint_jobs_cli, "TERMINATION_LOG", tmp_path / "termination-log")
    monkeypatch.setenv(checkpoint_jobs_cli.PLAN_VARIABLE, plan.model_dump_json())
    monkeypatch.setenv(checkpoint_jobs_cli.STORAGE_VARIABLE, UPLOAD.model_dump_json())
    original = private(workspace(tmp_path / "source"))
    capture = ["checkpoint", "capture-upload", "--workspace", str(original)]
    assert main(capture) == 1
    assert "openshell-initialized" in capsys.readouterr().err
    assert not garage.objects  # refused before anything was sent
    assert main([*capture, "--subdirectory"]) == 0
    line = capsys.readouterr().out.splitlines()[0]
    identity = line.split()[0].removeprefix("checkpoint_manifest=")
    verify(retained, plan.checkpoint_id, identity, UPLOAD, "upload", "op")
    checkpoint_remote.promote(UPLOAD, KEPT, identity)
    verify(retained, plan.checkpoint_id, identity, KEPT, "kept", "op")
    restore = restore_plan(retained, identity)
    nonce = attempted(retained, restore.restore_id, "op")
    monkeypatch.setenv(checkpoint_jobs_cli.RESTORE_VARIABLE, restore.model_dump_json())
    monkeypatch.setenv(checkpoint_jobs_cli.STORAGE_VARIABLE, KEPT.model_dump_json())
    monkeypatch.setenv(checkpoint_jobs_cli.ATTEMPT_VARIABLE, nonce)
    volume = private(seeded(tmp_path / "target"))
    write = ["checkpoint", "restore-write", "--workspace", str(volume)]
    assert main(write) == 1
    assert "not an initialized workspace" in capsys.readouterr().err
    assert main([*write, "--subdirectory"]) == 0
    assert f"restore_tree={describe(original)} restore_attempt={nonce}" in capsys.readouterr().out


def test_the_restore_commands_name_who_asks(tmp_path, garage, retained, stopped, capsys):
    settings = tmp_path / "worker.toml"
    settings.write_text(
        f'token_file = "{retained.token_file}"\nstate_dir = "{retained.state_dir}"\n'
        "[openshell]\nisolation_tier = 3\n"
    )
    identity, _ = kept_checkpoint(tmp_path, retained)
    plan = restore_plan(retained, identity)
    common = ["--settings", str(settings), "--by", "alice@test-host"]
    assert main(["checkpoint", "restore-plan", "--manifest", identity, *common]) == 1
    assert "names --manifest, --target and --storage" in capsys.readouterr().err
    assert (
        main(
            [
                "checkpoint",
                "restore-record",
                "--restore-id",
                plan.restore_id,
                "--phase",
                "job",
                "--detail",
                json.dumps({"job": "research-restore-x"}),
                *common,
            ]
        )
        == 0
    )
    assert main(["checkpoint", "restore-plan", "--resume", plan.restore_id, *common]) == 0
    assert RestorePlan.model_validate_json(capsys.readouterr().out.splitlines()[-1]) == plan
    assert (
        main(
            [
                "checkpoint",
                "restore-record",
                "--restore-id",
                plan.restore_id,
                "--phase",
                "failed",
                "--detail",
                json.dumps({"error": "job failed"}),
                *common,
            ]
        )
        == 0
    )
    assert blocked(retained)  # a failure keeps the target held
    records = CheckpointRecords(retained.state_dir)
    try:
        rows = [(o.phase, o.actor) for o in records.operations()]
    finally:
        records.close()
    assert rows == [
        ("intent", "test-operator"),
        ("job", "alice@test-host"),
        ("retry", "alice@test-host"),
        ("failed", "alice@test-host"),
    ]


# Who asked, in the hold records


def test_a_released_hold_records_who_released_it(tmp_path, retained, stopped):
    plan = planned(retained)
    records = CheckpointRecords(retained.state_dir)
    try:
        assert records.released_by(plan.checkpoint_id) == (None, None)
        records.release(plan.checkpoint_id, datetime.now(UTC), "not needed", "bob@test-host")
        assert records.released_by(plan.checkpoint_id) == ("bob@test-host", "not needed")
    finally:
        records.close()


def test_records_from_before_the_releasing_actor_gain_its_column(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    db = sqlite3.connect(state / "checkpoints.sqlite3")
    db.execute(
        """CREATE TABLE holds (
    checkpoint_id TEXT PRIMARY KEY, environment_id TEXT NOT NULL, sandbox TEXT NOT NULL,
    plan TEXT NOT NULL, placed_at TEXT NOT NULL, expires_at TEXT NOT NULL,
    placed_by TEXT NOT NULL, released_at TEXT, released_reason TEXT) STRICT"""
    )
    db.commit()
    db.close()
    records = CheckpointRecords(state)
    try:
        columns = [str(r[1]) for r in records.db.execute("PRAGMA table_info(holds)")]
    finally:
        records.close()
    assert columns[-1] == "released_by"


# Upload expiry


def test_upload_expiry_keeps_what_unpromoted_checkpoints_need(
    tmp_path, garage: Garage, retained, stopped, capsys
):
    from sandbox_science.worker.checkpoint_jobs import verify as verify_checkpoint

    identity, _ = kept_checkpoint(tmp_path, retained)  # promoted: its uploads may go
    garage.now = datetime.now(UTC)
    plan = planned(retained)
    root = workspace(tmp_path / "pending")
    (root / "research" / "notes").write_text("pending result")
    pending, _, _ = capture_upload(root, plan.source, UPLOAD, plan.capture)
    verify_checkpoint(retained, plan.checkpoint_id, pending, UPLOAD, "upload", "op")
    records = CheckpointRecords(retained.state_dir)
    try:
        protected = set(records.protected_uploads())
    finally:
        records.close()
    assert pending in protected
    assert identity not in protected
    later = garage.now + timedelta(days=8)
    from sandbox_science.testing import FakeClock

    removed, kept = checkpoint_remote.expire(
        UPLOAD, timedelta(days=7), protected, clock=FakeClock(later)
    )
    assert removed > 0
    left = garage.keys(UPLOAD.bucket, "manifests") | garage.keys(UPLOAD.bucket, "chunks")
    assert left == protected
    assert garage.keys(KEPT.bucket, "manifests") == {identity}  # never the kept bucket
    # Nothing is younger than the cutoff in a second pass at the same time.
    assert checkpoint_remote.expire(
        UPLOAD, timedelta(days=7), protected, clock=FakeClock(later)
    ) == (0, kept)


def test_upload_expiry_waits_while_a_checkpoint_is_under_way(tmp_path, retained, stopped, capsys):
    settings = tmp_path / "worker.toml"
    settings.write_text(
        f'token_file = "{retained.token_file}"\nstate_dir = "{retained.state_dir}"\n'
        "[openshell]\nisolation_tier = 3\n"
    )
    command = [
        "checkpoint",
        "upload-expiry",
        "--phase",
        "intent",
        "--older-than-hours",
        "168",
        "--settings",
        str(settings),
        "--by",
        "carol@test-host",
    ]
    planned(retained)
    assert main(command) == 1
    assert "under way" in capsys.readouterr().err
    records = CheckpointRecords(retained.state_dir)
    try:
        hold = records.holds(datetime.now(UTC))[0]
        records.release(hold.checkpoint_id, datetime.now(UTC), "test", "op")
    finally:
        records.close()
    assert main(command) == 0
    records = CheckpointRecords(retained.state_dir)
    try:
        rows = [(o.kind, o.phase, o.actor, o.detail) for o in records.operations()]
    finally:
        records.close()
    assert rows == [("upload-expiry", "intent", "carol@test-host", {"older_than_hours": 168})]


def test_a_running_new_environment_is_suspended_before_the_restore(
    tmp_path, garage, retained, stopped
):
    identity, _ = kept_checkpoint(tmp_path, retained)
    stopped[:] = ["Running", "Stopped"]
    asked: list[str] = []

    def suspend(settings: Settings, environment_id: str) -> bool:
        asked.append(environment_id)
        return suspended(settings, environment_id)

    restore_plan(retained, identity, suspend=suspend)
    assert asked == [TARGET]
    assert blocked(retained)


def test_the_local_create_and_delete_use_the_workers_own_api(tmp_path, retained):
    import http.server
    import threading

    seen: list[tuple[str, str, bytes]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def respond(self, body: bytes) -> None:
            self.send_response(201 if self.command == "POST" else 200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            length = int(self.headers["Content-Length"])
            seen.append(("POST", self.path, self.rfile.read(length)))
            request = EnvironmentRequest.model_validate_json(seen[-1][2])
            info = EnvironmentInfo(
                environment_id=request.environment_id,
                project_id=request.project_id,
                profile=request.profile,
                image="example.invalid/research@sha256:" + "1" * 64,
                sandbox=TARGET_SANDBOX,
                policy=request.policy,
                state=EnvironmentState.READY,
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
            self.respond(info.model_dump_json().encode())

        def do_DELETE(self) -> None:
            seen.append(("DELETE", self.path, self.headers["Authorization"][:12].encode()))
            self.respond(b"{}")

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        own = retained.model_copy(update={"listen": f"127.0.0.1:{server.server_address[1]}"})
        request = EnvironmentRequest(
            environment_id=TARGET,
            project_id="p",
            profile="crypto-base",
            policy="sha256:" + "2" * 64,
        )
        assert checkpoint_restore.local_create(own, request).sandbox == TARGET_SANDBOX
        checkpoint_restore.local_delete(own, TARGET)
    finally:
        server.shutdown()
        server.server_close()
    assert [(method, path) for method, path, _ in seen] == [
        ("POST", "/v1/environments"),
        ("DELETE", f"/v1/environments/{TARGET}"),
    ]
    assert seen[1][2] == b"Bearer test-"


def test_upload_expiry_command_empties_a_bucket_of_stale_leftovers(
    tmp_path, garage: Garage, retained, stopped, capsys
):
    """A qualification's leftovers: promoted or abandoned uploads, no checkpoint under way."""
    kept_checkpoint(tmp_path, retained)
    plan = planned(retained)  # a capture that never finished: an upload with no record
    capture_upload(workspace(tmp_path / "abandoned"), plan.source, UPLOAD, plan.capture)
    records = CheckpointRecords(retained.state_dir)
    try:
        records.release(plan.checkpoint_id, datetime.now(UTC), "abandoned", "op")
    finally:
        records.close()
    garage.now = datetime.now(UTC) + timedelta(days=30)  # nothing new is written meanwhile
    for key in list(garage.written):
        garage.written[key] = datetime.now(UTC) - timedelta(days=30)
    settings = tmp_path / "worker.toml"
    settings.write_text(
        f'token_file = "{retained.token_file}"\nstate_dir = "{retained.state_dir}"\n'
        "[openshell]\nisolation_tier = 3\n"
    )
    intent = ["checkpoint", "upload-expiry", "--older-than-hours", "168"]
    common = ["--settings", str(settings), "--by", "op"]
    assert main([*intent, "--phase", "intent", *common]) == 0
    protected = tmp_path / "protected.txt"
    protected.write_text(capsys.readouterr().out)
    first, *names = protected.read_text().splitlines()
    assert first.startswith("expiry_intent_at=")
    assert names == []  # every checkpoint was promoted
    storage = tmp_path / "upload.toml"
    storage.write_text(
        "\n".join(f'{key} = "{value}"' for key, value in UPLOAD.model_dump().items()) + "\n"
    )
    storage.chmod(0o600)
    expire = ["checkpoint", "expire-objects", "--storage", str(storage)]
    assert main([*expire, "--older-than-hours", "168", "--protected-file", str(protected)]) == 0
    assert capsys.readouterr().out.startswith("expired=")
    assert not garage.keys(UPLOAD.bucket, "chunks")
    assert not garage.keys(UPLOAD.bucket, "manifests")
    assert garage.keys(KEPT.bucket, "manifests")  # the kept bucket is never touched
    assert main([*intent, "--phase", "done", *common]) == 0


# Review findings (2026-10-31)


def test_the_app_refuses_deleting_an_environment_a_restore_writes_into(
    tmp_path, garage, retained, stopped
):
    import asyncio

    from sandbox_science.worker.app import restore_guard
    from sandbox_science.worker.errors import WorkerError

    identity, _ = kept_checkpoint(tmp_path, retained)
    plan = restore_plan(retained, identity)

    class Known:
        state_dir = retained.state_dir

        def get(self, environment_id: str) -> Any:
            return type("Info", (), {"sandbox": TARGET_SANDBOX})()

    guard = restore_guard(cast(Any, Known()))

    async def check(environment_id: str) -> None:
        await guard(environment_id)

    with pytest.raises(WorkerError, match=f"restore {plan.restore_id}"):
        asyncio.run(check(TARGET))
    asyncio.run(check("e"))  # another environment is not concerned


def test_an_existing_environment_returned_by_create_is_refused(tmp_path, retained):
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)  # the environment already existed
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        own = retained.model_copy(update={"listen": f"127.0.0.1:{server.server_address[1]}"})
        request = EnvironmentRequest(
            environment_id=TARGET,
            project_id="p",
            profile="crypto-base",
            policy="sha256:" + "2" * 64,
        )
        with pytest.raises(RecordError, match="new environment"):
            checkpoint_restore.local_create(own, request)
    finally:
        server.shutdown()
        server.server_close()


def test_a_checkpoint_a_restore_reads_is_neither_forgotten_nor_retired(
    tmp_path, garage, retained, stopped
):
    from sandbox_science.worker.checkpoint_jobs import retire_refusals

    identity, _ = kept_checkpoint(tmp_path, retained)
    plan = restore_plan(retained, identity)
    records = CheckpointRecords(retained.state_dir)
    try:
        with pytest.raises(RecordError, match=f"restore {plan.restore_id} reads"):
            records.forget(identity, datetime.now(UTC), "op", volume_gone=True)
    finally:
        records.close()
    save_environment(retained, "e", "ss-checkpoint-test", EnvironmentState.DELETED)
    found = inventory(retained)
    checkpoint = next(c for c in found.checkpoints if c.manifest_sha256 == identity)
    assert f"restore {plan.restore_id} reads it" in retire_refusals(found, checkpoint, "e")


def test_after_a_restore_recreates_an_id_the_old_sandboxs_checkpoints_are_retirable(
    tmp_path, garage, retained, stopped
):
    from sandbox_science.worker.checkpoint_jobs import retire_refusals

    identity, _ = kept_checkpoint(tmp_path, retained)
    save_environment(retained, "e", "ss-checkpoint-test", EnvironmentState.DELETED)
    plan = checkpoint_restore.plan(
        retained, identity, "e", KEPT, "op", create=Created(retained), suspend=suspended
    )
    found = inventory(retained)
    checkpoint = next(c for c in found.checkpoints if c.manifest_sha256 == identity)
    assert retire_refusals(found, checkpoint, "e") == [f"restore {plan.restore_id} reads it"]
    nonce = attempted(retained, plan.restore_id, "op")
    checkpoint_restore.verify(retained, plan.restore_id, nonce, plan.tree_sha256, "op")
    found = inventory(retained)
    assert [e.state for e in found.environments if e.environment_id == "e"] == ["ready"]
    assert retire_refusals(found, checkpoint, "e") == []  # the old workspace is gone from "e"


def test_a_checkpoint_naming_the_restore_marker_is_refused(tmp_path, garage, retained, stopped):
    plan = planned(retained)
    root = workspace(tmp_path / "source")
    (root / checkpoint_restore.MARKER).write_text("rst-" + "0" * 24)
    identity, _, _ = capture_upload(root, plan.source, UPLOAD, plan.capture)
    verify(retained, plan.checkpoint_id, identity, UPLOAD, "upload", "op")
    checkpoint_remote.promote(UPLOAD, KEPT, identity)
    verify(retained, plan.checkpoint_id, identity, KEPT, "kept", "op")
    create = Created(retained)
    with pytest.raises(RecordError, match="cannot write"):
        restore_plan(retained, identity, create=create)
    assert create.requests == []


def test_the_job_refuses_a_volume_another_user_owns(
    tmp_path, garage, retained, stopped, monkeypatch
):
    identity, _ = kept_checkpoint(tmp_path, retained)
    plan = restore_plan(retained, identity)
    volume = seeded(tmp_path / "target")
    monkeypatch.setattr("os.getuid", lambda: os.stat(volume).st_uid + 1)
    with pytest.raises(ValueError, match="run_as_user"):
        checkpoint_restore.write(volume, plan, KEPT)
    assert (volume / "image-docs").exists()


def root_info(uid: int, gid: int, mode: int) -> os.stat_result:
    """A volume root's ``stat`` as the restore Job sees it."""
    return os.stat_result((stat.S_IFDIR | mode, 2, 1, 3, uid, gid, 4096, 0, 0, 0))


SANDBOX_UID, FS_GROUP = 10001, 10001


@pytest.mark.parametrize(
    ("uid", "gid", "mode"),
    [
        (0, FS_GROUP, 0o2775),  # as Kubernetes' fsGroup makes an ext4 root mkfs made for root
        (0, FS_GROUP, 0o2770),
        (SANDBOX_UID, FS_GROUP, 0o2775),  # the Job's own user
        (SANDBOX_UID, 0, 0o755),  # owned by the Job's user: written as its owner
    ],
)
def test_the_job_accepts_a_root_it_owns_or_writes_through_its_fs_group(uid, gid, mode):
    checkpoint_restore.check_root(root_info(uid, gid, mode), SANDBOX_UID, FS_GROUP)


@pytest.mark.parametrize(
    ("uid", "gid", "mode", "message"),
    [
        (1000, FS_GROUP, 0o2775, "run_as_user"),  # another user
        (0, 0, 0o2775, "run_as_group"),  # root's own group
        (0, 4242, 0o2775, "run_as_group"),  # another fsGroup than the Job's
        (0, FS_GROUP, 0o0775, "set-group-ID"),  # not as the kubelet makes it
        (0, FS_GROUP, 0o2755, "group-writable"),  # no group write
        (0, FS_GROUP, 0o2730, "group-writable"),  # no group read
    ],
)
def test_the_job_refuses_any_other_root(uid, gid, mode, message):
    with pytest.raises(ValueError, match=message):
        checkpoint_restore.check_root(root_info(uid, gid, mode), SANDBOX_UID, FS_GROUP)


def test_a_directory_of_the_claim_belongs_to_the_sandbox_user():
    """The kubelet makes a missing ``subPath`` for root, with the claim's group and mode: a
    claim's root that is like that is accepted, a directory in it is not OpenShell's."""

    def check(uid: int, mode: int) -> None:
        info = root_info(uid, FS_GROUP, mode)
        checkpoint_restore.check_root(info, SANDBOX_UID, FS_GROUP, subdirectory=True)

    check(SANDBOX_UID, 0o700)
    with pytest.raises(ValueError, match="OpenShell did not make it"):
        check(0, 0o2775)
    with pytest.raises(ValueError, match="run_as_user"):
        check(1000, 0o700)


def test_the_job_refuses_a_root_owned_directory_of_a_claim(
    tmp_path, garage, retained, stopped, monkeypatch
):
    """The same case through ``write``, which must tell the check that the workspace is a
    directory of its claim: the target's first start never finished, so its ``sandbox``
    directory is missing and the kubelet makes one, owned by root with the claim's group
    and mode 2775 -- which at a claim's root is just what ``fsGroup`` makes. Taken for a
    claim's root the restore would report success, and OpenShell 0.1.14 would then refuse
    to start the sandbox, whose workspace belongs to UID 0."""
    identity, _ = kept_checkpoint(tmp_path, retained, subdirectory=True)
    plan = restore_plan(retained, identity)
    volume = private(seeded(tmp_path / "target"))
    kubelet = root_info(0, os.getgid(), 0o2775)
    real = os.stat

    def stat_of(path: Any, **options: Any) -> os.stat_result:
        own = isinstance(path, str | os.PathLike) and Path(path) == volume
        return kubelet if own else real(path, **options)

    monkeypatch.setattr(os, "stat", stat_of)
    with pytest.raises(ValueError, match="OpenShell did not make it"):
        checkpoint_restore.write(volume, plan, KEPT, subdirectory=True)
    assert (volume / "image-docs").exists()  # nothing was removed
    assert not (volume / checkpoint_restore.MARKER).exists()


def test_a_root_that_is_no_directory_is_refused():
    info = os.stat_result((stat.S_IFLNK | 0o777, 2, 1, 1, 0, FS_GROUP, 1, 0, 0, 0))
    with pytest.raises(ValueError, match="not a directory"):
        checkpoint_restore.check_root(info, SANDBOX_UID, FS_GROUP)


def modes(root: Path) -> dict[str, int]:
    """Every entry's permission bits below ``root`` (links excepted), by relative path."""
    return {
        str(path.relative_to(root)): stat.S_IMODE(path.lstat().st_mode)
        for path in sorted(root.rglob("*"))
        if not path.is_symlink()
    }


def test_the_root_is_never_changed_and_members_keep_their_modes_exactly(
    tmp_path, garage, retained, stopped
):
    """As on the cluster: the volume's root is set-group-ID with group write (fsGroup), its
    directories set-group-ID too; files have the modes the sandbox gave them. The root
    keeps its mode, so the kubelet's OnRootMismatch finds nothing to change on the next
    start, and every member comes back with its own mode (set-user-ID and set-group-ID on
    files dropped as always)."""
    plan = planned(retained)
    source = workspace(tmp_path / "source")
    source.chmod(0o755)  # a root mode other than the target's: not the checkpoint's to set
    shared = source / "research" / "shared"
    shared.mkdir()
    shared.chmod(0o2775)
    (shared / "private").write_text("600")
    (shared / "private").chmod(0o600)
    (shared / "readable").write_text("644")
    (shared / "readable").chmod(0o644)
    (shared / "group").write_text("664")
    (shared / "group").chmod(0o664)
    (shared / "setgid-tool").write_text("#!/bin/sh\n")
    (shared / "setgid-tool").chmod(0o2755)
    (source / "research").chmod(0o2770)
    identity, _, _ = capture_upload(source, plan.source, UPLOAD, plan.capture)
    verify(retained, plan.checkpoint_id, identity, UPLOAD, "upload", "op")
    checkpoint_remote.promote(UPLOAD, KEPT, identity)
    verify(retained, plan.checkpoint_id, identity, KEPT, "kept", "op")
    restore = restore_plan(retained, identity)
    volume = seeded(tmp_path / "target")
    volume.chmod(0o2775)
    before = volume.stat()
    tree, _ = checkpoint_restore.write(volume, restore, KEPT)
    after = volume.stat()
    assert tree == restore.tree_sha256
    assert stat.S_IMODE(after.st_mode) == stat.S_IMODE(before.st_mode) == 0o2775
    assert (after.st_uid, after.st_gid) == (before.st_uid, before.st_gid)
    wanted = modes(source)
    wanted["research/shared/setgid-tool"] = 0o755
    restored = modes(volume)
    assert restored == wanted
    assert restored["research/shared"] == 0o2775
    assert restored["research/shared/private"] == 0o600


def test_an_open_upload_expiry_keeps_checkpoints_away_until_it_ends(
    tmp_path, garage, retained, stopped
):
    from sandbox_science.testing import FakeClock

    now = datetime.now(UTC)
    records = CheckpointRecords(retained.state_dir)
    try:
        with pytest.raises(RecordError, match="intent is missing"):
            records.upload_expiry("done", now, "op", {})
        records.upload_expiry("intent", now, "op", {"older_than_hours": 168})
        with pytest.raises(RecordError, match="another upload expiry"):
            records.upload_expiry("intent", now, "op", {})
    finally:
        records.close()
    with pytest.raises(RecordError, match="upload expiry is under way"):
        planned(retained)
    # An intent whose end never came stops counting after its lease.
    later = FakeClock(now + timedelta(hours=7))
    assert planned(retained, clock=later).source.environment_id == "e"
    records = CheckpointRecords(retained.state_dir)
    try:
        with pytest.raises(RecordError, match="intent is missing or old"):
            records.upload_expiry("done", later.now(), "op", {})
        held = records.holds(later.now())[0]
        records.release(held.checkpoint_id, later.now(), "test", "op")
        records.upload_expiry("intent", later.now(), "op", {"older_than_hours": 168})
        records.upload_expiry("done", later.now(), "op", {"expired": 3, "kept": 1})
        phases = [(o.phase, o.detail) for o in records.operations()]
    finally:
        records.close()
    assert phases[-1] == ("done", {"expired": 3, "kept": 1})


def test_an_upload_verification_waits_for_an_open_expiry(tmp_path, garage, retained, stopped):
    plan = planned(retained)
    identity, _, _ = capture_upload(workspace(tmp_path / "v"), plan.source, UPLOAD, plan.capture)
    records = CheckpointRecords(retained.state_dir)
    try:
        # As if the intent had been placed between the plan and the verification.
        records._operation(
            records.db, datetime.now(UTC), "op", "upload-expiry", "upload", "intent", {}
        )
    finally:
        records.close()
    with pytest.raises(RecordError, match="upload expiry is under way"):
        verify(retained, plan.checkpoint_id, identity, UPLOAD, "upload", "op")


# Hardening (2026-10-31)


def test_a_report_is_verified_only_once_its_attempts_job_is_journaled(
    tmp_path, garage, retained, stopped
):
    identity, _ = kept_checkpoint(tmp_path, retained)
    plan = restore_plan(retained, identity)
    nonce = checkpoint_restore.attempt(retained, plan.restore_id, "op")
    with pytest.raises(RecordError, match="no journaled Job"):
        checkpoint_restore.verify(retained, plan.restore_id, nonce, plan.tree_sha256, "op")
    assert blocked(retained)
    checkpoint_restore.record(retained, plan.restore_id, "job", "op", {"attempt": "0" * 32})
    with pytest.raises(RecordError, match="no journaled Job"):  # another attempt's Job
        checkpoint_restore.verify(retained, plan.restore_id, nonce, plan.tree_sha256, "op")
    checkpoint_restore.record(retained, plan.restore_id, "job", "op", {"attempt": nonce})
    checkpoint_restore.verify(retained, plan.restore_id, nonce, plan.tree_sha256, "op")


def test_a_lost_and_found_another_user_owns_is_left_out_listed_and_kept(
    tmp_path, garage, retained, stopped, monkeypatch
):
    """ext4 makes a root-owned lost+found at a volume's root, which the Jobs' user can
    neither read nor remove: here, any directory of that name not owned by the process."""
    plan = planned(retained)
    root = workspace(tmp_path / "source")
    (root / "lost+found").mkdir()
    (root / "lost+found" / "#1234").write_text("fsck's")
    me = os.geteuid()
    monkeypatch.setattr("os.geteuid", lambda: me + 1)  # every directory is now "another's"
    identity, receipt, _ = capture_upload(root, plan.source, UPLOAD, plan.capture)
    assert [(e.path, e.kind) for e in receipt.skipped] == [("lost+found", "other")]
    verify(retained, plan.checkpoint_id, identity, UPLOAD, "upload", "op")
    checkpoint_remote.promote(UPLOAD, KEPT, identity)
    verify(retained, plan.checkpoint_id, identity, KEPT, "kept", "op")
    restore = restore_plan(retained, identity)
    volume = seeded(tmp_path / "target")
    (volume / "lost+found").mkdir()
    (volume / "lost+found" / "#5678").write_text("the target's own")
    tree, _ = checkpoint_restore.write(volume, restore, KEPT)
    assert tree == restore.tree_sha256 == describe(root)
    assert (volume / "lost+found" / "#5678").exists()  # kept, never emptied
    # Owned by the Jobs' user, it is the workspace's own and goes like any other entry.
    monkeypatch.setattr("os.geteuid", lambda: me)
    assert describe(root) != tree


def test_expiry_stops_at_the_end_of_its_intents_lease(
    tmp_path, garage: Garage, retained, stopped, capsys
):
    from sandbox_science.testing import FakeClock

    kept_checkpoint(tmp_path, retained)
    for key in list(garage.written):
        garage.written[key] = datetime.now(UTC) - timedelta(days=30)
    late = datetime.now(UTC) + timedelta(hours=7)
    with pytest.raises(TimeoutError, match="lease has ended"):
        checkpoint_remote.expire(
            UPLOAD, timedelta(days=7), set(), stop_at=datetime.now(UTC), clock=FakeClock(late)
        )
    assert garage.keys(UPLOAD.bucket, "chunks")  # nothing removed
    storage = tmp_path / "upload.toml"
    storage.write_text(
        "\n".join(f'{key} = "{value}"' for key, value in UPLOAD.model_dump().items()) + "\n"
    )
    storage.chmod(0o600)
    protected = tmp_path / "protected.txt"
    stale = (datetime.now(UTC) - timedelta(hours=6)).isoformat()
    protected.write_text(f"expiry_intent_at={stale}\n")
    command = ["checkpoint", "expire-objects", "--storage", str(storage)]
    assert main([*command, "--older-than-hours", "168", "--protected-file", str(protected)]) == 1
    assert "lease" in capsys.readouterr().err
    protected.write_text("a" * 64 + "\n")  # no intent line: refused
    assert main([*command, "--older-than-hours", "168", "--protected-file", str(protected)]) == 1
    assert garage.keys(UPLOAD.bucket, "chunks")
