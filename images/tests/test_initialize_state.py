# SPDX-License-Identifier: MIT
"""Create-only cold-volume state layout, independent of image builds and clusters."""

from __future__ import annotations

import os
import runpy
import stat
import subprocess
import sys
from pathlib import Path

import pytest

HELPER = Path(__file__).resolve().parents[1] / "services/initialize_state.py"


def initialize(root, component, *, package_cache=False):
    runpy.run_path(str(HELPER))["initialize"](root, component, package_cache=package_cache)


@pytest.mark.parametrize(
    ("component", "cache", "expected"),
    [
        ("app", False, {"control"}),
        ("pool", False, {"worker", "worker-config", "middleware"}),
        ("pool", True, {"worker", "worker-config", "middleware", "package-cache"}),
        ("runtime-manager", False, {"runtime"}),
    ],
)
def test_fixed_directories_on_empty_volume_are_private_and_idempotent(
    tmp_path, component, cache, expected
):
    initialize(tmp_path, component, package_cache=cache)
    assert {path.name for path in tmp_path.iterdir()} == expected
    before = {
        path.name: (path.stat().st_ino, path.stat().st_mtime_ns) for path in tmp_path.iterdir()
    }
    for path in tmp_path.iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
        (path / "existing-state").write_bytes(b"preserve original state")
    initialize(tmp_path, component, package_cache=cache)
    assert {path.name: path.stat().st_ino for path in tmp_path.iterdir()} == {
        name: value[0] for name, value in before.items()
    }
    assert all(
        (path / "existing-state").read_bytes() == b"preserve original state"
        for path in tmp_path.iterdir()
    )


def test_the_runtime_managers_marker_directory_is_made_private_inside_its_state(tmp_path):
    initialize(tmp_path, "runtime-manager")
    provider = tmp_path / "runtime" / "provider"
    assert provider.is_dir()
    assert not provider.is_symlink()
    assert stat.S_IMODE(provider.stat().st_mode) == 0o700
    assert [path.name for path in (tmp_path / "runtime").iterdir()] == ["provider"]


@pytest.mark.parametrize("found", ["empty", "holding a file", "unreadable"])
def test_a_marker_directory_another_made_is_made_again_only_when_empty(
    tmp_path, monkeypatch, found
):
    """Kubelet makes a missing ``subPath`` as root when the container mounting it starts, so
    a Pod that started before the helper made it has one the manager refuses: the helper
    makes an empty one again at the next start, as the service's own, and keeps one with
    anything in it, or one it cannot list, exactly, for the manager to say what it finds."""
    if found == "unreadable" and os.geteuid() == 0:
        pytest.skip("file modes do not bind root")
    provider = tmp_path / "runtime" / "provider"
    provider.mkdir(parents=True)
    if found == "holding a file":
        (provider / "provider-refresh.json").write_text("{}")
    provider.chmod(0o000 if found == "unreadable" else 0o755)
    real = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: real + 1)  # the directory is not its own
    try:
        initialize(tmp_path, "runtime-manager")
        mode = stat.S_IMODE(provider.stat().st_mode)
    finally:
        monkeypatch.undo()
        provider.chmod(stat.S_IMODE(provider.stat().st_mode) | 0o700)
    if found == "empty":
        assert mode == 0o700
        assert not list(provider.iterdir())
    elif found == "unreadable":
        assert mode == 0o000
    else:
        assert mode == 0o755
        assert (provider / "provider-refresh.json").read_text() == "{}"


def test_the_services_own_marker_directory_is_kept_as_found(tmp_path):
    provider = tmp_path / "runtime" / "provider"
    provider.mkdir(parents=True)
    provider.chmod(0o755)
    original = provider.stat()
    initialize(tmp_path, "runtime-manager")
    assert provider.stat() == original


def test_a_link_at_the_marker_directory_is_left_without_following(tmp_path, capsys):
    """A link there is never followed or reset, and it never stops the Pod's start: it is
    said, with its path, for the manager to warn about (and kubelet to refuse)."""
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "volume"
    (root / "runtime").mkdir(parents=True)
    (root / "runtime" / "provider").symlink_to(outside, target_is_directory=True)
    initialize(root, "runtime-manager")
    assert not list(outside.iterdir())
    assert (root / "runtime" / "provider").is_symlink()
    assert str(root / "runtime" / "provider") in capsys.readouterr().err


@pytest.mark.parametrize("stray", ["file", "link"])
def test_a_stray_entry_at_the_marker_directory_never_stops_the_pod(tmp_path, stray):
    """The helper is the runtime manager Pod's first init container, on the direct path
    too, where nothing mounts the marker directory: a file or a link there is said, naming
    it, and the helper ends well, leaving it for the manager to warn about."""
    root = tmp_path / "volume"
    (root / "runtime").mkdir(parents=True, mode=0o700)
    provider = root / "runtime" / "provider"
    if stray == "file":
        provider.write_text("{}")
    else:
        (tmp_path / "elsewhere").mkdir()
        provider.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    done = subprocess.run(
        [sys.executable, "-I", str(HELPER), "--root", str(root), "--component", "runtime-manager"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert str(provider) in done.stderr
    assert provider.is_symlink() if stray == "link" else provider.read_text() == "{}"


def test_existing_state_modes_and_contents_are_not_changed(tmp_path):
    control = tmp_path / "control"
    control.mkdir(mode=0o750)
    state = control / "original.sqlite3"
    state.write_bytes(b"existing database")
    state.chmod(0o640)
    original = (control.stat(), state.stat())
    initialize(tmp_path, "app")
    assert control.stat() == original[0]
    assert state.stat() == original[1]
    assert state.read_bytes() == b"existing database"


@pytest.mark.parametrize("collision", ["symlink", "file"])
def test_collisions_are_refused_without_following_or_replacing(tmp_path, collision):
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "volume"
    root.mkdir()
    control = root / "control"
    if collision == "symlink":
        control.symlink_to(outside, target_is_directory=True)
    else:
        control.write_bytes(b"keep file")
    with pytest.raises(NotADirectoryError):
        initialize(root, "app")
    assert not list(outside.iterdir())
    assert control.is_symlink() if collision == "symlink" else control.read_bytes() == b"keep file"


def test_symlink_root_is_refused(tmp_path):
    root = tmp_path / "real-volume"
    root.mkdir()
    linked = tmp_path / "volume-link"
    linked.symlink_to(root, target_is_directory=True)
    with pytest.raises(NotADirectoryError):
        initialize(linked, "app")
    assert not list(root.iterdir())


@pytest.mark.parametrize(
    ("component", "cache"), [("../other", False), ("app", True), ("runtime-manager", True)]
)
def test_unknown_layout_is_refused_before_any_state_change(tmp_path, component, cache):
    with pytest.raises(ValueError, match="unsupported service state layout"):
        initialize(tmp_path, component, package_cache=cache)
    assert not list(tmp_path.iterdir())
