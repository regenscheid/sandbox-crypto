# SPDX-License-Identifier: MIT
"""OpenShell's releases are named in one place, and nothing else spells them in code."""

from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path

import pytest

from sandbox_science.contracts import openshell_version
from sandbox_science.contracts.openshell_version import (
    OPENSHELL_VERSION,
    OPENSHELL_VERSION_OUTPUT,
    OPENSHELL_VM_VERSION,
    pinned_version,
)

ROOT = Path(__file__).resolve().parents[3]
DEFINITION = "packages/contracts/src/sandbox_science/contracts/openshell_version.py"
STRAY = re.compile(r"(?<![\w.])0\.1\.(?:[357]|1[024])(?![0-9])")
"""The releases the code has known: a literal of any, in code, is a pin that the constant
does not move."""
ALLOWED = {
    DEFINITION: "defines it",
    "images/Containerfile": "the build argument, which cannot import; "
    "test_the_containerfile_and_the_example_config_agree checks it",
    "examples/sandbox-science.toml": "an example install path; the same test checks it",
}


def tracked() -> list[str]:
    done = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "-z"],
        capture_output=True,
        text=True,
        check=True,
    )
    return [name for name in done.stdout.split("\0") if name]


def code_files(names: list[str]) -> tuple[list[str], list[str]]:
    """The tracked Python files that run (not tests, not generated code), and the other
    files whose non-comment lines are configuration or commands."""
    python: list[str] = []
    text: list[str] = []
    for name in names:
        parts = name.split("/")
        if "tests" in parts or "_proto" in parts or name == "conftest.py":
            continue
        if name.endswith(".py") and (
            (parts[0] == "packages" and "src" in parts) or parts[0] in ("scripts", "images")
        ):
            python.append(name)
        elif (
            (name.startswith("scripts/") and name.endswith(".sh"))
            or (
                parts[0] == "images"
                and (name.endswith(".sh") or parts[-1].startswith("Containerfile"))
            )
            or (parts[0] == "examples" and name.endswith((".toml", ".yaml", ".yml", ".json")))
            or (name.startswith(".github/workflows/") and name.endswith((".yml", ".yaml")))
        ):
            text.append(name)
    return python, text


def string_literals(source: str) -> list[tuple[int, str]]:
    """Each string constant of a Python module with its line, leaving out the strings that
    stand as statements: docstrings, and the attribute docstrings under a constant."""
    tree = ast.parse(source)
    documentation = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }
    return sorted(
        (node.lineno, node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in documentation
    )


def test_each_constant_is_one_release_number() -> None:
    assert f"openshell {OPENSHELL_VERSION}" == OPENSHELL_VERSION_OUTPUT
    lines = (ROOT / DEFINITION).read_text(encoding="utf-8").splitlines()
    for release in (OPENSHELL_VERSION, OPENSHELL_VM_VERSION):
        assert re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", release)
    # The scripts that cannot import it read this very line (personal_up.sh with sed,
    # mac_local.py with a regular expression).
    assert f'OPENSHELL_VM_VERSION: Final = "{OPENSHELL_VM_VERSION}"' in lines
    assert openshell_version.__file__ == str(ROOT / DEFINITION)


@pytest.mark.parametrize("release", [OPENSHELL_VERSION, OPENSHELL_VM_VERSION])
@pytest.mark.parametrize(
    ("output", "pinned"),
    [
        ("openshell {release}", True),
        ("openshell {release}\n", True),
        ("openshell-gateway v{release}", True),
        ("openshell {release}0", False),
        ("openshell {release}-pre.1", False),
        ("openshell {release}.1", False),
        ("openshell 1{release}", False),
        ("openshell 0.1.3", False),
        ("openshell", False),
        ("", False),
    ],
)
def test_only_the_release_asked_for_matches(release: str, output: str, pinned: bool) -> None:
    assert pinned_version(output.format(release=release), release) is pinned


def test_one_deployments_release_is_not_the_others() -> None:
    assert not pinned_version(f"openshell {OPENSHELL_VM_VERSION}", OPENSHELL_VERSION)
    assert not pinned_version(f"openshell {OPENSHELL_VERSION}", OPENSHELL_VM_VERSION)


def test_no_code_spells_the_release_out() -> None:
    python, text = code_files(tracked())
    assert len(python) > 100  # the scan finds the repository's code
    assert "scripts/personal_up.sh" in text
    found: list[str] = []
    for name in python:
        if name in ALLOWED:
            continue
        source = (ROOT / name).read_text(encoding="utf-8")
        found += [
            f"{name}:{line}: {value[:60]!r}"
            for line, value in string_literals(source)
            if STRAY.search(value)
        ]
    for name in text:
        if name in ALLOWED:
            continue
        lines = (ROOT / name).read_text(encoding="utf-8").splitlines()
        found += [
            f"{name}:{number}: {line.strip()[:60]!r}"
            for number, line in enumerate(lines, 1)
            if not line.lstrip().startswith("#") and STRAY.search(line)
        ]
    assert not found, (
        "OpenShell's releases are OPENSHELL_VERSION and OPENSHELL_VM_VERSION in "
        "contracts/openshell_version.py; use one instead of a literal in:\n" + "\n".join(found)
    )


def test_the_scan_catches_a_literal() -> None:
    found = string_literals('x = "openshell-0.1.5/bin"\ny = f"v{x}0.1.3"\n')
    assert (1, "openshell-0.1.5/bin") in found
    assert (2, "0.1.3") in found
    docs = '"""v0.1.5 docs"""\ndef f():\n    """0.1.3"""\nX = 1\n"""about 0.1.3"""\n'
    assert string_literals(docs) == []
    assert STRAY.search("openshell-0.1.5/bin")
    assert STRAY.search("openshell-0.1.10/bin")
    assert STRAY.search("openshell-0.1.12/bin")
    assert STRAY.search("openshell-0.1.14/bin")
    assert not STRAY.search("0.1.50")
    assert not STRAY.search("0.1.100")
    assert not STRAY.search("0.1.120")
    assert not STRAY.search("0.1.11")
    assert not STRAY.search("10.1.5")


def test_the_containerfile_and_the_example_config_agree() -> None:
    containerfile = (ROOT / "images/Containerfile").read_text(encoding="utf-8")
    argument = re.search(r"^ARG OPENSHELL_VERSION=(\S+)$", containerfile, re.MULTILINE)
    assert argument is not None
    assert argument[1] == OPENSHELL_VERSION
    example = (ROOT / "examples/sandbox-science.toml").read_text(encoding="utf-8")
    installs = re.findall(r"openshell-([0-9.]+)/bin", example)
    assert installs
    assert set(installs) == {OPENSHELL_VM_VERSION}


DOC_STATEMENT = re.compile(
    r"openshell-(\d+\.\d+\.\d+)/bin"  # the install directory
    r"|(?i:openshell)/v(\d+\.\d+\.\d+)/install\.sh"  # the installer
    r"|OPENSHELL_VERSION=v(\d+\.\d+\.\d+)"
    r"|(?:assumes|needs|requires|pins) (?:OpenShell |v)(\d+\.\d+\.\d+)"  # a requirement
    r"|the OpenShell (\d+\.\d+\.\d+) CLI"
)
"""How a page states the release the code needs. A page that reports what a lab measured on
another release ("OpenShell 0.1.3, VM driver") is history, and is not matched."""
CLUSTER_PAGES = ("docs/KUBERNETES", "docs/OPENSHELL-EVALUATION.md")
"""The pages whose statements are about the cluster's release; every other page's are about
a machine's."""


def test_the_docs_that_state_a_required_release_agree_with_its_constant() -> None:
    names = [
        name
        for name in tracked()
        if (name.startswith("docs/") and name.endswith(".md"))
        or name in ("README.md", ".agents/labs/README.md")
    ]
    assert "docs/PERSONAL-BABBAGE.md" in names
    stated = {OPENSHELL_VERSION: 0, OPENSHELL_VM_VERSION: 0}
    wrong: list[str] = []
    for name in names:
        needed = OPENSHELL_VERSION if name.startswith(CLUSTER_PAGES) else OPENSHELL_VM_VERSION
        lines = (ROOT / name).read_text(encoding="utf-8").splitlines()
        for number, line in enumerate(lines, 1):
            for found in DOC_STATEMENT.finditer(line):
                stated[needed] += 1
                release = next(group for group in found.groups() if group)
                if release != needed:
                    wrong.append(f"{name}:{number}: says {release}, not {needed}")
    assert min(stated.values()) >= 3  # the pages that name each are found
    assert not wrong, "these pages state another release than their deployment's:\n" + "\n".join(
        wrong
    )


def test_the_doc_scan_reads_what_a_page_says() -> None:
    def release(text: str) -> str | None:
        found = DOC_STATEMENT.search(text)
        return next((group for group in found.groups() if group), None) if found else None

    assert release("it assumes OpenShell 9.9.9 at the usual place") == "9.9.9"
    assert release("unpacked at `~/.local/opt/openshell-9.9.9/bin`") == "9.9.9"
    assert release("The helper requires v9.9.9 and will not") == "9.9.9"
    assert release("curl .../OpenShell/v9.9.9/install.sh | OPENSHELL_VERSION=v9.9.9 sh") == "9.9.9"
    assert release("curl .../ai-openshell/openshell/v9.9.9/install.sh") == "9.9.9"
    assert release("helm 3, the OpenShell 9.9.9 CLI, and uv") == "9.9.9"
    assert release("Measured on babbage (OpenShell 0.1.3, VM driver)") is None
