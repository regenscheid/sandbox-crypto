# SPDX-License-Identifier: MIT
"""Projected Secret files become private regular files without widening scope."""

import importlib.util
from pathlib import Path

import pytest

PATH = Path(__file__).resolve().parents[1] / "services" / "copy_credentials.py"
SPEC = importlib.util.spec_from_file_location("service_credentials", PATH)
assert SPEC is not None
assert SPEC.loader is not None
copy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(copy)


@pytest.fixture
def roots(tmp_path):
    source, target = tmp_path / "source", tmp_path / "private"
    source.mkdir()
    target.mkdir()
    return source, target


def test_projected_files_copy_to_private_regular_files_and_repeat_identically(roots):
    source, target = roots
    data = source / "..generation"
    data.mkdir()
    (data / "runtime.token").write_text("test-secret-runtime-token-000000")
    (source / "..data").symlink_to("..generation")
    (source / "runtime.token").symlink_to("..data/runtime.token")
    mapping = [["runtime.token", "control/runtime.token"]]
    copy.copy_files(source, target, mapping)
    private = target / "control/runtime.token"
    before = private.stat()
    assert not private.is_symlink()
    assert before.st_mode & 0o777 == 0o600
    assert private.read_text() == "test-secret-runtime-token-000000"
    copy.copy_files(source, target, mapping)
    assert private.stat().st_ino == before.st_ino


def test_changed_projection_never_overwrites_a_completed_credential(roots):
    source, target = roots
    path = source / "token"
    path.write_text("test-secret-original-000000")
    mapping = [["token", "runtime.token"]]
    copy.copy_files(source, target, mapping)
    path.write_text("test-secret-rotated-000000")
    with pytest.raises(ValueError, match="changed"):
        copy.copy_files(source, target, mapping)
    assert (target / "runtime.token").read_text() == "test-secret-original-000000"


@pytest.mark.parametrize("relative", ["../token", "/token", "a//b", "a/./b", "a\0b"])
def test_mapping_rejects_nonliteral_relative_paths_before_any_copy(roots, relative):
    source, target = roots
    (source / "token").write_text("test-secret-keep-000000")
    with pytest.raises(ValueError, match="invalid service-file"):
        copy.copy_files(source, target, [["token", "okay"], ["token", relative]])
    assert list(target.iterdir()) == []


def test_symlink_source_escape_and_destination_parent_escape_are_refused(roots, tmp_path):
    source, target = roots
    outside = tmp_path / "outside"
    outside.mkdir()
    value = outside / "token"
    value.write_text("test-secret-outside-000000")
    (source / "token").symlink_to(value)
    with pytest.raises(ValueError, match="source root"):
        copy.copy_files(source, target, [["token", "out"]])
    (source / "token").unlink()
    (source / "token").write_text("test-secret-inside-000000")
    (target / "escape").symlink_to(outside)
    with pytest.raises(ValueError, match="parent"):
        copy.copy_files(source, target, [["token", "escape/token"]])
    assert value.read_text() == "test-secret-outside-000000"


def test_destination_symlink_nonprivate_or_oversize_file_is_refused(roots):
    source, target = roots
    (source / "token").write_text("test-secret-value-000000")
    (target / "other").write_text("test-secret-other-000000")
    path = target / "token"
    path.symlink_to("other")
    with pytest.raises(OSError, match="symbolic links"):
        copy.copy_files(source, target, [["token", "token"]])
    path.unlink()
    path.write_text("test-secret-value-000000")
    path.chmod(0o644)
    with pytest.raises(ValueError, match="private"):
        copy.copy_files(source, target, [["token", "token"]])
    path.unlink()
    (source / "token").write_bytes(b"x" * (copy.MAX_FILE_BYTES + 1))
    with pytest.raises(ValueError, match="size"):
        copy.copy_files(source, target, [["token", "token"]])
    assert not path.exists()


def test_duplicate_destinations_and_excess_mapping_are_refused(roots):
    source, target = roots
    for mapping in ([["a", "b"], ["c", "b"]], [["a", str(i)] for i in range(33)]):
        with pytest.raises(ValueError, match="service-file"):
            copy.copy_files(source, target, mapping)


def test_a_mount_point_is_made_private_beside_the_copied_files_and_repeats(roots):
    source, target = roots
    (source / "ca.crt").write_text("test-secret-certificate-000000")
    mapping = [["ca.crt", "xdg/openshell/gateways/site/mtls/ca.crt"]]
    copy.copy_files(source, target, mapping)
    copy.make_directories(target, ["xdg/openshell/known_hosts"])
    made = target / "xdg/openshell/known_hosts"
    assert made.is_dir()
    assert not made.is_symlink()
    assert made.stat().st_mode & 0o777 == 0o700
    assert list(made.iterdir()) == []
    assert (target / "xdg/openshell").stat().st_mode & 0o777 == 0o700
    # An interrupted init runs again: what is there is kept, the copied file too.
    copy.copy_files(source, target, mapping)
    copy.make_directories(target, ["xdg/openshell/known_hosts"])
    assert (target / "xdg/openshell/gateways/site/mtls/ca.crt").read_text() == (
        "test-secret-certificate-000000"
    )
    copy.make_directories(target, [])


def test_a_mount_point_is_never_made_through_a_link_or_over_a_file(roots, tmp_path):
    _, target = roots
    outside = tmp_path / "outside"
    outside.mkdir()
    (target / "escape").symlink_to(outside)
    with pytest.raises(ValueError, match="literal directory"):
        copy.make_directories(target, ["escape/known_hosts"])
    assert list(outside.iterdir()) == []
    (target / "taken").write_text("test-secret-value-000000")
    with pytest.raises(ValueError, match="literal directory"):
        copy.make_directories(target, ["taken"])
    assert (target / "taken").read_text() == "test-secret-value-000000"


@pytest.mark.parametrize(
    "names",
    [
        "xdg",
        [["xdg"]],
        ["../xdg"],
        ["/xdg"],
        ["a//b"],
        ["a/./b"],
        [f"d{number}" for number in range(9)],
    ],
)
def test_a_directory_list_that_is_not_literal_relative_paths_makes_nothing(roots, names):
    _, target = roots
    with pytest.raises(ValueError, match="invalid service"):
        copy.make_directories(target, names)
    assert list(target.iterdir()) == []


def test_the_command_makes_the_directories_it_is_given_and_none_by_default(roots, monkeypatch):
    source, target = roots
    (source / "token").write_text("test-secret-value-000000")
    command = ["copy", "--source-root", str(source), "--destination-root", str(target)]
    monkeypatch.setattr(copy.sys, "argv", [*command, "--files", '[["token","token"]]'])
    assert copy.main() == 0
    assert sorted(path.name for path in target.iterdir()) == ["token"]
    monkeypatch.setattr(
        copy.sys,
        "argv",
        [*command, "--files", '[["token","token"]]', "--directories", '["xdg/known_hosts"]'],
    )
    assert copy.main() == 0
    assert (target / "xdg/known_hosts").is_dir()
    monkeypatch.setattr(
        copy.sys,
        "argv",
        [*command, "--files", '[["token","token"]]', "--directories", '["token"]'],
    )
    assert copy.main() == 1
