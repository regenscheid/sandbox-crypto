# SPDX-License-Identifier: MIT
"""The research prefix's image layout (images/common/prefix_layout.py, docs/IMAGES.md), on a
small stand-in prefix: what trimming removes and keeps, and what freezing moves, links, pins
and records. The images' builds run it on the real prefix and check the result."""

from __future__ import annotations

import errno
import importlib.metadata
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from sandbox_science.worker import provisioning as provisioning_module

IMAGES = Path(__file__).resolve().parents[1]


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "prefix_layout", IMAGES / "common" / "prefix_layout.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["prefix_layout"] = module
    spec.loader.exec_module(module)
    return module


layout = _load()


def _write(path: Path, text: str = "x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _record(prefix: Path, name: str, version: str, build: str, files: list[str]) -> None:
    record = {"name": name, "version": version, "build": build, "files": files}
    _write(prefix / "conda-meta" / f"{name}-{version}-{build}.json", json.dumps(record))


@pytest.fixture
def prefix(tmp_path: Path) -> Path:
    """A prefix shaped like crypto-base's, with a few files in each place that matters."""
    root = tmp_path / "prefix"
    for path in (
        "share/doc/mpfr/COPYING",
        "share/doc/mpfr/mpfr.html",
        "share/doc/NTL/copying.txt",
        "share/doc/gc/README",
        "share/man/man1/gp.1",
        "share/info/maxima-index.lisp",
        "etc/conda/test-files/sage/1/test.py",
        "lib/libpari.a",
        "lib/libpari.so.9",
        "lib/libgmp.a",
        "lib/libgmp.so",
        "lib/python3.14/site-packages/numpy/_core/lib/libnpymath.a",
        "lib/python3.14/site-packages/x-1.0.dist-info/METADATA",
        "lib/gcc/x86_64-conda-linux-gnu/15.3.0/libgcc.a",
        "lib/gcc/x86_64-conda-linux-gnu/15.3.0/libgcc_s.so",
        "libexec/gcc/x86_64-conda-linux-gnu/15.3.0/cc1",
        "x86_64-conda-linux-gnu/sysroot/usr/lib64/libc_nonshared.a",
        "x86_64-conda-linux-gnu/sysroot/usr/lib64/libc.so",
        "share/gap/lib/init.g",
        "share/gap/doc/ref/manual.six",
        "share/giac/doc/aide_cas",
        "lib/libgomp.so",
        "bin/x86_64-conda-linux-gnu-ld",
        "lib/maxima/5.49.0/binary-ecl/maxima",
    ):
        _write(root / path)
    gcc = root / "lib/gcc/x86_64-conda-linux-gnu/15.3.0"
    (gcc / "libgomp.so").symlink_to("../../../libgomp.so")  # leaves its tree
    (gcc / "libgcc_s.so.1").symlink_to("libgcc_s.so")  # stays within it
    (root / "x86_64-conda-linux-gnu/bin").mkdir()
    (root / "x86_64-conda-linux-gnu/bin/ld").symlink_to("../../bin/x86_64-conda-linux-gnu-ld")
    (root / "share/giac/doc/fr").mkdir()
    (root / "share/giac/doc/fr/aide_cas").symlink_to("../aide_cas")
    _record(root, "gap-core", "4.15.1", "h60ec763_2", ["share/gap/lib/init.g", "bin/gap"])
    _record(root, "gcc_impl_linux-64", "15.3.0", "h6ad849d_7", ["lib/gcc/x/15.3.0/libgcc.a"])
    _record(root, "pari", "2.17.3", "h0_0", ["lib/libpari.so.9"])
    return root


def test_trimming_removes_documentation_but_license_texts(prefix: Path) -> None:
    removed = layout.trim(prefix)
    assert sorted(path.name for path in (prefix / "share/doc").rglob("*") if path.is_file()) == [
        "COPYING",
        "copying.txt",
    ]
    assert not (prefix / "share/doc/gc").exists()
    assert not (prefix / "share/man").exists()
    assert not (prefix / "etc/conda/test-files").exists()
    # Maxima reads its help index from share/info as it starts.
    assert (prefix / "share/info/maxima-index.lisp").exists()
    assert removed["share/doc"][0] == 2


def test_trimming_removes_only_static_libraries_beside_a_shared_one(prefix: Path) -> None:
    removed = layout.trim(prefix)
    assert not (prefix / "lib/libpari.a").exists()  # beside libpari.so.9
    assert not (prefix / "lib/libgmp.a").exists()
    assert removed["static libraries"][0] == 2
    # All there is to link with, and the compilers' own archives, stay.
    assert (prefix / "lib/python3.14/site-packages/numpy/_core/lib/libnpymath.a").exists()
    assert (prefix / "lib/gcc/x86_64-conda-linux-gnu/15.3.0/libgcc.a").exists()
    assert (prefix / "x86_64-conda-linux-gnu/sysroot/usr/lib64/libc_nonshared.a").exists()
    assert layout.check(prefix, prefix.parent / "no-frozen-trees") == []


def test_freezing_moves_the_trees_behind_absolute_links_and_pins_their_packages(
    prefix: Path, tmp_path: Path
) -> None:
    frozen = tmp_path / "frozen"
    layout.trim(prefix)
    before = layout._snapshot(prefix)
    result = layout.freeze(prefix, frozen)
    trees = ["lib/gcc", "libexec/gcc", "share/gap", "share/giac", "x86_64-conda-linux-gnu"]
    assert result["trees"] == trees
    for tree in trees:
        assert os.readlink(prefix / tree) == str(frozen / tree)
        assert (frozen / tree).is_dir()
        assert not (frozen / tree).is_symlink()
    # Maxima's binary finds its libraries through $ORIGIN, so it stays in the prefix.
    assert not (prefix / "lib/maxima").is_symlink()
    # Links that left their tree name the prefix; those within it keep their text.
    gcc = frozen / "lib/gcc/x86_64-conda-linux-gnu/15.3.0"
    assert os.readlink(gcc / "libgomp.so") == str(prefix / "lib/libgomp.so")
    assert os.readlink(gcc / "libgcc_s.so.1") == "libgcc_s.so"
    assert os.readlink(frozen / "x86_64-conda-linux-gnu/bin/ld") == str(
        prefix / "bin/x86_64-conda-linux-gnu-ld"
    )
    assert os.readlink(frozen / "share/giac/doc/fr/aide_cas") == "../aide_cas"
    assert (prefix / "x86_64-conda-linux-gnu/bin/ld").exists()
    assert (prefix / "share/gap/lib/init.g").exists()
    # The packages with files there, at their builds; the others are free to change.
    pinned = (prefix / "conda-meta/pinned").read_text().splitlines()
    assert pinned == ["gap-core==4.15.1=h60ec763_2", "gcc_impl_linux-64==15.3.0=h6ad849d_7"]
    manifest = json.loads((frozen / "manifest.json").read_text())
    assert manifest["trees"] == trees
    assert [package["name"] for package in manifest["packages"]] == [
        "gap-core",
        "gcc_impl_linux-64",
    ]
    # Nothing the worker's package fingerprint reads changed.
    assert layout._snapshot(prefix) == before
    # Nobody but the owner may write the frozen trees.
    assert not (frozen / "share/gap/lib/init.g").stat().st_mode & 0o022
    assert layout.check(prefix, frozen, owner=os.getuid()) == []


def test_the_check_finds_a_changed_link_or_a_lost_pin(prefix: Path, tmp_path: Path) -> None:
    frozen = tmp_path / "frozen"
    layout.trim(prefix)
    layout.freeze(prefix, frozen)
    (prefix / "share/gap").unlink()
    (prefix / "share/gap").symlink_to(tmp_path)
    (prefix / "conda-meta/pinned").write_text("")
    problems = layout.check(prefix, frozen, owner=os.getuid())
    assert f"{prefix / 'share/gap'} is not a link to {frozen / 'share/gap'}" in problems
    assert "gap-core is not pinned" in problems


def test_freezing_a_prefix_without_frozen_trees_changes_nothing(tmp_path: Path) -> None:
    root = tmp_path / "minimal"
    _write(root / "bin/python")
    (root / "conda-meta").mkdir()
    assert layout.freeze(root, tmp_path / "frozen") == {"trees": [], "packages": []}
    assert not (tmp_path / "frozen").exists()
    assert not (root / "conda-meta/pinned").exists()
    assert layout.check(root, tmp_path / "frozen") == []


def test_the_research_builds_trim_freeze_and_check_in_their_install_steps() -> None:
    parts = re.split(r"^FROM \S+ AS (\S+)$", (IMAGES / "Containerfile").read_text(), flags=re.M)
    stages = dict(zip(parts[1::2], parts[2::2], strict=True))
    for profile in ("minimal", "crypto-base"):
        stage = stages[profile]
        install = stage.index(
            "micromamba install -y -r /opt/sandbox-science-base -p /opt/sandbox-science-base"
        )
        trim = stage.index("prefix_layout.py trim /opt/sandbox-science-base")
        layer = stage.index(
            "prefix_layout.py layer \\\n"
            "        /opt/sandbox-science-base /sandbox/.sandbox-science-prefix"
        )
        check = stage.index(
            "prefix_layout.py check /opt/sandbox-science-base /opt/sandbox-science-frozen \\\n"
            "        --layer /sandbox/.sandbox-science-prefix"
        )
        assert install < trim < layer < check
        assert "chmod -R go-w /opt/sandbox-science-base" in stage[install:trim]
        freeze = (
            "prefix_layout.py freeze \\\n"
            "        /opt/sandbox-science-base /opt/sandbox-science-frozen"
        )
        # minimal freezes nothing; crypto-base freezes in the install's RUN, so no layer keeps
        # the files it moves.
        if profile == "minimal":
            assert freeze not in stage
            assert "\nRUN " not in stage[install:trim]
        else:
            assert trim < stage.index(freeze) < layer
            assert "\nRUN " not in stage[install : stage.index(freeze)]
    assert Path("/opt/sandbox-science-frozen") == layout.FROZEN
    assert Path("/sandbox/.sandbox-science-prefix") == layout.PREFIX
    assert Path("/opt/sandbox-science-base") == layout.BASE
    assert Path("/opt/sandbox-science") == layout.ALIAS


def test_the_worker_checks_the_layer_the_build_leaves() -> None:
    """The worker's layout check (workspace_prefix.py) reads what ``layer`` writes."""
    from sandbox_science.worker import workspace_prefix

    assert workspace_prefix.BASE == layout.BASE
    assert workspace_prefix.PREFIX == layout.PREFIX
    assert workspace_prefix.ALIAS == layout.ALIAS
    assert workspace_prefix.LAYER_MARKER == layout.LAYER_MARKER
    assert workspace_prefix.LAYER_VERSION == layout.LAYER_VERSION


@pytest.fixture
def base(tmp_path: Path) -> Path:
    """A base shaped like minimal's: an interpreter, Python scripts, a perl script, a
    library with its links, kernelspecs and Conda records."""
    root = tmp_path / "base"
    _write(root / "bin/python3.14")
    (root / "bin/python").symlink_to("python3.14")
    _write(root / "bin/pip", f"#!{root}/bin/python3.14\nimport pip\n")
    _write(root / "bin/sage", f"#!/bin/sh\n'''exec' {root}/bin/python \"$0\" \"$@\"\n'''\n")
    _write(root / "bin/tool.pl", f"#!{root}/bin/perl\nprint 1;\n")
    _write(root / "bin/elf", "\x7fELF python")
    for name in ("pip", "sage", "tool.pl", "elf"):
        (root / "bin" / name).chmod(0o755)
    _write(root / "lib/libgmp.so.10.5.0")
    (root / "lib/libgmp.so.10").symlink_to("libgmp.so.10.5.0")
    (root / "lib/libgmp.so").symlink_to("libgmp.so.10.5.0")
    _write(root / "lib/libgmp.a")
    _write(root / "lib/python3.14/site-packages/x-1.0.dist-info/METADATA")
    (root / "lib/pkgconfig").mkdir()
    spec = {"argv": [f"{root}/bin/python", "-m", "ipykernel_launcher"], "language": "python"}
    _write(root / "share/jupyter/kernels/python3/kernel.json", json.dumps(spec))
    sage = {"argv": ["python", "-m", "sage.repl.ipython_kernel"], "language": "sage"}
    _write(root / "share/jupyter/kernels/sagemath/kernel.json", json.dumps(sage))
    _record(root, "python", "3.14.8", "h0", ["bin/python3.14"])
    _record(root, "gmp", "6.3.0", "h1", ["lib/libgmp.so.10.5.0", "lib/libgmp.so"])
    _write(root / "conda-meta/history", "==> 2026-10-26 <==\n")
    _write(root / "conda-meta/pinned", "gmp==6.3.0=h1\n")
    return root


def _make(base: Path, tmp_path: Path) -> Path:
    layer, alias, frozen = tmp_path / "layer", tmp_path / "alias", tmp_path / "frozen"
    layout.launchers(base, alias)
    layout.layer(base, layer, alias, frozen=frozen, revision="abc1234")
    return layer


def test_the_layer_is_a_small_environment_over_the_base(base: Path, tmp_path: Path) -> None:
    layer, alias, frozen = tmp_path / "layer", tmp_path / "alias", tmp_path / "frozen"
    assert layout.launchers(base, alias) == 3
    made = layout.layer(base, layer, alias, frozen=frozen, revision="abc1234")
    counts = (made["scripts"], made["programs"], made["libraries"], made["records"])
    assert counts == (3, 3, 3, 2)
    assert made["entries"] == sum(len(d) + len(n) for _, d, n in os.walk(layer))
    # Python scripts and kernelspecs start the layer's interpreter; other interpreters and
    # programs keep theirs.
    assert (base / "bin/pip").read_text().startswith(f"#!{alias}/bin/python3.14\n")
    assert f"'''exec' {alias}/bin/python " in (base / "bin/sage").read_text()
    assert (base / "bin/tool.pl").read_text().startswith(f"#!{base}/bin/perl")
    assert (base / "bin/elf").read_text() == "\x7fELF python"
    spec = json.loads((base / "share/jupyter/kernels/python3/kernel.json").read_text())
    assert spec["argv"][0] == f"{alias}/bin/python"
    sage = json.loads((base / "share/jupyter/kernels/sagemath/kernel.json").read_text())
    assert sage["argv"][0] == "python"
    # A virtual environment of the base's interpreter that sees the base's packages.
    config = (layer / "pyvenv.cfg").read_text().splitlines()
    assert config == [
        f"home = {base}/bin",
        "include-system-site-packages = true",
        "version = 3.14.8",
    ]
    marker = json.loads((layer / layout.LAYER_MARKER).read_text())
    assert marker == {
        "version": 1,
        "base": str(base),
        "revision": "abc1234",
        "identity": layout.base_identity(base),
    }
    # Scripts are copies, so that an upgrade rewrites the layer's; the rest are links.
    assert not (layer / "bin/pip").is_symlink()
    assert (layer / "bin/pip").read_bytes() == (base / "bin/pip").read_bytes()
    assert os.access(layer / "bin/pip", os.X_OK)
    assert os.readlink(layer / "bin/python") == str(base / "bin/python")
    assert os.readlink(layer / "bin/elf") == str(base / "bin/elf")
    assert sorted(path.name for path in (layer / "lib").iterdir()) == [
        "libgmp.so",
        "libgmp.so.10",
        "libgmp.so.10.5.0",
        "python3.14",
    ]
    assert os.readlink(layer / "lib/libgmp.so.10") == str(base / "lib/libgmp.so.10")
    assert list((layer / "lib/python3.14/site-packages").iterdir()) == []
    # Each base record names the layer's entries for its package as its files, and keeps
    # the base's time; the layer pins Python at the base's build.
    gmp = json.loads((layer / "conda-meta/gmp-6.3.0-h1.json").read_text())
    assert gmp == {
        "name": "gmp",
        "version": "6.3.0",
        "build": "h1",
        "files": ["lib/libgmp.so.10.5.0", "lib/libgmp.so"],
        "sandbox_science": "base",
    }
    python = json.loads((layer / "conda-meta/python-3.14.8-h0.json").read_text())
    assert python["files"] == ["bin/python3.14"]
    for name in ("gmp-6.3.0-h1.json", "python-3.14.8-h0.json"):
        base_time = (base / "conda-meta" / name).stat().st_mtime_ns
        assert (layer / "conda-meta" / name).stat().st_mtime_ns == base_time
    pins = (layer / "conda-meta/pinned").read_text()
    assert pins == "gmp==6.3.0=h1\npython==3.14.8=h0\n"
    assert (layer / "conda-meta/history").exists()
    # The frozen trees' manifest, at the version an older worker refuses, with no trees.
    manifest = json.loads((frozen / layout.MANIFEST).read_text())
    assert (manifest["version"], manifest["trees"]) == (2, [])
    owner = os.getuid()
    problems = layout.check_layer(base, layer, alias)
    # Run as another user than root, the base's ownership is all the check refuses.
    assert problems == ([] if owner == 0 else [f"{base} is writable by others than root"])


def test_the_base_identity_follows_its_packages_not_their_times(base: Path) -> None:
    before = layout.base_identity(base)
    os.utime(base / "conda-meta/gmp-6.3.0-h1.json", ns=(1, 1))
    assert layout.base_identity(base) == before
    _record(base, "mpfr", "4.2.1", "h2", [])
    assert layout.base_identity(base) != before


@pytest.mark.parametrize(
    "damage",
    [
        "marker",
        "home",
        "program",
        "script",
        "library",
        "record",
        "time",
        "pins",
        "packages",
        "launcher",
        "pkgs",
    ],
)
def test_the_layer_check_finds_what_is_wrong(base: Path, tmp_path: Path, damage: str) -> None:
    layer = _make(base, tmp_path)
    alias = tmp_path / "alias"
    expected = {
        "marker": "does not name",
        "home": "lacks 'home",
        "program": "is not a link to the base's bin entry",
        "script": "is not a copy of the base's script",
        "library": "is not a link to the base's lib entry",
        "record": "is not the base's record",
        "time": "is not the base's record",
        "pins": "differs from the base's pins",
        "packages": "has packages of its own",
        "launcher": "starts the base's interpreter",
        "pkgs": "is not empty",
    }[damage]
    if damage == "marker":
        marker = json.loads((layer / layout.LAYER_MARKER).read_text())
        (layer / layout.LAYER_MARKER).write_text(json.dumps({**marker, "identity": "0" * 64}))
    elif damage == "home":
        (layer / "pyvenv.cfg").write_text("home = /elsewhere/bin\n")
    elif damage == "program":
        (layer / "bin/elf").unlink()
    elif damage == "script":
        (layer / "bin/pip").unlink()
        (layer / "bin/pip").symlink_to(base / "bin/pip")
    elif damage == "library":
        (layer / "lib/libgmp.so.10").unlink()
        (layer / "lib/libgmp.so.10").symlink_to("/elsewhere/libgmp.so.10")
    elif damage == "record":
        (layer / "conda-meta/gmp-6.3.0-h1.json").write_text('{"name": "gmp"}')
    elif damage == "time":
        os.utime(layer / "conda-meta/gmp-6.3.0-h1.json", ns=(1, 1))
    elif damage == "pins":
        (layer / "conda-meta/pinned").write_text("gmp==6.3.0=h1\n")
    elif damage == "packages":
        _write(layer / "lib/python3.14/site-packages/y.py")
    elif damage == "launcher":
        _write(base / "bin/late", f"#!{base}/bin/python3.14\n")
        shutil.copyfile(base / "bin/late", layer / "bin/late")
    else:
        _write(base / "pkgs/x.conda")
    problems = layout.check_layer(base, layer, alias)
    assert any(expected in problem for problem in problems), problems


def test_the_worker_restores_the_layer_as_the_build_wrote_it(base: Path, tmp_path: Path) -> None:
    """provisioning.py's slim records, layer entries, repair and base identity are the
    build's: a record and entries the worker writes back hold what the build wrote, at the
    time it gives every copy, so the package fingerprint does not move."""
    from sandbox_science.worker import provisioning

    layer = _make(base, tmp_path)
    for name in ("python-3.14.8-h0.json", "gmp-6.3.0-h1.json"):
        record = json.loads((base / "conda-meta" / name).read_text())
        assert provisioning.slim_record(base, record) == layout.slim(base, record)
    site = str(base / "lib/python3.14/site-packages")
    places = provisioning.Places(
        str(layer / "conda-meta"), (), None, str(base / "conda-meta"), (site,)
    )
    assert provisioning.base_identity(places) == layout.base_identity(base)
    before = provisioning.fingerprint(places)

    def records() -> dict[str, tuple[bytes, int]]:
        found = (layer / "conda-meta").glob("*.json")
        return {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in found}

    written = records()
    # A failed transaction took gmp's record and its entries.
    (layer / "conda-meta/gmp-6.3.0-h1.json").unlink()
    for name in ("libgmp.so", "libgmp.so.10.5.0"):
        (layer / "lib" / name).unlink()
    assert provisioning.repair_layer(layer, base) == ["gmp"]
    restored = records()
    assert {name: data for name, (data, _) in restored.items()} == {
        name: data for name, (data, _) in written.items()
    }
    assert restored["gmp-6.3.0-h1.json"][1] == provisioning.COPY_TIME
    assert os.readlink(layer / "lib/libgmp.so") == str(base / "lib/libgmp.so")
    assert provisioning.fingerprint(places) == before
    assert layout.check_layer(base, layer, tmp_path / "alias") in (
        [],
        [f"{base} is writable by others than root"],
    )


def _package(
    base: Path, name: str, version: str, *, script: bool = False, library: bool = False
) -> None:
    """A Python package in the base: its distribution, maybe a script and a library."""
    site = f"lib/python3.14/site-packages/{name}-{version}.dist-info"
    _write(base / site / "METADATA", f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")
    _write(base / site / "INSTALLER", "conda\n")
    files = [f"{site}/METADATA"]
    if script:
        _write(base / f"bin/{name}-tool", f"#!/opt/sandbox-science/bin/python3.14\n# {version}\n")
        (base / f"bin/{name}-tool").chmod(0o755)
        files.append(f"bin/{name}-tool")
    if library:
        _write(base / f"lib/lib{name}.so.{version}")
        files.append(f"lib/lib{name}.so.{version}")
    _record(base, name, version, "0", files)


def _distribution(base: Path, name: str, version: str, script: str, line: str) -> None:
    """A distribution pip installed into the base, with a script in ``bin`` its ``RECORD``
    names and no Conda record of its own (g6k's, in crypto-base)."""
    site = f"lib/python3.14/site-packages/{name}-{version}.dist-info"
    _write(base / site / "METADATA", f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")
    _write(base / site / "INSTALLER", "pip\n")
    _write(base / f"bin/{script}", f"#!/opt/sandbox-science/bin/python3.14\n{line}\n")
    (base / f"bin/{script}").chmod(0o755)
    rows = [f"../../../bin/{script},sha256=x,1", f"{name}-{version}.dist-info/METADATA,sha256=y,2"]
    _write(base / site / "RECORD", "".join(f"{row}\n" for row in rows))


def _fingerprint(layer: Path, base: Path) -> str:
    """The package fingerprint, in a process of its own: provisioning remembers a base's
    identity and times for the life of a process, as the base cannot change under it."""
    code = (
        "import sys\n"
        "from sandbox_science.worker import provisioning as p\n"
        f"site = {str(base / 'lib/python3.14/site-packages')!r}\n"
        f"places = p.Places({str(layer / 'conda-meta')!r}, "
        f"({str(layer / 'lib/python3.14/site-packages')!r},), None, "
        f"{str(base / 'conda-meta')!r}, (site,))\n"
        "print(p.fingerprint(places), p.base_identity(places))\n"
    )
    found = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    ).stdout.split()
    return found[0] + " " + found[1]


def test_a_new_base_under_a_kept_layer_replaces_its_copies(base: Path, tmp_path: Path) -> None:
    """The image is rebuilt under a kept workspace: sympy goes up, oldpkg goes, newpkg comes,
    pygments too; the layer had upgraded pygments itself and installed toolz, which needs
    oldpkg. The layer's copies become the new base's, its own packages stay, nothing dangles,
    and the lockfile says what conda-meta and importlib.metadata say."""
    from sandbox_science.worker import provisioning

    _package(base, "sympy", "1.14.0", script=True)
    _package(base, "oldpkg", "1.0", script=True, library=True)
    _package(base, "pygments", "2.21.0", script=True)
    layer = _make(base, tmp_path)
    assert (layer / "bin/oldpkg-tool").is_file()
    assert (layer / "lib/liboldpkg.so.1.0").is_symlink()
    # The layer's own upgrade of pygments, as micromamba leaves it, and its own toolz.
    copy = json.loads((layer / "conda-meta/pygments-2.21.0-0.json").read_text())
    for relative in copy["files"]:
        (layer / relative).unlink()
    (layer / "conda-meta/pygments-2.21.0-0.json").unlink()
    _package(layer, "pygments", "2.18.0", script=True)
    record = json.loads((layer / "conda-meta/pygments-2.18.0-0.json").read_text())
    _package(layer, "toolz", "1.0")
    toolz = layer / "conda-meta/toolz-1.0-0.json"
    toolz.write_text(json.dumps({**json.loads(toolz.read_text()), "depends": ["oldpkg >=1"]}))
    assert provisioning.BASE_RECORD not in record
    before = _fingerprint(layer, base)
    # The rebuilt image: another base at the same path, with new times.
    rebuilt = tmp_path / "rebuilt"
    shutil.copytree(base, rebuilt, symlinks=True)
    shutil.rmtree(base)
    rebuilt.rename(base)
    for path in (base / "conda-meta").glob("sympy-*"):
        path.unlink()
    for path in (base / "conda-meta").glob("oldpkg-*"):
        path.unlink()
    for path in (base / "conda-meta").glob("pygments-*"):
        path.unlink()
    shutil.rmtree(base / "lib/python3.14/site-packages/sympy-1.14.0.dist-info")
    shutil.rmtree(base / "lib/python3.14/site-packages/oldpkg-1.0.dist-info")
    shutil.rmtree(base / "lib/python3.14/site-packages/pygments-2.21.0.dist-info")
    for name in ("bin/sympy-tool", "bin/oldpkg-tool", "lib/liboldpkg.so.1.0", "bin/pygments-tool"):
        (base / name).unlink()
    _package(base, "sympy", "1.15.0", script=True)
    _package(base, "newpkg", "2.0", script=True, library=True)
    _package(base, "pygments", "2.22.0", script=True)
    identity = layout.base_identity(base)
    sites = [
        str(layer / "lib/python3.14/site-packages"),
        str(base / "lib/python3.14/site-packages"),
    ]
    places = provisioning.Places(
        str(layer / "conda-meta"), (sites[0],), None, str(base / "conda-meta"), (sites[1],)
    )
    assert provisioning.rebase_layer(places, identity, "rev-2") is True
    rebased = provisioning.layer_move(places)
    assert rebased is not None
    assert sorted(rebased["notes"]) == [
        "pygments 2.18.0, installed in the layer, stays over the new base's 2.22.0",
        "toolz 1.0, installed in the layer, needs oldpkg >=1, which neither the layer nor the"
        " new base has",
    ]
    # A start that moved nothing reports the move all the same, until the layer changes.
    assert provisioning.rebase_layer(places, identity, "rev-2") is False
    assert provisioning.layer_move(places) == rebased
    marker = json.loads((layer / layout.LAYER_MARKER).read_text())
    assert (marker["identity"], marker["revision"]) == (identity, "rev-2")
    # Copies follow the new base; the layer's own packages keep their records and files.
    names = sorted(path.name for path in (layer / "conda-meta").glob("*.json"))
    assert names == [
        "gmp-6.3.0-h1.json",
        "newpkg-2.0-0.json",
        "pygments-2.18.0-0.json",
        "python-3.14.8-h0.json",
        "sympy-1.15.0-0.json",
        "toolz-1.0-0.json",
    ]
    assert (layer / "bin/sympy-tool").read_text().endswith("# 1.15.0\n")
    assert (layer / "bin/pygments-tool").read_text().endswith("# 2.18.0\n")
    assert (layer / "bin/newpkg-tool").is_file()
    assert os.readlink(layer / "lib/libnewpkg.so.2.0") == str(base / "lib/libnewpkg.so.2.0")
    assert not (layer / "bin/oldpkg-tool").exists()
    dangling = [
        path
        for folder in ("bin", "lib")
        for path in (layer / folder).iterdir()
        if path.is_symlink() and not path.exists()
    ]
    assert dangling == []
    # The lockfile is what conda-meta and importlib.metadata say.
    lockfile = provisioning.lockfile(places)
    conda = {item["name"]: item["version"] for item in lockfile["conda"]}
    records = {
        json.loads(path.read_text())["name"]: json.loads(path.read_text())["version"]
        for path in (layer / "conda-meta").glob("*.json")
    }
    assert conda == records
    assert [item["name"] for item in lockfile["pip"]] == ["x"]  # the base's, by pip
    found: dict[str, str] = {}
    for distribution in importlib.metadata.distributions(path=sites):
        name = distribution.metadata.get("Name")
        if name:  # the stand-in base's x-1.0 has no real metadata
            found.setdefault(name, str(distribution.metadata.get("Version")))
    assert {name: found[name] for name in ("sympy", "pygments", "newpkg", "toolz")} == {
        name: conda[name] for name in ("sympy", "pygments", "newpkg", "toolz")
    }
    assert "oldpkg" not in found
    # The layer's own half of the fingerprint did not move; the base's did.
    after = _fingerprint(layer, base)
    assert after[:16] == before[:16]
    assert after[16:32] != before[16:32]
    assert after.split()[1] == identity


def _places(base: Path, layer: Path) -> provisioning_module.Places:
    """The places an executor in the image builds for its layer (Places.here)."""
    from sandbox_science.worker import provisioning

    return provisioning.Places(
        str(layer / "conda-meta"),
        (str(layer / "lib/python3.14/site-packages"),),
        None,
        str(base / "conda-meta"),
        (str(base / "lib/python3.14/site-packages"),),
    )


def _places_source(base: Path, layer: Path) -> str:
    """``_places`` as a line of source, for a mover in another process."""
    return (
        f"p.Places({str(layer / 'conda-meta')!r}, "
        f"({str(layer / 'lib/python3.14/site-packages')!r},), None, "
        f"{str(base / 'conda-meta')!r}, ({str(base / 'lib/python3.14/site-packages')!r},))"
    )


def _kept_layer_on_rebuilt_base(base: Path, tmp_path: Path) -> tuple[Path, str]:
    """A layer made on the base, then the image is rebuilt (sympy goes up, newpkg comes)
    at the same path; returns the layer and the rebuilt base's identity. The base as the
    layer was made over it stays at ``tmp_path / "old-base"``."""
    _package(base, "sympy", "1.14.0", script=True)
    layer = _make(base, tmp_path)
    shutil.copytree(base, tmp_path / "old-base", symlinks=True)
    rebuilt = tmp_path / "rebuilt"
    shutil.copytree(base, rebuilt, symlinks=True)
    shutil.rmtree(base)
    rebuilt.rename(base)
    for path in (base / "conda-meta").glob("sympy-*"):
        path.unlink()
    shutil.rmtree(base / "lib/python3.14/site-packages/sympy-1.14.0.dist-info")
    (base / "bin/sympy-tool").unlink()
    _package(base, "sympy", "1.15.0", script=True)
    _package(base, "newpkg", "2.0", script=True)
    return layer, layout.base_identity(base)


def _kept_pair(base: Path, root: Path) -> tuple[Path, Path, str]:
    """As ``_kept_layer_on_rebuilt_base``, on a base of its own under ``root``, so that a test
    can make more than one: the base, the layer and the rebuilt base's identity."""
    root.mkdir(parents=True)
    own = root / "base"
    shutil.copytree(base, own, symlinks=True)
    layer, identity = _kept_layer_on_rebuilt_base(own, root)
    return own, layer, identity


def test_a_mover_waits_for_the_one_moving_the_layer_and_then_finds_it_moved(
    base: Path, tmp_path: Path
) -> None:
    """The layer's lock: a second starter does not touch the layer while the first holds the
    lock, and when it gets the lock the layer is over the new base, so it moves nothing."""
    from sandbox_science.worker import provisioning

    layer, identity = _kept_layer_on_rebuilt_base(base, tmp_path)
    old = json.loads((layer / layout.LAYER_MARKER).read_text())["identity"]
    outcome: list[object] = []
    with provisioning.layer_lock(layer):
        places = _places(base, layer)
        mover = threading.Thread(
            target=lambda: outcome.append(provisioning.rebase_layer(places, identity, "rev-2"))
        )
        mover.start()
        mover.join(0.5)  # a mover that did not wait would have finished by now
        assert mover.is_alive()
        assert outcome == []
        assert json.loads((layer / layout.LAYER_MARKER).read_text())["identity"] == old
        # The holder moves the layer meanwhile (it takes the same lock in another process in
        # production, so the lock is not re-entered here).
        provisioning._move_layer(places, layer, base, identity, "rev-2")
    mover.join(30)
    assert not mover.is_alive()
    assert outcome == [False]
    assert json.loads((layer / layout.LAYER_MARKER).read_text())["identity"] == identity


def test_two_processes_moving_a_layer_at_once_move_it_once(base: Path, tmp_path: Path) -> None:
    """Two starters on one workspace (such as after a restart) both see the old base's marker
    and start together: one moves the layer and reports it, the other waits and reports
    nothing, and the layer is whole."""
    layer, identity = _kept_layer_on_rebuilt_base(base, tmp_path)
    gate = tmp_path / "go"
    code = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from sandbox_science.worker import provisioning as p\n"
        f"while not Path({str(gate)!r}).exists():\n"
        "    time.sleep(0.001)\n"
        f"found = p.rebase_layer({_places_source(base, layer)}, {identity!r}, 'rev-2')\n"
        "print('moved' if found else 'nothing')\n"
    )
    movers = [
        subprocess.Popen(
            [sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        for _ in range(2)
    ]
    gate.write_text("go")
    results = [mover.communicate(timeout=120) for mover in movers]
    assert [mover.returncode for mover in movers] == [0, 0], results
    assert sorted(out.strip() for out, _ in results) == ["moved", "nothing"]
    assert json.loads((layer / layout.LAYER_MARKER).read_text())["identity"] == identity
    assert (layer / "bin/sympy-tool").read_text().endswith("# 1.15.0\n")
    assert (layer / "bin/newpkg-tool").is_file()


def test_a_mover_that_waits_too_long_says_so_and_leaves_the_layer(
    base: Path, tmp_path: Path
) -> None:
    from sandbox_science.worker import provisioning

    layer, identity = _kept_layer_on_rebuilt_base(base, tmp_path)
    places = _places(base, layer)
    before = (layer / layout.LAYER_MARKER).read_text()
    with provisioning.layer_lock(layer):
        with pytest.raises(provisioning.LayerLockError, match=r"moving .* onto a new base") as info:
            provisioning.rebase_layer(places, identity, "rev-2", wait=0.2)
        assert isinstance(info.value, OSError)  # the executor reports it and goes on
    assert (layer / layout.LAYER_MARKER).read_text() == before
    # Free again: the layer moves.
    assert provisioning.rebase_layer(places, identity, "rev-2", wait=0.2) is True


@pytest.mark.parametrize(
    "shape", ["a directory", "a link", "a link to a directory", "a socket", "no permissions"]
)
def test_the_lock_is_made_afresh_when_something_else_is_at_its_path(
    base: Path, tmp_path: Path, shape: str
) -> None:
    """The lock is the move's one path outside the layer, in the workspace research code
    writes: it can delete the file, as docs/IMAGES.md says, and it can put something else
    there that no sweep in the layer reaches. Whatever that is, the move happens and the lock
    is a regular file again; what research code only took the permissions from keeps its
    inode, which another starter may hold."""
    import socket

    from sandbox_science.worker import provisioning

    own, layer, identity = _kept_pair(base, tmp_path / "lock")
    path = layer.with_name(f"{layer.name}.lock")
    beside: Path | None = None
    if shape == "a directory":
        (path / "sub").mkdir(parents=True)
        _write(path / "sub/held")
    elif shape == "a link":
        path.symlink_to(path)  # its own target: O_NOFOLLOW would not follow it anyway
    elif shape == "a link to a directory":
        path.symlink_to(layer)  # is_dir(), so a clearing meant for a directory would loop
    elif shape == "a socket":
        with socket.socket(socket.AF_UNIX) as held:
            held.bind(str(path))
    else:
        _write(path, "")
        path.chmod(0o000)
        # Hold the file itself, not its number: a file system hands the number of a file it
        # has just freed straight back to the next O_CREAT, so comparing numbers would pass
        # about three runs in five for an unlink and a fresh file in its place. A second link
        # to the inode cannot survive that, and ``st_nlink`` says so.
        beside = path.with_name("held-by-another-starter")
        os.link(path, beside)
    assert provisioning.rebase_layer(_places(own, layer), identity, "rev-2") is True
    assert path.is_file()
    assert not path.is_symlink()
    assert provisioning.layer_move(_places(own, layer)) is not None
    if beside is not None:
        assert path.stat().st_nlink == 2
        assert os.path.samefile(path, beside)


def test_a_lock_path_that_cannot_be_cleared_is_reported_as_it_is(
    base: Path, tmp_path: Path
) -> None:
    """What the lock's own path cannot be made openable by is raised as it is, after the wait,
    naming that path: the start reports it, the layer stays over its old base, and the next
    start tries again (executor.rebase)."""
    from sandbox_science.worker import provisioning

    own, layer, identity = _kept_pair(base, tmp_path / "held-lock")
    path = layer.with_name(f"{layer.name}.lock")
    path.mkdir()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(provisioning, "_clear", lambda target: None)  # as if it could not be
        with pytest.raises(IsADirectoryError) as info:
            provisioning.rebase_layer(_places(own, layer), identity, "rev-2", wait=0.2)
    assert str(path) in str(info.value)
    assert provisioning.over_another_base(layer, identity) is True
    assert provisioning.rebase_layer(_places(own, layer), identity, "rev-2") is True


def test_a_layer_already_over_the_base_takes_no_lock(base: Path, tmp_path: Path) -> None:
    from sandbox_science.worker import provisioning

    layer = _make(base, tmp_path)
    identity = layout.base_identity(base)
    with provisioning.layer_lock(layer):
        assert provisioning.rebase_layer(_places(base, layer), identity, "rev-2", wait=0.2) is False


def _record_of(path: Path) -> dict[str, list[str]]:
    try:
        found = json.loads(path.read_text())
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def _tree(base: Path, layer: Path) -> dict[str, object]:
    """The layer as a move leaves it: each entry by name, with what makes it that entry, and
    with its own paths stood in for, so that two pairs of a base and a layer compare. The
    times of the layer's own files are its own; a copy of a base record has ``COPY_TIME``.
    The marker's record of the move is left out: it holds halves of the fingerprint, which
    count the layer's path."""
    from sandbox_science.worker import provisioning

    def stood_in(text: str) -> str:
        return text.replace(str(base), "<base>").replace(str(layer), "<layer>")

    found: dict[str, object] = {}
    for directory, folders, names in os.walk(layer):
        folders.sort()
        for name in sorted([*folders, *names]):
            path = Path(directory) / name
            relative = str(path.relative_to(layer))
            if path.is_symlink():
                found[relative] = stood_in(os.readlink(path))
            elif path.is_dir():
                found[relative] = "directory"
            elif relative == layout.LAYER_MARKER:
                marker = json.loads(path.read_text())
                found[relative] = {
                    key: stood_in(str(value)) for key, value in marker.items() if key != "moved"
                }
            else:
                record = relative.startswith("conda-meta/") and relative.endswith(".json")
                time = path.stat().st_mtime_ns if record else None
                data = stood_in(path.read_text(errors="replace"))
                found[relative] = (data, os.access(path, os.X_OK), time)
    assert provisioning.COPY_TIME in {
        value[2] for value in found.values() if isinstance(value, tuple)
    }
    return found


def _moved(base: Path, layer: Path, identity: str, *, through: str = "", at: int = 0) -> str:
    """Move the layer in another process, as a start does, and return its output. ``through``
    is source run before the move, to make it fail; ``at`` SIGKILLs the process at that file
    operation on the layer, and 0 counts them instead (the count is the last line)."""
    code = (
        "import json, os, signal, sys\n"
        "from sandbox_science.worker import provisioning as p\n"
        f"places = {_places_source(base, layer)}\n"
        "seen = 0\n"
        "WRITES = ('os.remove', 'os.rename', 'os.symlink', 'os.utime', 'os.mkdir', 'os.chmod',"
        " 'tempfile.mkstemp')\n"
        "def watch(event, args):\n"
        "    global seen\n"
        "    if event in WRITES or (event == 'open' and isinstance(args[2], int)"
        " and args[2] & (os.O_WRONLY | os.O_RDWR)):\n"
        f"        if any(isinstance(a, (str, os.PathLike)) and {str(layer)!r} in os.fspath(a)"
        " for a in args):\n"
        "            seen += 1\n"
        f"            if seen == {at}:\n"
        "                os.kill(os.getpid(), signal.SIGKILL)\n"
        f"{through}\n"
        "sys.addaudithook(watch)\n"
        f"moved = p.rebase_layer(places, {identity!r}, 'rev-2')\n"
        "print(json.dumps({'moved': moved, 'operations': seen}))\n"
    )
    found = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    if at == 0 and not through:
        assert found.returncode == 0, found.stderr
    return found.stdout.strip()


def test_the_layers_lock_lies_beside_it_where_a_link_in_a_read_only_directory_names_it(
    base: Path, tmp_path: Path
) -> None:
    """The image's shape: the interpreter's prefix is a link in a directory nobody can write
    (/opt/sandbox-science -> /sandbox/.sandbox-science-prefix). The lock goes beside the
    layer's own directory, and the layer's path is used as it was given, which the records,
    the copied scripts and their shebangs keep."""
    from sandbox_science.worker import provisioning

    base, layer, identity = _kept_pair(base, tmp_path / "real-shape")
    read_only = tmp_path / "opt"
    read_only.mkdir()
    link = read_only / "sandbox-science"
    link.symlink_to(layer)
    read_only.chmod(0o555)
    try:
        places = _places(base, link)
        assert provisioning.rebase_layer(places, identity, "rev-2") is True
        assert (layer.parent / f"{layer.name}.lock").is_file()
        assert list(read_only.iterdir()) == [link]  # nothing was written beside the link
        record = json.loads((layer / "conda-meta/sympy-1.15.0-0.json").read_text())
        assert record["files"] == ["bin/sympy-tool"]
        # What the move writes names the layer as it was given, never where the link points.
        assert (link / "bin/sympy-tool").read_text().endswith("# 1.15.0\n")
        assert os.readlink(link / "bin/python") == str(base / "bin/python")
        assert f"home = {base}/bin" in (layer / "pyvenv.cfg").read_text()
        assert provisioning.layer_move(places) is not None
    finally:
        read_only.chmod(0o755)


def test_a_layer_seeded_without_the_images_times_moves_once_and_says_how_it_read(
    base: Path, tmp_path: Path
) -> None:
    """A workspace seeded file by file (OpenShell's init container) holds the image's copies
    with the seed's times, which the fingerprint cannot tell from the layer's own packages.
    The move settles them, and reports the halves it found, so that the worker knows the
    packages it recorded; a start that moves nothing reports them too."""
    from sandbox_science.worker import provisioning

    kept, layer, identity = _kept_pair(base, tmp_path / "seeded")
    old = tmp_path / "seeded" / "old-base"
    for path in (layer / "conda-meta").glob("*.json"):
        os.utime(path, ns=(10**18, 10**18))  # a seed keeps no times
    # Over the base it was seeded from, such a layer still reads the same at every start.
    settled = _places(old, layer)
    seeded = provisioning.fingerprint(settled)
    assert provisioning.over_another_base(layer, layout.base_identity(old)) is False
    assert provisioning.fingerprint(settled) == seeded
    places = _places(kept, layer)
    before = provisioning.fingerprint(places)
    assert provisioning.rebase_layer(places, identity, "rev-2") is True
    move = provisioning.layer_move(places)
    assert move is not None
    assert move["before"] == [before[:16]]
    after = provisioning.fingerprint(places)
    assert after[:16] != before[:16]
    assert after[16:] == identity[:16]
    # The layer is settled: another start over the same base reads it the same.
    assert provisioning.rebase_layer(places, identity, "rev-2") is False
    assert provisioning.fingerprint(places) == after
    assert provisioning.layer_move(places) == move


def test_a_move_the_layers_own_packages_outlived_is_no_longer_reported(
    base: Path, tmp_path: Path
) -> None:
    """The report stands for the packages the move found. Once the layer's own packages
    change, the worker has seen that change itself, and the move is old news."""
    from sandbox_science.worker import provisioning

    base, layer, identity = _kept_pair(base, tmp_path / "outlived")
    places = _places(base, layer)
    assert provisioning.rebase_layer(places, identity, "rev-2") is True
    assert provisioning.layer_move(places) is not None
    _package(layer, "toolz", "1.0")
    assert provisioning.layer_move(places) is None


def test_a_move_stopped_at_any_step_leaves_a_layer_the_next_start_finishes(
    base: Path, tmp_path: Path
) -> None:
    """Every step of the move is taken again by the next start: a failure at any one of them
    leaves a layer that still starts, and the next start reaches the same layer as a move
    that nothing interrupted."""
    from sandbox_science.worker import provisioning

    whole_base, whole, identity = _kept_pair(base, tmp_path / "whole")
    assert provisioning.rebase_layer(_places(whole_base, whole), identity, "rev-2") is True
    wanted = _tree(whole_base, whole)
    for step in ("_begin_move", "_write_copy", "_make_entry", "_write_marker", "_replace"):
        own, layer, identity = _kept_pair(base, tmp_path / step)
        places = _places(own, layer)
        for count in (1, 2, 3):
            failing = (
                f"calls = []\n"
                f"real = p.{step}\n"
                f"def fail(*args, **fields):\n"
                f"    calls.append(1)\n"
                f"    if len(calls) == {count}:\n"
                f"        raise OSError(28, 'no space left on device')\n"
                f"    return real(*args, **fields)\n"
                f"p.{step} = fail\n"
            )
            found = _moved(own, layer, identity, through=failing)
            assert found == "" or "moved" in found  # it failed, or that call never came
            assert os.path.lexists(layer / "bin/python"), f"{step} {count} left no interpreter"
        # Whether the failure stopped the move or came too late to, the next start reaches
        # the layer that an uninterrupted move leaves.
        provisioning.rebase_layer(places, identity, "rev-2")
        assert provisioning.over_another_base(layer, identity) is False
        assert _tree(own, layer) == wanted
        assert provisioning.layer_move(places) is not None


@pytest.mark.slow
def test_a_move_killed_at_any_point_leaves_a_layer_the_next_start_finishes(
    base: Path, tmp_path: Path
) -> None:
    """A start the daemon gives up on is killed outright, at any point of the move: the next
    start finishes it, and never finds the interpreter missing."""
    from sandbox_science.worker import provisioning

    whole_base, whole, identity = _kept_pair(base, tmp_path / "whole")
    assert provisioning.rebase_layer(_places(whole_base, whole), identity, "rev-2") is True
    wanted = _tree(whole_base, whole)
    counted, count_layer, count_identity = _kept_pair(base, tmp_path / "count")
    total = json.loads(_moved(counted, count_layer, count_identity))
    assert total["moved"] is True
    for point in range(1, int(total["operations"]) + 1):
        own, layer, identity = _kept_pair(base, tmp_path / f"kill-{point}")
        places = _places(own, layer)
        assert _moved(own, layer, identity, at=point) == ""  # killed before it could report
        assert os.path.lexists(layer / "bin/python")
        assert provisioning.rebase_layer(places, identity, "rev-2") is True
        assert _tree(own, layer) == wanted


def test_the_old_image_again_after_a_cut_short_move_takes_the_layer_back(
    base: Path, tmp_path: Path
) -> None:
    """A move that did not finish leaves the layer over neither base. Should the deployment
    go back to the image it came from, the next start there moves it back, whole."""
    from sandbox_science.worker import provisioning

    own, layer, identity = _kept_pair(base, tmp_path / "rollback")
    old = tmp_path / "rollback" / "old-base"
    old_identity = json.loads((layer / layout.LAYER_MARKER).read_text())["identity"]
    assert old_identity == layout.base_identity(old)
    counted, count_layer, count_identity = _kept_pair(base, tmp_path / "count")
    total = int(json.loads(_moved(counted, count_layer, count_identity))["operations"])
    assert _moved(own, layer, identity, at=total // 2) == ""
    # The layer is over neither base now, and says so: the next start works through it.
    assert provisioning.over_another_base(layer, old_identity) is True
    assert provisioning.over_another_base(layer, identity) is True
    places = _places(old, layer)
    assert provisioning.rebase_layer(places, old_identity, "rev-1") is True
    assert json.loads((layer / layout.LAYER_MARKER).read_text())["identity"] == old_identity
    assert (layer / "bin/sympy-tool").read_text().endswith("# 1.14.0\n")
    assert not (layer / "bin/newpkg-tool").exists()
    assert sorted(path.name for path in (old / "conda-meta").glob("*.json")) == sorted(
        path.name for path in (layer / "conda-meta").glob("*.json")
    )


def test_a_hand_written_program_and_a_malformed_record_do_not_stop_a_move(
    base: Path, tmp_path: Path
) -> None:
    """Research code may put anything in the layer: a program of its own where the base has
    one, and records no reader can parse. The move leaves both, and moves the rest."""
    from sandbox_science.worker import provisioning

    base, layer, identity = _kept_pair(base, tmp_path / "by-hand")
    (layer / "bin/sage").write_text("#!/bin/sh\necho mine\n")  # over the base's script
    (layer / "conda-meta/broken.json").write_text("{not json")
    (layer / "conda-meta/other-1.0-0.json").write_text(json.dumps([1, 2]))
    places = _places(base, layer)
    assert provisioning.rebase_layer(places, identity, "rev-2") is True
    assert (layer / "bin/sage").read_text() == "#!/bin/sh\necho mine\n"
    assert (layer / "conda-meta/broken.json").read_text() == "{not json"
    assert (layer / "bin/sympy-tool").read_text().endswith("# 1.15.0\n")
    # No record claims what research code put there, so no later move or repair replaces it.
    records = [_record_of(path) for path in (layer / "conda-meta").glob("*.json")]
    assert "bin/sage" not in [name for record in records for name in record.get("files", [])]
    assert json.loads((layer / "conda-meta/python-3.14.8-h0.json").read_text())["files"] == [
        "bin/python3.14"
    ]


def test_what_no_record_of_the_layers_claims_stays_and_the_move_says_so(
    base: Path, tmp_path: Path
) -> None:
    """A researcher patches a tool in the environment's ``bin``. A base distribution's
    ``RECORD`` says what the base holds, never what the layer's entry of that name is, so a
    file no record of the layer's own claims is the layer's: it stays, and the move notes that
    this image's own file of that name is not what runs. An entry a copy of a base record
    claims is that package's, and follows it."""
    from sandbox_science.worker import provisioning

    _package(base, "sympy", "1.14.0", script=True)
    _distribution(base, "g6k", "0.1.2", "bkz.py", "bkz_tour()")
    layer = _make(base, tmp_path)
    # The image copies every script in the base's bin, those no Conda record owns included.
    assert (layer / "bin/bkz.py").is_file()
    for name in ("bkz.py", "sympy-tool"):
        path = layer / "bin" / name
        path.write_bytes(path.read_bytes() + f"# my own change to {name}\n".encode())
    mine = (layer / "bin/bkz.py").read_bytes()
    # The image is rebuilt, with newer versions of both.
    rebuilt = tmp_path / "rebuilt"
    shutil.copytree(base, rebuilt, symlinks=True)
    shutil.rmtree(base)
    rebuilt.rename(base)
    for path in (base / "conda-meta").glob("sympy-*"):
        path.unlink()
    shutil.rmtree(base / "lib/python3.14/site-packages/sympy-1.14.0.dist-info")
    shutil.rmtree(base / "lib/python3.14/site-packages/g6k-0.1.2.dist-info")
    (base / "bin/sympy-tool").unlink()
    _package(base, "sympy", "1.15.0", script=True)
    _distribution(base, "g6k", "0.1.3", "bkz.py", "bkz_tour_again()")
    places = _places(base, layer)
    assert provisioning.rebase_layer(places, layout.base_identity(base), "rev-2") is True
    move = provisioning.layer_move(places)
    assert move is not None
    assert (layer / "bin/bkz.py").read_bytes() == mine
    assert move["notes"] == [
        "bin/bkz.py, which no record of the layer's claims, stays: this image's own file of"
        " that name is not what runs"
    ]
    # sympy's script is the layer's copy of a base package's, which the copy's record names:
    # it follows that package, or the record would name a version that is not what runs.
    assert (layer / "bin/sympy-tool").read_text().endswith("# 1.15.0\n")
    # A ``RECORD`` the workspace writes for that same entry buys the note, not silence: no copy
    # of a base record claims bin/bkz.py, so the loop that makes the shadowing note passes over
    # it once a RECORD in the layer claims it, and the note is made for the claim instead.
    site = layer / "lib/python3.14/site-packages/mine-1.0.dist-info"
    _write(site / "METADATA", "Metadata-Version: 2.1\nName: mine\nVersion: 1.0\n")
    _write(site / "INSTALLER", "pip\n")
    _write(site / "RECORD", "../../../bin/bkz.py,sha256=x,1\nmine-1.0.dist-info/RECORD,,\n")
    shutil.rmtree(base / "lib/python3.14/site-packages/g6k-0.1.3.dist-info")
    _distribution(base, "g6k", "0.1.4", "bkz.py", "bkz_tour_once_more()")
    assert provisioning.rebase_layer(places, layout.base_identity(base), "rev-3") is True
    move = provisioning.layer_move(places)
    assert move is not None
    assert (layer / "bin/bkz.py").read_bytes() == mine
    assert move["notes"] == [
        "bin/bkz.py, which a distribution installed in the layer claims, stays: this image's"
        " own file of that name is not what runs"
    ]
    shutil.rmtree(site)
    # A base that dropped the distribution altogether leaves the script as it is, as before.
    shutil.rmtree(base / "lib/python3.14/site-packages/g6k-0.1.4.dist-info")
    (base / "bin/bkz.py").unlink()
    assert provisioning.rebase_layer(places, layout.base_identity(base), "rev-4") is True
    assert (layer / "bin/bkz.py").read_bytes() == mine


def test_an_entry_a_record_in_the_layer_claims_too_stays_and_the_move_says_so(
    base: Path, tmp_path: Path
) -> None:
    """A ``RECORD`` in the layer's own site-packages claims an entry in ``bin``, the
    interpreter's own link included, and a base package's record claims it as well. What an
    install in the layer put there is the layer's and stays, as for a genuine pip or uv
    install; a ``RECORD`` is a file in the layer like any other, so research code can write one
    itself, and what that buys it is the note, not silence. Before this the entry stayed with
    no note at all."""
    from sandbox_science.worker import provisioning

    own, layer, identity = _kept_pair(base, tmp_path / "claimed")
    site = layer / "lib/python3.14/site-packages/mine-1.0.dist-info"
    _write(site / "METADATA", "Metadata-Version: 2.1\nName: mine\nVersion: 1.0\n")
    _write(site / "INSTALLER", "pip\n")
    _write(site / "RECORD", "../../../bin/python3.14,sha256=x,1\nmine-1.0.dist-info/RECORD,,\n")
    mine = "#!/bin/sh\necho mine\n"
    (layer / "bin/python3.14").unlink()
    _write(layer / "bin/python3.14", mine)
    places = _places(own, layer)
    assert provisioning.rebase_layer(places, identity, "rev-2") is True
    move = provisioning.layer_move(places)
    assert move is not None
    assert (layer / "bin/python3.14").read_text() == mine
    assert move["notes"] == [
        "bin/python3.14, which a distribution installed in the layer claims, stays: this"
        " image's own file of that name is not what runs"
    ]
    # Where a Conda record of the layer's own claims the entry as well, that install is noted
    # by name and the entry is not noted a second time: one fact earns one note.
    own, layer, identity = _kept_pair(base, tmp_path / "installed")
    site = layer / "lib/python3.14/site-packages/mine-1.0.dist-info"
    _write(site / "METADATA", "Metadata-Version: 2.1\nName: mine\nVersion: 1.0\n")
    _write(site / "INSTALLER", "pip\n")
    _write(site / "RECORD", "../../../bin/python3.14,sha256=x,1\nmine-1.0.dist-info/RECORD,,\n")
    _write(
        layer / "conda-meta/mine-1.0-0.json",
        json.dumps(
            {
                "name": "mine",
                "version": "1.0",
                "build": "0",
                "files": ["bin/python3.14"],
                "depends": ["nothing-here 2.0"],
            }
        ),
    )
    (layer / "bin/python3.14").unlink()
    _write(layer / "bin/python3.14", mine)
    places = _places(own, layer)
    assert provisioning.rebase_layer(places, identity, "rev-2") is True
    move = provisioning.layer_move(places)
    assert move is not None
    assert (layer / "bin/python3.14").read_text() == mine
    assert move["notes"] == [
        "mine 1.0, installed in the layer, needs nothing-here 2.0, which neither the layer nor"
        " the new base has"
    ]


def test_an_entry_a_record_claims_as_a_link_into_the_base_is_swept_and_not_noted(
    base: Path, tmp_path: Path
) -> None:
    """A note says an entry stays, so it is made only for an entry that is still there when the
    move ends. Where the layer holds the entry as a link into a base path this image no longer
    has, nothing of the layer's own is there: the dangling-base-link sweep unlinks it, and the
    base's own file of that name is what runs afterwards. A note that it stays in place of this
    image's file would be wrong in both halves, so the claimed entries are guarded as the
    shadowing ones above them are.

    Measured in containers (f10a1e64 to 0cf3c22b5 on a kept workspace volume, uid 1000, a
    read-only root): a ``RECORD`` in the layer naming ``bin/bkz.py``, whose entry was a link to
    a base path that does not exist, was noted as staying and was absent from the layer after
    the move; the same for ``bin/bunzip2`` on minimal and ``bin/ESingular`` on crypto-base."""
    from sandbox_science.worker import provisioning

    own, layer, identity = _kept_pair(base, tmp_path / "dangling")
    site = layer / "lib/python3.14/site-packages/mine-1.0.dist-info"
    _write(site / "METADATA", "Metadata-Version: 2.1\nName: mine\nVersion: 1.0\n")
    _write(site / "INSTALLER", "pip\n")
    _write(site / "RECORD", "../../../bin/sympy-tool,sha256=x,1\nmine-1.0.dist-info/RECORD,,\n")
    (layer / "bin/sympy-tool").unlink()
    (layer / "bin/sympy-tool").symlink_to(own / "bin/no-such-file")
    places = _places(own, layer)
    assert provisioning.rebase_layer(places, identity, "rev-2") is True
    move = provisioning.layer_move(places)
    assert move is not None
    assert move["notes"] == []
    assert not os.path.lexists(layer / "bin/sympy-tool")
    # A file of the layer's own at that path is what the note is for: it is there afterwards.
    own, layer, identity = _kept_pair(base, tmp_path / "file")
    site = layer / "lib/python3.14/site-packages/mine-1.0.dist-info"
    _write(site / "METADATA", "Metadata-Version: 2.1\nName: mine\nVersion: 1.0\n")
    _write(site / "INSTALLER", "pip\n")
    _write(site / "RECORD", "../../../bin/sympy-tool,sha256=x,1\nmine-1.0.dist-info/RECORD,,\n")
    mine = "#!/bin/sh\necho mine\n"
    (layer / "bin/sympy-tool").unlink()
    _write(layer / "bin/sympy-tool", mine)
    places = _places(own, layer)
    assert provisioning.rebase_layer(places, identity, "rev-2") is True
    move = provisioning.layer_move(places)
    assert move is not None
    assert move["notes"] == [
        "bin/sympy-tool, which a distribution installed in the layer claims, stays: this"
        " image's own file of that name is not what runs"
    ]
    assert (layer / "bin/sympy-tool").read_text() == mine


def test_a_patched_entry_of_a_package_this_image_has_unchanged_is_noted_as_lost(
    base: Path, tmp_path: Path
) -> None:
    """A patched entry that a copy of a base record claims follows that package, so the patch
    goes. Where this image has that package as the copy names it, build and all, the base's
    file for it is the one the copy was written from, so a difference now was made in the
    layer and the move says that it is gone. Of a package the image changed it says nothing:
    the base's old file went with it, and an upgrade reads the same as a patch."""
    from sandbox_science.worker import provisioning

    _package(base, "sympy", "1.14.0", script=True)
    _package(base, "cython", "3.3.1", script=True)
    layer = _make(base, tmp_path)
    for name in ("sympy-tool", "cython-tool"):
        path = layer / "bin" / name
        path.write_bytes(path.read_bytes() + b"# the researcher's own patch\n")
    # The image is rebuilt: sympy goes up, cython is the build it was.
    rebuilt = tmp_path / "rebuilt"
    shutil.copytree(base, rebuilt, symlinks=True)
    shutil.rmtree(base)
    rebuilt.rename(base)
    for path in (base / "conda-meta").glob("sympy-*"):
        path.unlink()
    shutil.rmtree(base / "lib/python3.14/site-packages/sympy-1.14.0.dist-info")
    (base / "bin/sympy-tool").unlink()
    _package(base, "sympy", "1.15.0", script=True)
    places = _places(base, layer)
    assert provisioning.rebase_layer(places, layout.base_identity(base), "rev-2") is True
    move = provisioning.layer_move(places)
    assert move is not None
    assert move["notes"] == [
        "bin/cython-tool was not this image's copy of it and is again: a change made to it in"
        " the layer is gone"
    ]
    # Both are this image's copies again, the patch gone either way.
    for name in ("sympy-tool", "cython-tool"):
        assert (layer / "bin" / name).read_bytes() == (base / "bin" / name).read_bytes()


def test_the_move_notes_say_how_many_of_them_the_marker_leaves_out(
    base: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The marker holds as many notes as its caps allow, and the last of them says how many
    are left out: those dropped, and the one it takes the place of unless there is none to
    take. The line counting them is measured against the byte cap as well, so the marker a
    start reads is never over either cap."""
    from sandbox_science.worker import provisioning

    places = provisioning.Places(str(tmp_path / "conda-meta"), ())
    shadowing = [f"bin/t{number:02d}" for number in range(20)]
    found = provisioning._move_notes(places, {}, set(), [], shadowing)
    assert len(found) == provisioning.MAX_LAYER_NOTES
    assert found[-1] == "and 5 more such notes"  # the four dropped, and the one it replaces
    assert len(json.dumps(found)) <= provisioning.MAX_LAYER_NOTES_BYTES
    # A byte cap that admits some of the notes but not all: what is measured is the line the
    # marker holds, which is shorter than the note it replaces, and not the notes alone. Each
    # of these twenty is 106 characters, so measuring the notes alone would keep one fewer.
    monkeypatch.setattr(provisioning, "MAX_LAYER_NOTES_BYTES", 600)
    found = provisioning._move_notes(places, {}, set(), [], shadowing)
    assert len(found) == 6
    assert found[-1] == "and 15 more such notes"
    assert len(json.dumps(found)) == 576
    assert len(json.dumps(found)) <= provisioning.MAX_LAYER_NOTES_BYTES
    # And a cap too small for even that line keeps nothing, rather than one line over the cap.
    monkeypatch.setattr(provisioning, "MAX_LAYER_NOTES_BYTES", 20)
    assert provisioning._move_notes(places, {}, set(), [], shadowing[:3]) == []


def test_a_move_is_reported_though_the_layer_holds_a_record_no_reader_can_parse(
    base: Path, tmp_path: Path
) -> None:
    """The move's report is the only word the worker gets of it, so it must survive a layer
    research code has written in: a copy of a base record that no reader can parse counts as
    the layer's own until the move rewrites it, so the half the move ends on is the one it
    says it ends on."""
    from sandbox_science.worker import provisioning

    own, layer, identity = _kept_pair(base, tmp_path / "unparsed")
    (layer / "conda-meta/gmp-6.3.0-h1.json").write_text("{not json")
    places = _places(own, layer)
    assert provisioning.rebase_layer(places, identity, "rev-2") is True
    move = provisioning.layer_move(places)
    assert move is not None
    assert move["base"] == identity
    copy = layer / "conda-meta/gmp-6.3.0-h1.json"
    assert json.loads(copy.read_text())["name"] == "gmp"
    assert copy.stat().st_mtime_ns == provisioning.COPY_TIME
    # The start after it reports the same move, and moves nothing.
    assert provisioning.rebase_layer(places, identity, "rev-2") is False
    assert provisioning.layer_move(places) == move


def _in_the_way(layer: Path, shape: str) -> Path:
    """Put ``shape`` where the move must write in ``layer``, as research code can, and return
    the path it blocks. Each one leaves a workspace over its old base's records for good unless
    the move clears what stands there (reproduced in containers on 2026-12-25, minimal
    f10a1e64 to 0cf3c22b5, on three consecutive starts each)."""
    from sandbox_science.worker import provisioning

    if shape == "site-packages":  # a file where the layer's Python needs a directory
        path = layer / "lib/python3.14/site-packages"
        shutil.rmtree(path)
        _write(path)
        return path
    # Not only the leaf: a directory the move's paths lead through can be a file or a link to
    # nowhere too, and then every write below it fails rather than the one.
    container = {
        "a file at bin": layer / "bin",
        "a file at lib": layer / "lib",
        "a file at conda-meta": layer / "conda-meta",
        "a link to nowhere at conda-meta": layer / "conda-meta",
        "a FIFO at conda-meta": layer / "conda-meta",
        "a file at the interpreter's lib": layer / "lib/python3.14",
        "a link to nowhere at the interpreter's lib": layer / "lib/python3.14",
    }.get(shape)
    if container is not None:
        shutil.rmtree(container)
        if shape.startswith("a link"):
            container.symlink_to(layer / "lib/gone")
        elif shape.startswith("a FIFO"):
            os.mkfifo(container)
        else:
            _write(container)
        return container
    if shape == "a link to a directory":  # at an entry a copy of a base record claims
        path = layer / "bin/python3.14"
        path.unlink()
        path.symlink_to(layer / "conda-meta")
        return path
    path = {
        "a record's path": layer / "conda-meta/gmp-6.3.0-h1.json",
        "the pins": layer / "conda-meta/pinned",
        "an entry a record claims": layer / "bin/python3.14",
        "a stray of the move's own": layer / "lib" / f"{provisioning.MOVE_FILES}libgmp.so",
        "a deep tree": layer / "conda-meta/python-3.14.8-h0.json",
    }[shape]
    if shape == "a stray of the move's own":
        (layer / "lib/libgmp.so").unlink()  # so that the move writes the layer's entry again
    elif os.path.lexists(path):
        path.unlink()
    if shape == "a deep tree":
        deep = path.joinpath(*(f"d{number}" for number in range(60)))
        deep.mkdir(parents=True)
        _write(deep / "held")
        return path
    (path / "sub").mkdir(parents=True)
    _write(path / "sub/held")
    if shape == "a stray of the move's own":  # one rmtree(ignore_errors=True) cannot remove
        (path / "sub").chmod(0o500)
    return path


@pytest.mark.parametrize(
    "shape",
    [
        "a record's path",
        "the pins",
        "site-packages",
        "an entry a record claims",
        "a stray of the move's own",
        "a deep tree",
        "a file at bin",
        "a file at lib",
        "a file at the interpreter's lib",
        "a link to nowhere at the interpreter's lib",
        "a link to a directory",
    ],
)
def test_a_shape_the_move_can_clear_in_the_layer_does_not_stop_a_later_move(
    base: Path, tmp_path: Path, shape: str
) -> None:
    """What research code leaves where the move must write is cleared there, at a leaf and at
    the directories the path leads through alike, and the layer ends as a move nothing was in
    the way of leaves it. A directory research code made unwritable included, since it owns
    what it made so. What the move cannot clear is held instead, with the path in the way as
    the reason (``test_a_shape_the_move_cannot_clear_holds_the_environment``)."""
    from sandbox_science.worker import provisioning

    whole_base, whole, identity = _kept_pair(base, tmp_path / "whole")
    assert provisioning.rebase_layer(_places(whole_base, whole), identity, "rev-2") is True
    wanted = _tree(whole_base, whole)
    own, layer, identity = _kept_pair(base, tmp_path / "blocked")
    places = _places(own, layer)
    _in_the_way(layer, shape)
    assert provisioning.rebase_layer(places, identity, "rev-2") is True
    assert provisioning.over_another_base(layer, identity) is False
    assert provisioning.layer_move(places) is not None
    # The layer is the one a move nothing was in the way of leaves, file for file.
    assert _tree(own, layer) == wanted
    # And the start after it moves nothing, as after any move.
    assert provisioning.rebase_layer(places, identity, "rev-2") is False


@pytest.mark.parametrize(
    "shape", ["a file at conda-meta", "a link to nowhere at conda-meta", "a FIFO at conda-meta"]
)
def test_a_shape_at_conda_meta_does_not_stop_a_later_move(
    base: Path, tmp_path: Path, shape: str
) -> None:
    """``conda-meta`` is the directory every record and the pins lead through, and no entry's
    write reaches it, so the move makes it a directory itself (``_as_directory`` in
    ``_move_layer``) as it does ``bin`` and ``lib``. Before this, a regular file, a dangling
    link and a FIFO there each blocked every later move for good: measured on three consecutive
    starts in containers on both profiles (minimal and crypto-base, f10a1e64 to 0cf3c22b5),
    which left the layer without a single record.

    What goes with the records is the layer's claim on its entries: one no record of the
    layer's claims is the layer's own, so a copy it holds for a script this image changed stays
    with a note, as any file of the layer's own does, and the record the move writes leaves it
    out. Everything else is this image's again."""
    from sandbox_science.worker import provisioning

    own, layer, identity = _kept_pair(base, tmp_path / shape.replace(" ", "-"))
    places = _places(own, layer)
    blocked = _in_the_way(layer, shape)
    assert provisioning.rebase_layer(places, identity, "rev-2") is True
    assert provisioning.over_another_base(layer, identity) is False
    assert blocked.is_dir()
    assert not blocked.is_symlink()
    # Every record of this image's base, and the pins, written again.
    assert sorted(path.name for path in (layer / "conda-meta").glob("*.json")) == sorted(
        path.name for path in (own / "conda-meta").glob("*.json")
    )
    assert (layer / "conda-meta/pinned").read_text() == "gmp==6.3.0=h1\npython==3.14.8=h0\n"
    assert os.readlink(layer / "lib/libgmp.so.10.5.0") == str(own / "lib/libgmp.so.10.5.0")
    assert (layer / "bin/newpkg-tool").read_text().endswith("# 2.0\n")
    # The copy of the script this image changed is the layer's own now, and the move says so.
    assert (layer / "bin/sympy-tool").read_text().endswith("# 1.14.0\n")
    assert _record_of(layer / "conda-meta/sympy-1.15.0-0.json")["files"] == []
    move = provisioning.layer_move(places)
    assert move is not None
    assert move["notes"] == [
        "bin/sympy-tool, which no record of the layer's claims, stays: this image's own file of"
        " that name is not what runs"
    ]
    assert provisioning.rebase_layer(places, identity, "rev-2") is False


def test_a_move_says_what_stopped_it_when_what_is_in_the_way_cannot_be_cleared(
    base: Path, tmp_path: Path
) -> None:
    """The permissions research code took from a directory are given back (``_clear_again``),
    which is what makes the invariant hold. Should clearing fail even so, the move says which
    path it could not clear, instead of failing later as something else: before this, a
    directory of the move's own name it could not remove surfaced as an ``IsADirectoryError``
    about a temporary name that said nothing of why."""
    from sandbox_science.worker import provisioning

    own, layer, identity = _kept_pair(base, tmp_path / "unclearable")
    stray = _in_the_way(layer, "a stray of the move's own")
    with pytest.MonkeyPatch.context() as patch:  # as if the permissions could not be given back
        patch.setattr(provisioning, "_clear_again", _reraise)
        with pytest.raises(PermissionError) as info:
            provisioning.rebase_layer(_places(own, layer), identity, "rev-2")
    assert str(stray / "sub") in str(info.value)
    # The next start moves the layer, once that directory can be removed.
    (stray / "sub").chmod(0o700)
    assert provisioning.rebase_layer(_places(own, layer), identity, "rev-2") is True
    assert not os.path.lexists(stray)


def _reraise(step: object, path: str, error: BaseException) -> None:
    raise error


@pytest.mark.parametrize("entry", ["a link", "a script"])
def test_a_write_that_fails_names_the_entry_the_move_was_writing(
    base: Path, tmp_path: Path, entry: str
) -> None:
    """The move writes each entry as a temporary of its own name and renames it into place. A
    workspace that has shut the directory it writes into gets the entry's own path, not that
    temporary, which says nothing of why, and not the base's file it was linking to. A link is
    the greater part of what a move writes (184 of the 212 entries a minimal layer holds in
    ``bin`` and ``lib``), and only the copied scripts were named before this: containers
    reported ``PermissionError [Errno 13]
    Permission denied: '/opt/sandbox-science-base/lib/libatomic.so' ->
    '/opt/sandbox-science/lib/.sandbox-science-move-libatomic.so'`` for a link, byte for byte on
    both commits of the round before (minimal f10a1e64 to 0cf3c22b5)."""
    from sandbox_science.worker import provisioning

    own, layer, identity = _kept_pair(base, tmp_path / entry.replace(" ", "-"))
    # A link to a library the workspace deleted, and a script of a package the rebuild brought.
    relative = "lib/libgmp.so.10.5.0" if entry == "a link" else "bin/newpkg-tool"
    if entry == "a link":
        (layer / relative).unlink()
    folder = (layer / relative).parent
    folder.chmod(0o500)
    try:
        with pytest.raises(PermissionError) as info:
            provisioning.rebase_layer(_places(own, layer), identity, "rev-2")
    finally:
        folder.chmod(0o755)
    assert str(info.value).endswith(f"'{layer / relative}'"), str(info.value)
    assert provisioning.MOVE_FILES not in str(info.value)
    assert str(own) not in str(info.value)
    # The directory is writable again, so the next start moves the layer.
    assert provisioning.rebase_layer(_places(own, layer), identity, "rev-2") is True
    assert os.path.lexists(layer / relative)


def test_a_failure_about_something_other_than_the_moves_temporary_is_raised_as_it_is(
    tmp_path: Path,
) -> None:
    """The move's own temporary is renamed to the file the move was writing, and nothing else
    is: a failure that already names what it was about -- the file or the directory in the way
    -- keeps that name, since a record's path under a file that stands where ``conda-meta``
    belongs names nothing that can exist. The round before this renamed every failure, and
    containers reported ``FileExistsError [Errno 17] File exists:
    '/opt/sandbox-science/conda-meta/_openmp_mutex-4.5-20_gnu.json'`` for a regular file, a
    dangling link and a FIFO at the layer's ``conda-meta``, where ``mkdir`` had named the
    directory in the way. ``_move_layer`` makes that directory now (``_as_directory``), and a
    shape that reaches a write even so reports itself."""
    from sandbox_science.worker import provisioning

    blocking = tmp_path / "conda-meta"
    _write(blocking)  # as research code can leave it, where the repair does not reach
    target = blocking / "tornado-6.6.2-py314hfe1a184_0.json"
    with pytest.raises(FileExistsError) as info, provisioning._writing(target):
        provisioning._replace(target, b"{}", prefix=provisioning.MOVE_FILES)
    assert str(info.value).endswith(f"'{blocking}'"), str(info.value)
    assert str(target) not in str(info.value)
    # And the temporary itself is renamed to the file the move was writing.
    temporary = tmp_path / f"{provisioning.MOVE_FILES}tornado.json"
    with pytest.raises(PermissionError) as denied, provisioning._writing(target):
        raise PermissionError(errno.EACCES, "Permission denied", str(temporary))
    assert str(denied.value).endswith(f"'{target}'")


@pytest.mark.parametrize(
    "shape", ["unwritable", "the folder above it", "unreadable", "not about permissions"]
)
def test_clearing_a_directory_research_code_shut(tmp_path: Path, shape: str) -> None:
    """A directory in the way of the move is removed through the permissions research code took
    from it. Removing an entry needs the permissions of the directory holding it, so the parent
    is given them back too, and the step that failed is taken again; where the tree's own root
    is what failed that parent is the layer's ``bin``, outside the tree. One it cannot even list
    gets its permissions back as well, but walking into a directory is not a step a path alone
    can take again, so the clearing ends with the permission error naming that path -- which
    the start reports, and the start after it removes the tree. A failure that is not about
    permissions is raised as it is, with no step taken again."""
    from sandbox_science.worker import provisioning

    folder = tmp_path / "bin"
    tree = folder / "in-the-way"
    (tree / "sub").mkdir(parents=True)
    _write(tree / "sub/held")
    if shape == "not about permissions":
        taken: list[str] = []
        with pytest.raises(OSError, match="a device of its own"):
            provisioning._clear_again(taken.append, str(tree), OSError("a device of its own"))
        assert taken == []
        return
    if shape == "unwritable":
        (tree / "sub").chmod(0o500)  # its entry cannot be removed until it is writable again
    elif shape == "the folder above it":
        folder.chmod(0o500)  # the tree's own root cannot be removed until its parent is
    else:
        (tree / "sub").chmod(0o000)  # it cannot even be listed
    if shape == "unreadable":
        with pytest.raises(PermissionError) as info:
            provisioning._clear(tree)
        assert str(tree / "sub") in str(info.value)
        # The permissions are back, so the start after it clears the tree.
        provisioning._clear(tree)
    else:
        provisioning._clear(tree)
    assert not tree.exists()
    assert os.access(folder, os.W_OK)


def test_a_seeded_layer_a_failed_command_repaired_is_still_accounted_for(
    base: Path, tmp_path: Path
) -> None:
    """The upgrade this change creates, on Kubernetes: a workspace seeded without file times
    whose layer today's worker repaired after a failed package command, so one copy of a base
    record carries that base's time and the others the seed's. Which of them counted in the
    half the worker recorded depended on the old base's times, so no later start can compute
    that half again, and the move's ``before`` cannot name it. The worker accounts for the
    change by the move onto the base the start reports, and without that report it does not
    (prefix_continuity.base_changed)."""
    from sandbox_science.worker import prefix_continuity, provisioning

    own, layer, identity = _kept_pair(base, tmp_path / "repaired")
    old = tmp_path / "repaired" / "old-base"
    for path in (layer / "conda-meta").glob("*.json"):
        os.utime(path, ns=(10**18, 10**18))  # a seed keeps no times
    # What today's repair_layer leaves: the copy carries the old base's record time, which
    # that base's start left out of the layer's half and this base's records no longer carry.
    when = (old / "conda-meta/sympy-1.14.0-0.json").stat().st_mtime_ns
    os.utime(layer / "conda-meta/sympy-1.14.0-0.json", ns=(when, when))
    known = _fingerprint(layer, old).split()[0]
    places = _places(own, layer)
    assert provisioning.rebase_layer(places, identity, "rev-2") is True
    move = provisioning.layer_move(places)
    assert move is not None
    now = _fingerprint(layer, own).split()[0]
    assert known[:16] not in move["before"]
    assert (now[:16], now[16:]) != (known[:16], known[16:])
    told = {
        "protocol": 1,
        "path": "/sandbox/.sandbox-science-prefix",
        "identity": "prefix-" + "1" * 32,
        "fingerprint": now,
        "journal_pending": False,
        "seeded": identity,
        "base": identity,
    }
    prefix = prefix_continuity.PrefixDescription.model_validate(told)
    reported = prefix_continuity.LayerMove.read(move)
    assert prefix_continuity.base_changed(prefix, known, reported) is True
    assert reported.explains(known, now, prefix.base) is True
    # A start that reports no such move leaves the environment held, as any change in the
    # layer's own packages that nothing accounts for does.
    assert prefix_continuity.base_changed(prefix, known, prefix_continuity.LayerMove()) is False


def test_a_shape_the_move_cannot_clear_holds_the_environment(
    base: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The permissions research code takes from a directory the move writes *into* are not
    given back: the layer is the workspace's, and the platform clears what stands at a path it
    writes, not every way the workspace can shut a directory of its own. So the move ends
    naming the file it could not write -- not the temporary it writes it as, which says nothing
    of why -- the start reports that the layer stays over its old base, and the worker holds the
    environment for it rather than letting the layer serve the old base's records
    (prefix_continuity.accept, test_prefix_continuity.py). Putting the permissions back is the
    operator's way out, and the next start moves the layer."""
    from sandbox_science.worker import prefix_continuity, provisioning
    from sandbox_science.worker.executor import rebase

    layer, identity = _kept_layer_on_rebuilt_base(base, tmp_path)
    places = _places(base, layer)
    state = provisioning.State(tmp_path / "state")
    monkeypatch.setattr(sys, "prefix", str(layer))
    (layer / "conda-meta").chmod(0o500)
    held = rebase(places, state)
    assert "the layer stays over its old base" in capsys.readouterr().err
    assert held is not None
    reason = str(held["error"])
    assert provisioning.MOVE_FILES not in reason
    # The record the move was writing, by its own name: the directory holding it would say
    # which directory is shut but not what the move could not write.
    written = {str(layer / "conda-meta" / path.name) for path in (base / "conda-meta").glob("*")}
    assert any(reason.endswith(f"'{name}'") for name in written), reason
    # That report is what the worker holds the environment on, with the reason in its log.
    assert prefix_continuity.LayerMove.read(held).error == reason
    assert provisioning.over_another_base(layer, identity) is True
    (layer / "conda-meta").chmod(0o755)
    moved = rebase(places, state)
    assert moved is not None
    assert "error" not in moved
    assert json.loads((layer / layout.LAYER_MARKER).read_text())["identity"] == identity


def test_the_image_coming_back_does_not_let_go_of_a_layer_whose_move_had_begun(
    base: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Putting the image the layer is on back is no way out of a hold whose move had begun, and
    nothing says it is (docs/IMAGES.md, docs/WORKER.md, package_changes.hello). ``_begin_move``
    writes ``moving`` in the marker as the move's first step, and a marker that says so is over
    another base whatever image it runs under, so the start under the old image works through
    the layer again and ends on the same path. Only clearing what the reason names ends it, and
    then the start moves the layer onto the base it runs over, old or new. A move that failed
    before that step leaves no marker, and the test below is that case.

    Measured the same way in containers (minimal f10a1e64 to 0cf3c22b5 and back, uid 1000, a
    read-only root): two further starts under the image the layer is on each ended
    ``PermissionError ... '/opt/sandbox-science/conda-meta/pinned'``."""
    from sandbox_science.worker import provisioning
    from sandbox_science.worker.executor import rebase

    layer, _ = _kept_layer_on_rebuilt_base(base, tmp_path)
    old = tmp_path / "old-base"
    old_identity = layout.base_identity(old)
    state = provisioning.State(tmp_path / "state")
    monkeypatch.setattr(sys, "prefix", str(layer))
    (layer / "conda-meta").chmod(0o500)
    held = rebase(_places(base, layer), state)
    assert held is not None
    assert "error" in held
    # The image is put back: the layer still says a move began, so one is still due here.
    assert provisioning.over_another_base(layer, old_identity) is True
    again = rebase(_places(old, layer), state)
    assert again is not None
    reason = str(again["error"])
    assert str(layer / "conda-meta") in reason
    assert "the layer stays over its old base" in capsys.readouterr().err
    assert provisioning.over_another_base(layer, old_identity) is True
    assert json.loads((layer / layout.LAYER_MARKER).read_text())["moving"] is True
    # Clearing what the reason names is the way out, under the old image as under the new.
    (layer / "conda-meta").chmod(0o755)
    moved = rebase(_places(old, layer), state)
    assert moved is not None
    assert "error" not in moved
    assert moved["base"] == old_identity
    assert json.loads((layer / layout.LAYER_MARKER).read_text())["identity"] == old_identity
    assert (layer / "bin/sympy-tool").read_text().endswith("# 1.14.0\n")


@pytest.mark.parametrize("shape", ["the layer's own root", "conda-meta unreadable"])
def test_a_move_that_failed_before_it_began_leaves_the_old_image_nothing_to_redo(
    base: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    shape: str,
) -> None:
    """A move can also fail before it begins, inside the layer: these two shapes fail at the
    leftovers sweep's ``scandir`` and at ``_begin_move``'s own marker write. No marker then says
    a move began, so the layer is over the base it names, no move is due under the image it is
    on, and the start there reports nothing: the prefix is as the worker recorded it, which is
    what ends a ``workspace-prefix`` hold at the next hello (prefix_continuity.accept,
    test_prefix_continuity.py). Clearing what the reason names is the remedy here as well, and
    it is the one that works for either class.

    Measured in containers on both profiles (f10a1e64 to 0cf3c22b5 on a kept workspace volume,
    uid 1000, --cap-drop ALL, a read-only root, no network): the layer's root at 0o500 ended
    with ``PermissionError ... '/opt/sandbox-science/.sandbox-science-layer'`` and conda-meta at
    0o300 with ``PermissionError ... '/opt/sandbox-science/conda-meta'``, each with no ``moving``
    in the marker, and three further starts under f10a1e64 reported no error with no move due and
    the fingerprint the start before the rebuild read."""
    from sandbox_science.worker import provisioning
    from sandbox_science.worker.executor import rebase

    layer, _ = _kept_layer_on_rebuilt_base(base, tmp_path)
    old = tmp_path / "old-base"
    old_identity = layout.base_identity(old)
    state = provisioning.State(tmp_path / "state")
    monkeypatch.setattr(sys, "prefix", str(layer))
    before = provisioning.fingerprint(_places(old, layer))
    shut = layer if shape == "the layer's own root" else layer / "conda-meta"
    shut.chmod(0o500 if shape == "the layer's own root" else 0o300)
    try:
        held = rebase(_places(base, layer), state)
        assert held is not None
        reason = str(held["error"])
        assert "the layer stays over its old base" in capsys.readouterr().err
        # The path the move could not use, and no marker: the move never got that far.
        named = layer / layout.LAYER_MARKER if shut is layer else layer / "conda-meta"
        assert reason.endswith(f"'{named}'"), reason
        assert "moving" not in json.loads((layer / layout.LAYER_MARKER).read_text())
        # The image the layer is on comes back. Nothing is due, nothing is reported, and the
        # layer reads as it did before the rebuild, so the worker's hold ends by itself.
        assert provisioning.over_another_base(layer, old_identity) is False
        for _ in range(3):
            assert rebase(_places(old, layer), state) is None
        assert capsys.readouterr().err == ""
        assert provisioning.fingerprint(_places(old, layer)) == before
    finally:
        shut.chmod(0o755)
    # And clearing what the reason names moves the layer onto the base it runs over.
    moved = rebase(_places(base, layer), state)
    assert moved is not None
    assert "error" not in moved
    assert "moving" not in json.loads((layer / layout.LAYER_MARKER).read_text())


def test_making_a_directory_for_the_move_touches_nothing_at_or_above_the_layer(
    tmp_path: Path,
) -> None:
    """``_as_directory`` takes the layer as an explicit root and replaces what stands at the
    directories below it that the move's paths lead through. At the root itself and above it,
    it unlinks nothing: the layer is the platform's to lay out, the workspace around it is not.
    A path that leads through what the workspace keeps there raises from ``mkdir``, naming it,
    and that file is still there afterwards."""
    from sandbox_science.worker import provisioning

    root = tmp_path / "prefix"
    (root / "lib").mkdir(parents=True)
    beside = tmp_path / "beside"  # a file of the workspace's own, next to the layer
    _write(beside, "the workspace's")
    with pytest.raises(NotADirectoryError):
        provisioning._as_directory(beside / "python3.14/site-packages", root)
    assert beside.is_file()
    assert beside.read_text() == "the workspace's"
    # And a file at the layer's own path: the move's directories are below it, never it.
    shut = tmp_path / "shut"
    _write(shut, "the workspace's too")
    with pytest.raises(NotADirectoryError):
        provisioning._as_directory(shut / "conda-meta", shut)
    assert shut.is_file()
    assert shut.read_text() == "the workspace's too"
    # Below the root it does replace what is in the way, leaf and directories alike.
    (root / "lib/python3.14").symlink_to(root / "gone")
    provisioning._as_directory(root / "lib/python3.14/site-packages", root)
    assert (root / "lib/python3.14/site-packages").is_dir()


def test_the_executor_leaves_the_layer_while_a_package_command_holds_the_environment(
    base: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A package command holds the environment's lock exclusively: the executor starting on a
    rebuilt base waits a bounded time, reports, and leaves the layer for the layout check."""
    from sandbox_science.worker import provisioning
    from sandbox_science.worker.executor import rebase

    layer, identity = _kept_layer_on_rebuilt_base(base, tmp_path)
    places = _places(base, layer)
    state = provisioning.State(tmp_path / "state")
    monkeypatch.setattr(sys, "prefix", str(layer))
    monkeypatch.setattr(provisioning, "LAYER_LOCK_WAIT", 0.2)
    command = state.try_lock(exclusive=True)
    assert command is not None
    try:
        held = rebase(places, state)
    finally:
        os.close(command)
    assert "the layer stays over its old base" in capsys.readouterr().err
    # The worker hears of the failure, since nobody reads a daemon's standard error.
    assert held is not None
    assert "the environment's lock for more than" in str(held["error"])
    assert json.loads((layer / layout.LAYER_MARKER).read_text())["identity"] != identity
    moved = rebase(places, state)
    assert moved is not None
    assert "error" not in moved
    assert json.loads((layer / layout.LAYER_MARKER).read_text())["identity"] == identity
