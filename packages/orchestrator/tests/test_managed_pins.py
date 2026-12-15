# SPDX-License-Identifier: MIT
"""Pinning a fetched revision and unpinning it (docs/specs/managed-connectors-and-skills.md,
MC-41, MC-42, MC-8; fixture F12): what runs started after each get, the overrides kept,
the events, who owns a pin, and a declarative file's pins."""

from __future__ import annotations

import contextlib
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest

from sandbox_science.orchestrator import cli
from sandbox_science.orchestrator.control import ControlError, ControlStore
from sandbox_science.orchestrator.control.store import store_path
from sandbox_science.orchestrator.documents import USER
from sandbox_science.orchestrator.managed import (
    Actor,
    ManagedRecords,
    Plan,
    Source,
    apply,
    load,
    pins,
)
from sandbox_science.orchestrator.projects import ProjectError, ProjectStore
from sandbox_science.orchestrator.skills import SkillStore, from_archive, snapshot

ADMIN = Actor(way="app", name="alice", admin=True)
MEMBER = Actor(way="app", name="bob")
OPERATOR = Actor(way="cli", name="andy")
SKILL = "---\nname: {0}\ndescription: The {0} skill.\n---\nBody of {0}.\n"


@pytest.fixture
def state(tmp_path: Path) -> Path:
    found = tmp_path / "state"
    with contextlib.closing(ProjectStore(found)) as projects:
        for project in ("crypto", "other"):
            projects.create(project, "minimal", "sha256:" + "a" * 64)
    return found


@pytest.fixture
def records(state: Path) -> Iterator[ManagedRecords]:
    control = ControlStore(store_path(state))
    yield ManagedRecords(control)
    control.close()


def _fetched(records: ManagedRecords, tmp_path: Path, *names: str, source: str = "pack") -> str:
    """A revision of ``source`` as a fetch keeps it; its archive digest."""
    path = tmp_path / f"{source}-{'-'.join(names)}.zip"
    with zipfile.ZipFile(path, "w") as archive:
        for name in names:
            archive.writestr(f"{name}/SKILL.md", SKILL.format(name))
    found, _ = SkillStore(records.control).add(source, snapshot(from_archive(path)), USER)
    assert found.archive_sha256 is not None
    return found.archive_sha256


def _managed(records: ManagedRecords, source: str) -> None:
    """``source`` as a managed source, the operator's: what the app pins revisions of."""
    origin = f"https://example.org/{source}.git"
    records.add(OPERATOR, "source", source, Source(kind="git", origin=origin))


def _names(records: ManagedRecords, project: str) -> list[str]:
    effective = SkillStore(records.control).effective(project)
    return [e.qualified for e in effective.entries if e.source != "builtin"]


def test_a_pin_reaches_runs_started_after_it_and_an_unpin_takes_it_away(tmp_path, records):
    """F12: runs started after the pin get its skills, after the unpin not; a run started
    between keeps the set it started with; the project's overrides of the skills survive
    the unpin, for a later pin (SK-5, SK-33)."""
    revision = _fetched(records, tmp_path, "alpha", "beta")
    _managed(records, "pack")
    made = pins.pin(records, ADMIN, "crypto", "pack", revision[:12])
    assert (made.project, made.source, made.skills) == ("crypto", "pack", ("alpha", "beta"))
    between = SkillStore(records.control).effective("crypto")
    assert _names(records, "crypto") == ["pack/alpha", "pack/beta"]
    skills = SkillStore(records.control)
    settings = skills.set_overrides(
        "crypto", USER, skills.settings("crypto").revision,
        skills={"pack/alpha": {"topic": "Lattices"}}, unbound={},
    )  # fmt: skip
    gone = pins.unpin(records, ADMIN, "crypto", "pack")
    assert gone.changes == {"since": revision, "added": [], "removed": ["alpha", "beta"],
                            "changed": []}  # fmt: skip
    assert _names(records, "crypto") == []
    assert [e.qualified for e in between.entries if e.source == "pack"] == [
        "pack/alpha", "pack/beta",
    ]  # fmt: skip
    assert skills.settings("crypto").overrides == settings.overrides
    pins.pin(records, ADMIN, "crypto", "pack")
    (alpha,) = [e for e in skills.effective("crypto").entries if e.qualified == "pack/alpha"]
    assert (alpha.topic, alpha.topic_by) == ("Lattices", "user")
    assert _names(records, "other") == []


def test_pins_and_unpins_are_an_admins_and_events_of_their_source(tmp_path, records):
    """MC-42, MC-43: a member is refused; each pin and unpin is an event naming the
    project, the revision and what changed; a collision is refused as SK-4's is."""
    revision = _fetched(records, tmp_path, "alpha")
    with pytest.raises(ControlError, match="admins"):
        pins.pin(records, MEMBER, "crypto", "pack")
    pins.pin(records, OPERATOR, "crypto", "pack")
    pins.unpin(records, OPERATOR, "crypto", "pack")
    with pytest.raises(ControlError, match="does not pin"):
        pins.unpin(records, OPERATOR, "crypto", "pack")
    _fetched(records, tmp_path, "alpha", source="clash")
    pins.pin(records, OPERATOR, "crypto", "pack")
    with pytest.raises(ControlError, match="already defined by pack"):
        pins.pin(records, OPERATOR, "crypto", "clash")
    events = records.events(kind="source")
    shown = [(e.operation, e.outcome, e.detail.get("project")) for e in events]
    assert shown[:4] == [
        ("pin", "refused", None),
        ("pin", "done", "crypto"),
        ("unpin", "refused", None),
        ("unpin", "done", "crypto"),
    ]
    assert events[3].detail["revision"] == revision
    assert events[3].detail["changes"] == {
        "since": revision, "added": [], "removed": ["alpha"], "changed": [],
    }  # fmt: skip
    with pytest.raises(ControlError, match="unpinning"):
        pins.unpin(records, OPERATOR, "crypto", "builtin")


def test_the_app_pins_a_managed_sources_revision_alone(tmp_path, records):
    """Review of M6 (P8): the app pins a revision of a source the records hold and have not
    removed, so that each pin it makes shows on the deployment's Settings page; a pack the
    CLI imported under a name no record holds is pinned with the CLI, as before, and any
    pin is unpinned."""
    _fetched(records, tmp_path, "alpha")
    with pytest.raises(ControlError, match="no managed source pack") as refused:
        pins.pin(records, ADMIN, "crypto", "pack")
    assert refused.value.kind == "not_found"
    pins.pin(records, OPERATOR, "crypto", "pack")
    pins.unpin(records, ADMIN, "crypto", "pack")
    _managed(records, "pack")
    pins.pin(records, ADMIN, "crypto", "pack")
    pins.unpin(records, ADMIN, "crypto", "pack")
    records.remove(OPERATOR, "source", "pack", expected=1)
    with pytest.raises(ControlError, match="no managed source pack"):
        pins.pin(records, ADMIN, "crypto", "pack")
    assert "pack" not in [pin.source for pin in SkillStore(records.control).pins("crypto")]
    shown = [(e.operation, e.outcome, e.actor.way) for e in records.events(kind="source")]
    assert shown[:2] == [("pin", "refused", "app"), ("remove", "done", "cli")]


def _file(tmp_path: Path, text: str, label: str = "atlas-test") -> Path:
    path = tmp_path / f"{label}.toml"
    path.write_text(f'label = "{label}"\n{text}')
    return path


def _apply(records: ManagedRecords, path: Path, adopt: frozenset[str] = frozenset()) -> Plan:
    found, digest = load(path)
    return apply(records, found, digest, by="cli:andy", adopt=adopt)


def _pins(made: Plan) -> dict[str, str]:
    return {step.name: step.action for step in made.steps if step.kind == "pin"}


def test_a_files_pins_are_its_own_until_it_drops_them(tmp_path, records):
    """MC-8, MC-41: a file pins fetched revisions, refuses one not fetched, moves its pin,
    changes nothing applied again, and unpins what it no longer lists; the app and the CLI
    leave its pins alone, and a pin made another way is the file's only once adopted."""
    one = _fetched(records, tmp_path, "alpha")
    two = _fetched(records, tmp_path, "alpha", "beta")
    project = "[projects.crypto]\nconnectors = false\n"
    with pytest.raises(ControlError, match="has no fetched revision"):
        _apply(records, _file(tmp_path, f'{project}pins = {{ pack = "{"0" * 64}" }}\n'))
    made = _apply(records, _file(tmp_path, f'{project}pins = {{ pack = "{one}" }}\n'))
    assert _pins(made) == {"crypto/pack": "add"}
    assert _names(records, "crypto") == ["pack/alpha"]
    assert _pins(_apply(records, _file(tmp_path, f'{project}pins = {{ pack = "{one}" }}\n'))) == {
        "crypto/pack": "unchanged"
    }
    with pytest.raises(ControlError, match="the file atlas-test's"):
        pins.unpin(records, ADMIN, "crypto", "pack")
    moved = _apply(records, _file(tmp_path, f'{project}pins = {{ pack = "{two}" }}\n'))
    assert _pins(moved) == {"crypto/pack": "change"}
    assert _names(records, "crypto") == ["pack/alpha", "pack/beta"]
    assert _pins(_apply(records, _file(tmp_path, project))) == {"crypto/pack": "remove"}
    assert _names(records, "crypto") == []
    pins.pin(records, OPERATOR, "crypto", "pack")
    path = _file(tmp_path, f'{project}pins = {{ pack = "{one}" }}\n')
    with pytest.raises(ControlError, match="--adopt crypto/pack"):
        _apply(records, path)
    adopted = _apply(records, path, frozenset({"crypto/pack"}))
    assert _pins(adopted) == {"crypto/pack": "adopt"}
    with records.control.read() as tx:
        assert pins.owner(tx.sql, "crypto", "pack") == "file:atlas-test"


def test_the_cli_pins_and_unpins(tmp_path, state, records, capsys):
    revision = _fetched(records, tmp_path, "alpha")
    at = ["--state-dir", str(state)]
    assert cli.main(["managed", "pin", "crypto", "pack", revision[:12], *at]) == 0
    assert '"skills": [\n    "alpha"\n  ]' in capsys.readouterr().out
    assert cli.main(["managed", "unpin", "crypto", "pack", *at]) == 0
    assert cli.main(["managed", "unpin", "crypto", "pack", *at]) == 1
    assert "does not pin" in capsys.readouterr().err


def test_a_pack_of_thousands_of_skills_pins_unpins_and_leaves_a_file(tmp_path, records):
    """Review L5: a pin's and an unpin's events list at most 200 skills of each change,
    with how many more, so a pack whose skills' names pass the events' bound pins, unpins,
    and leaves a file that drops it."""
    names = [f"s{i:04d}-" + "a" * 57 for i in range(4090)]
    path = tmp_path / "huge.zip"
    with zipfile.ZipFile(path, "w") as archive:
        for name in names:
            archive.writestr(f"{name}/SKILL.md", SKILL.format(name))
    found, _ = SkillStore(records.control).add("huge", snapshot(from_archive(path)), USER)
    revision = found.archive_sha256
    assert revision is not None
    _managed(records, "huge")
    pins.pin(records, ADMIN, "crypto", "huge")
    gone = pins.unpin(records, ADMIN, "crypto", "huge")
    assert len(cast(list[str], (gone.changes or {})["removed"])) == 4090
    said = records.events(kind="source", name="huge")[0]
    changes = cast(dict[str, object], said.detail["changes"])
    assert (len(cast(list[str], changes["removed"])), changes["removed_more"]) == (200, 3890)
    project = "[projects.crypto]\nconnectors = false\n"
    _apply(records, _file(tmp_path, f'{project}pins = {{ huge = "{revision}" }}\n'))
    assert _pins(_apply(records, _file(tmp_path, project))) == {"crypto/huge": "remove"}


def test_skills_pin_and_up_do_not_move_a_files_pin(tmp_path, state, records, capsys):
    """Review L12: ``skills pin``, which ``up`` and ``skills update`` run and which keeps no
    event, refuses to move a pin a declarative file owns; one made another way it moves."""
    one = _fetched(records, tmp_path, "alpha")
    _fetched(records, tmp_path, "alpha", "beta")
    project = "[projects.crypto]\nconnectors = false\n"
    _apply(records, _file(tmp_path, f'{project}pins = {{ pack = "{one}" }}\n'))
    argv = ["skills", "pin", "--state-dir", str(state), "--project", "crypto", "--source", "pack"]
    assert cli.main(argv) == 1
    assert "is the file atlas-test's" in capsys.readouterr().err
    assert _names(records, "crypto") == ["pack/alpha"]
    other = ["skills", "pin", "--state-dir", str(state), "--project", "other", "--source", "pack"]
    assert cli.main(other) == 0


def test_no_project_takes_the_helper_sandboxes_name(state):
    """Notes: the worker grants the helper policy to ``ss-helpers`` alone, so no research
    project may be made with that name."""
    with (
        contextlib.closing(ProjectStore(state)) as projects,
        pytest.raises(ProjectError, match="helper sandboxes' project"),
    ):
        projects.create("ss-helpers", "minimal", "sha256:" + "a" * 64)
