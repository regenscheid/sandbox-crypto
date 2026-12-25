# SPDX-License-Identifier: MIT
"""A deleted sandbox's host-key pins go, and nothing else does."""

from __future__ import annotations

from pathlib import Path

import pytest

from sandbox_science.contracts.openshell_host_keys import PINS, config_home, forget


def pin(home: Path, gateway: str, sandbox: str, workspace: str = "default") -> Path:
    """A pin as OpenShell names it (``ssh_host_key.rs``, 0.1.12 to 0.1.14)."""
    path = home / PINS / gateway / f"openshell-{sandbox}.{workspace}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# openshell\n")
    return path


def test_the_config_home_is_where_openshell_looks() -> None:
    assert config_home({"XDG_CONFIG_HOME": "/private/xdg", "HOME": "/tmp"}) == Path("/private/xdg")
    # An empty XDG value is unset, as the specification and OpenShell read it.
    assert config_home({"XDG_CONFIG_HOME": "", "HOME": "/home/u"}) == Path("/home/u/.config")
    assert config_home({"HOME": "/home/u"}) == Path("/home/u/.config")
    assert config_home({}) is None


def test_a_sandboxes_pins_go_under_every_gateway_and_workspace(tmp_path: Path) -> None:
    mine = [
        pin(tmp_path, "openshell", "ss-orch-0123456789"),
        pin(tmp_path, "openshell", "ss-orch-0123456789", "team-a"),
        pin(tmp_path, "https___127.0.0.1_17680", "ss-orch-0123456789"),
    ]
    others = [
        pin(tmp_path, "openshell", "ss-orch-0123456789a"),
        pin(tmp_path, "openshell", "ss-orch-012345678"),
        pin(tmp_path, "openshell", "ss-orch-aaaaaaaaaa"),
    ]
    profile = tmp_path / "openshell/gateways/openshell/metadata.json"
    profile.parent.mkdir(parents=True)
    profile.write_text("{}\n")
    assert forget({"XDG_CONFIG_HOME": str(tmp_path)}, "ss-orch-0123456789") == 3
    assert not any(path.exists() for path in mine)
    assert all(path.exists() for path in others)
    assert profile.exists()
    # Again: nothing is left, and nothing is wrong.
    assert forget({"XDG_CONFIG_HOME": str(tmp_path)}, "ss-orch-0123456789") == 0


def test_the_home_directory_is_used_without_an_xdg_one(tmp_path: Path) -> None:
    kept = pin(tmp_path / ".config", "openshell", "ss-a")
    assert forget({"HOME": str(tmp_path)}, "ss-a") == 1
    assert not kept.exists()


def test_only_literal_files_of_literal_directories_are_removed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "openshell-ss-a.default"
    victim.write_text("another program's file\n")
    home = tmp_path / "home"
    pins = home / PINS
    pins.mkdir(parents=True)
    # A link in place of a gateway's directory, and a link in place of a pin.
    (pins / "linked").symlink_to(outside, target_is_directory=True)
    real = pins / "openshell"
    real.mkdir()
    (real / "openshell-ss-a.default").symlink_to(victim)
    (real / "openshell-ss-a.dir").mkdir()
    # A file where a gateway's directory would be.
    (pins / "openshell-ss-a.default").write_text("not a pin\n")
    assert forget({"XDG_CONFIG_HOME": str(home)}, "ss-a") == 0
    assert victim.read_text() == "another program's file\n"
    assert (real / "openshell-ss-a.default").is_symlink()
    assert (pins / "openshell-ss-a.default").exists()


def test_a_link_in_place_of_the_pins_directory_is_not_followed(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere" / "openshell"
    elsewhere.mkdir(parents=True)
    victim = elsewhere / "openshell-ss-a.default"
    victim.write_text("another program's file\n")
    home = tmp_path / "home"
    (home / "openshell").mkdir(parents=True)
    (home / PINS).symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    assert forget({"XDG_CONFIG_HOME": str(home)}, "ss-a") == 0
    assert victim.exists()


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "../a", "a.b", "*", "ss-a\n", "-a"])
def test_a_name_that_is_not_one_of_ours_removes_nothing(tmp_path: Path, name: str) -> None:
    kept = [pin(tmp_path, "openshell", "ss-a")]
    # The file the name would delete were it taken as it is. A name with a slash is the
    # start of no directory entry, so there is none to plant for it.
    if "/" not in name:
        kept.append(tmp_path / PINS / "openshell" / f"openshell-{name}.default")
        kept[-1].write_text("# openshell\n")
    assert forget({"XDG_CONFIG_HOME": str(tmp_path)}, name) == 0
    assert all(path.exists() for path in kept)


def test_no_pins_and_no_home_are_not_errors(tmp_path: Path) -> None:
    assert forget({"XDG_CONFIG_HOME": str(tmp_path / "absent")}, "ss-a") == 0
    assert forget({}, "ss-a") == 0
    unreadable = tmp_path / PINS
    unreadable.parent.mkdir(parents=True)
    unreadable.write_text("a file where the pins' directory would be\n")
    assert forget({"XDG_CONFIG_HOME": str(tmp_path)}, "ss-a") == 0
