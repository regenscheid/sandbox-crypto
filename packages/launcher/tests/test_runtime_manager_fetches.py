# SPDX-License-Identifier: MIT
"""The runtime manager's fetch sandboxes (docs/specs/managed-connectors-and-skills.md,
MC-35 to MC-37; fixtures F10 and F11 end to end): a source whose host the helper policy
does not list waits and gets no sandbox; a listed one is fetched in a sandbox made from the
helper policy narrowed to its host, bound, read within a bound, deleted and unbound, and
its result checked by control's own check. The fake OpenShell CLI runs the fetch program
against local repositories made here."""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from sandbox_science.contracts.classifications import RuntimeClassifications, RuntimePolicy
from sandbox_science.launcher.mcp import OpenShell
from sandbox_science.launcher.runtime_manager import fetch_program
from sandbox_science.launcher.runtime_manager.control import ControlClient, PendingFetch
from sandbox_science.launcher.runtime_manager.control import ControlError as ControlClientError
from sandbox_science.launcher.runtime_manager.fetches import FetchSandboxes, https_host
from sandbox_science.launcher.runtime_manager.settings import (
    ManagerFetches,
    RuntimeManagerSettings,
)
from sandbox_science.orchestrator.control import ControlError
from sandbox_science.orchestrator.skills.objects import verified

from .manager_support import KATA, settings_document

pytestmark = pytest.mark.slow
TARGETS = Path(__file__).parents[3] / "examples" / "openshell" / "targets.yaml"
HELPERS = """apiVersion: sandbox-science/v0alpha1
kind: ProjectPolicy
metadata: {name: helpers}
defaults: {action: deny}
network:
  rules:
  - name: source-example
    operation: git
    action: allow
    match: {hosts: [git.example.test, other.example.test], git_service: upload-pack}
"""
URL = "https://git.example.test/pack"
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "commit.gpgsign=false"]
SKILL = "---\nname: {0}\ndescription: The {0} skill.\n---\nBody.\n"


class Control(ControlClient):
    """Control's manager listener as the fetch owner uses it, kept in memory."""

    def __init__(self, *pending: PendingFetch) -> None:
        self.pending = list(pending)
        self.states: list[tuple[int, str, str]] = []
        self.results: dict[int, bytes] = {}

    def fetches(self) -> list[PendingFetch]:
        return list(self.pending)

    def fetch_state(self, fetch: int, state: str, reason: str = "") -> None:
        self.states.append((fetch, state, reason))

    def fetched(self, fetch: int, result: bytes) -> str:
        self.results[fetch] = result
        self.pending = [p for p in self.pending if p.fetch != fetch]
        return "done"


class Worker:
    """The worker's binding routes, as the manager's client calls them."""

    def __init__(self) -> None:
        self.bound: list[tuple[str, str, str]] = []
        self.unbound: list[str] = []

    async def bind_runtime(self, project: str, sandbox_id: str) -> str:
        raise AssertionError("a fetch sandbox is bound to the revision it was compiled from")

    async def bind_connector(self, project: str, sandbox_id: str, policy: str) -> str:
        self.bound.append((project, sandbox_id, policy))
        return policy

    async def unbind_runtime(self, sandbox_id: str) -> bool:
        self.unbound.append(sandbox_id)
        return True


def _reader(text: str | None):
    async def read(project: str, servers: Sequence[str]) -> RuntimeClassifications:
        assert (project, tuple(servers)) == ("ss-helpers", ())
        revision = None if text is None else "sha256:" + hashlib.sha256(text.encode()).hexdigest()
        return RuntimeClassifications(
            project_id=project, servers=[], policy=RuntimePolicy(revision=revision, policy=text)
        )

    return read


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    for name in ("alpha", "beta"):
        (repo / "skills" / name).mkdir(parents=True)
        (repo / "skills" / name / "SKILL.md").write_text(SKILL.format(name))
    (repo / "LICENSE").write_text("MIT License\n")
    subprocess.run([*GIT, "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run([*GIT, "-C", str(repo), "add", "-A"], check=True)
    subprocess.run([*GIT, "-C", str(repo), "commit", "-qm", "one"], check=True)
    return repo


def _state(tmp_path: Path) -> dict[str, Any]:
    path = tmp_path / "openshell.json"
    return json.loads(path.read_text()) if path.exists() else {"providers": [], "sandboxes": {}}


def _set_state(tmp_path: Path, **changes: object) -> None:
    (tmp_path / "openshell.json").write_text(json.dumps({**_state(tmp_path), **changes}))


def _owner(
    tmp_path: Path, fake_openshell: Path, control: Control, worker: Worker, text: str | None,
    **options: Any,
) -> FetchSandboxes:  # fmt: skip
    ceiling = tmp_path / "ceiling.yaml"
    ceiling.write_text("apiVersion: sandbox-science/v0alpha1\nkind: PoolCeiling\n")
    ca = tmp_path / "ca.pem"
    ca.write_text("unused\n")
    document = settings_document(
        tmp_path, manager_url="https://localhost:8444", ca=ca, cli=fake_openshell
    )
    document["worker"] = {
        "url": "https://worker.example.test:8100",
        "token_file": str(tmp_path / "secret" / "manager.token"),
        "ca_file": str(ca),
        "project": "crypto",
    }
    document["fetches"] = {
        "image": "registry.example.test/minimal@sha256:" + "1" * 64,
        "python": "/opt/sandbox-science/bin/python",
        "placement": KATA,
        "claim": "sandbox-science-fetch-anchor",
        "ceiling_file": str(ceiling),
        "targets_file": str(TARGETS),
    }
    settings = RuntimeManagerSettings.model_validate(document)
    cli = OpenShell.at(str(fake_openshell), {})
    return FetchSandboxes(
        settings, cli=cli, control=control, api=worker, read=_reader(text), say=lambda _: None,
        **options,
    )  # fmt: skip


def _pending(fetch: int = 1, origin: str = URL, ref: str | None = None) -> PendingFetch:
    return PendingFetch(fetch=fetch, source="crypto", origin=origin, ref=ref, path=None)


async def test_a_source_on_a_host_the_helper_policy_lacks_waits_and_gets_no_sandbox(
    tmp_path: Path, fake_openshell: Path
) -> None:
    """F10: an origin whose host the helper policy does not list, one that is not an https
    URL, and any origin while there is no helper policy, are ``awaiting_source_host``, and
    the manager makes no fetch sandbox for them."""
    control, worker = Control(), Worker()
    owner = _owner(tmp_path, fake_openshell, control, worker, HELPERS)
    await owner.fetch(_pending(1, "https://unlisted.example.test/pack"))
    await owner.fetch(_pending(2, "/srv/git/pack"))
    await owner.fetch(_pending(3, "ssh://git.example.test/pack"))
    await _owner(tmp_path, fake_openshell, control, worker, None).fetch(_pending(4))
    assert [(f, s) for f, s, _ in control.states] == [
        (1, "awaiting_source_host"), (2, "awaiting_source_host"),
        (3, "awaiting_source_host"), (4, "awaiting_source_host"),
    ]  # fmt: skip
    assert "unlisted.example.test is not in the helper policy" in control.states[0][2]
    assert "no helper policy" in control.states[3][2]
    assert _state(tmp_path).get("created", []) == []
    assert worker.bound == []


async def test_a_listed_source_is_fetched_in_a_sandbox_of_its_own_then_deleted(
    tmp_path: Path, fake_openshell: Path
) -> None:
    """MC-36: the sandbox is recorded, made under Kata from the helper policy narrowed to
    the source's host on 443, labelled for the helpers and the fetch, mounting the claim,
    bound to the revision it was compiled from; its result reaches control and checks;
    then it is deleted, unbound and its record gone."""
    repo = _repo(tmp_path)
    _set_state(tmp_path, fetch_repos={URL: str(repo)})
    control, worker = Control(_pending(7)), Worker()
    owner = _owner(tmp_path, fake_openshell, control, worker, HELPERS)
    await owner.fetch(_pending(7))
    assert [s for _, s, _ in control.states] == ["running"]
    fetched, _ = verified(control.results[7], origin=URL, ref=None, root=None)
    assert [f.path for f in fetched.files] == ["alpha/SKILL.md", "beta/SKILL.md"]
    assert fetched.license == ("LICENSE", "MIT License")
    (made,) = _state(tmp_path)["created"]
    assert made["name"].startswith("ss-fetch-")
    assert made["labels"] == {
        "sandbox-science.io/project": "ss-helpers", "sandbox-science.io/fetch": "7",
    }  # fmt: skip
    config = json.loads(made["driver_config"])["kubernetes"]
    assert config["pod"]["runtime_class_name"] == "kata"
    assert config["volumes"] == [
        {
            "name": "connector-anchor",
            "persistent_volume_claim": {
                "claim_name": "sandbox-science-fetch-anchor",
                "read_only": True,
            },
        }
    ]
    assert _state(tmp_path)["sandboxes"] == {}
    ((project, sandbox, revision),) = worker.bound
    assert (project, revision) == (
        "ss-helpers",
        "sha256:" + hashlib.sha256(HELPERS.encode()).hexdigest(),
    )
    assert worker.unbound == [sandbox]
    assert list(owner.root.iterdir()) == []
    journal = (tmp_path / "journal").read_text()
    created = next(line for line in journal.splitlines() if "sandbox create ss-fetch-" in line)
    assert "provider" not in created


async def test_the_fetch_sandboxs_policy_reaches_its_host_alone(
    tmp_path: Path, fake_openshell: Path
) -> None:
    """MC-35, MC-36: the sandbox's policy admits the one source host on 443, beside the
    policy middleware, and no other source host, package cache or platform service."""
    _set_state(tmp_path, fetch_repos={URL: str(_repo(tmp_path))}, behaviour="delete-ignored")
    owner = _owner(tmp_path, fake_openshell, Control(), Worker(), HELPERS)
    owner.timeout = 0.5
    await owner.fetch(_pending(5))
    ((name, kept),) = _state(tmp_path)["sandboxes"].items()
    assert name.startswith("ss-fetch-")
    compiled = yaml.safe_load(kept["policy"])
    (egress,) = compiled["network_policies"].values()
    assert [(e["host"], e["ports"]) for e in egress["endpoints"]] == [("git.example.test", [443])]
    assert list(compiled["network_middlewares"]) == ["sandbox-science-policy"]
    assert [path.name for path in owner.root.iterdir()] == ["5.json"]  # kept until deleted


async def test_a_failed_or_oversized_fetch_fails_and_its_sandbox_is_deleted(
    tmp_path: Path, fake_openshell: Path
) -> None:
    """A ref the server lacks fails the fetch with git's last line; output past the bound
    fails it without reading more; each sandbox is deleted all the same."""
    repo = _repo(tmp_path)
    _set_state(tmp_path, fetch_repos={URL: str(repo)})
    control, worker = Control(), Worker()
    owner = _owner(tmp_path, fake_openshell, control, worker, HELPERS, result_bytes=200)
    await owner.fetch(_pending(1, ref="no-such-branch"))
    await owner.fetch(_pending(2))
    assert [(f, s) for f, s, _ in control.states] == [
        (1, "running"), (1, "failed"), (2, "running"), (2, "failed"),
    ]  # fmt: skip
    assert "git fetch" in control.states[1][2]
    assert "over 200 bytes" in control.states[3][2]
    assert control.results == {}
    assert _state(tmp_path)["sandboxes"] == {}
    assert len(worker.unbound) == 2


async def test_a_forged_result_is_handed_on_and_control_refuses_it(
    tmp_path: Path, fake_openshell: Path
) -> None:
    """F11 end to end: the manager parses nothing of what the sandbox answers; control's
    check refuses a result that does not chain to its commit."""
    forged = tmp_path / "forged.bin"
    header = {"version": 1, "format": "sha1", "commit": "1" * 40, "default_branch": None}
    forged.write_bytes(json.dumps(header).encode() + b"\n")
    _set_state(tmp_path, fetch_output=str(forged))
    control = Control()
    await _owner(tmp_path, fake_openshell, control, Worker(), HELPERS).fetch(_pending(3))
    with pytest.raises(ControlError, match="lacks the commit"):
        verified(control.results[3], origin=URL, ref=None, root=None)


async def test_a_recorded_sandbox_is_deleted_before_any_other_fetch(
    tmp_path: Path, fake_openshell: Path
) -> None:
    """A manager that stopped mid-fetch left its record; the next look deletes that sandbox
    first, and makes no fetch while it is not confirmed gone."""
    control, worker = Control(), Worker()
    owner = _owner(tmp_path, fake_openshell, control, worker, HELPERS)
    _set_state(
        tmp_path,
        sandboxes={"ss-fetch-0123456789": {"id": "abc", "phase": "Ready"}},
        undeletable=["ss-fetch-0123456789"],
    )
    (owner.root / "9.json").write_text(json.dumps({"name": "ss-fetch-0123456789", "id": "abc"}))
    owner.timeout = 0.5
    assert await owner.sweep() is False
    _set_state(tmp_path, undeletable=[])
    assert await owner.sweep() is True
    assert _state(tmp_path)["sandboxes"] == {}
    assert worker.unbound == ["abc"]


def test_https_host():
    assert https_host("https://GitHub.com/o/r") == "github.com"
    assert https_host("https://user@github.com/o/r") is None
    assert https_host("http://github.com/o/r") is None
    assert https_host("git@github.com:o/r") is None


async def test_a_host_the_ceiling_denies_waits_and_gets_no_sandbox(
    tmp_path: Path, fake_openshell: Path
) -> None:
    """MC-13, MC-35: the helper policy is compiled under the pool ceiling, so a listed host
    the ceiling denies compiles no endpoint; the fetch waits for the operator."""
    control = Control()
    owner = _owner(tmp_path, fake_openshell, control, Worker(), HELPERS)
    (tmp_path / "ceiling.yaml").write_text(
        "apiVersion: sandbox-science/v0alpha1\nkind: PoolCeiling\n"
        "network: {deny_hosts: [git.example.test]}\n"
    )
    await owner.fetch(_pending(4))
    ((fetch, state, why),) = control.states
    assert (fetch, state, "compiles no endpoint for git.example.test" in why) == (
        4, "awaiting_source_host", True,
    )  # fmt: skip
    assert _state(tmp_path).get("created", []) == []


class Refusing(Control):
    """Control that takes no result: unreachable, or past its answer's wait."""

    def fetched(self, fetch: int, result: bytes) -> str:
        raise ControlClientError("control's manager listener is unreachable: timed out")


async def test_a_result_control_does_not_take_fails_its_fetch(
    tmp_path: Path, fake_openshell: Path
) -> None:
    """Review H1: a result control does not take, or does not answer for in time, fails the
    fetch, rather than having it made again at every poll."""
    _set_state(tmp_path, fetch_repos={URL: str(_repo(tmp_path))})
    control = Refusing()
    await _owner(tmp_path, fake_openshell, control, Worker(), HELPERS).fetch(_pending(6))
    assert [(f, s) for f, s, _ in control.states] == [(6, "running"), (6, "failed")]
    assert "control did not take the result" in control.states[-1][2]
    assert _state(tmp_path)["sandboxes"] == {}


async def test_a_program_that_closes_its_output_and_runs_on_is_stopped_in_time(
    tmp_path: Path, fake_openshell: Path
) -> None:
    """Review M1: one deadline covers the program's output and its exit, so one that closes
    its output and goes on is killed, the fetch fails and its sandbox is deleted."""
    _set_state(tmp_path, fetch_hang=True)
    control, worker = Control(), Worker()
    owner = _owner(tmp_path, fake_openshell, control, worker, HELPERS, fetch_seconds=1.0)
    await asyncio.wait_for(owner.fetch(_pending(8)), 30)
    assert [(f, s) for f, s, _ in control.states] == [(8, "running"), (8, "failed")]
    assert _state(tmp_path)["sandboxes"] == {}
    assert len(worker.unbound) == 1


async def test_what_the_program_says_is_logged_without_control_characters(
    tmp_path: Path, fake_openshell: Path
) -> None:
    """A failing program's last line reaches the manager's log and control's record with no
    control or escape character of the sandbox's."""
    _set_state(tmp_path, fetch_error="git fetch: \x1b[31mremote\x07 says no\x1b[0m\r\n")
    control = Control()
    await _owner(tmp_path, fake_openshell, control, Worker(), HELPERS).fetch(_pending(9))
    (_, state, why) = control.states[-1]
    assert state == "failed"
    assert why == "the fetch program failed: git fetch: [31mremote says no [0m"


async def test_the_deployments_floor_refuses_a_host_the_helper_policy_lists(
    tmp_path: Path, fake_openshell: Path
) -> None:
    """Review L8: the helper policy is compiled under the deployment's floor, as the
    worker's policy add compiled it: a listed host the floor holds waits, with no sandbox."""
    control = Control()
    owner = _owner(tmp_path, fake_openshell, control, Worker(), HELPERS)
    owner.fetches = owner.fetches.model_copy(update={"admin_hosts": ("git.example.test",)})
    await owner.fetch(_pending(10))
    ((_, state, why),) = control.states
    assert (state, "compiles no endpoint" in why) == ("awaiting_source_host", True)
    assert _state(tmp_path).get("created", []) == []


def test_a_large_repository_with_a_small_pack_is_fetched(tmp_path: Path) -> None:
    """Review M2: the license files are read from the top's own entries, so a repository
    whose files outside the pack pass the listing's bound is fetched all the same."""
    repo = tmp_path / "big"
    subprocess.run([*GIT, "init", "-q", "-b", "main", str(repo)], check=True)

    def git(*args: str, data: bytes | None = None) -> str:
        done = subprocess.run(
            ["git", "-C", str(repo), *args], input=data, capture_output=True, check=True
        )
        return done.stdout.decode().strip()

    blob = git("hash-object", "-w", "--stdin", data=b"x\n")
    many = "".join(f"100644 blob {blob}\tf{i}\n" for i in range(17000))
    bulk = git("mktree", data=many.encode())
    skill = git("hash-object", "-w", "--stdin", data=SKILL.format("alpha").encode())
    alpha = git("mktree", data=f"100644 blob {skill}\tSKILL.md\n".encode())
    skills = git("mktree", data=f"040000 tree {alpha}\talpha\n".encode())
    top = git("mktree", data=f"040000 tree {bulk}\tbulk\n040000 tree {skills}\tskills\n".encode())
    commit = git(
        "-c", "user.name=t", "-c", "user.email=t@example.test", "commit-tree", top, "-m", "big"
    )
    git("update-ref", "refs/heads/main", commit)
    git("symbolic-ref", "HEAD", "refs/heads/main")
    result = fetch_program.fetch(str(repo), "", "", "file")
    fetched, _ = verified(result, origin=str(repo), ref=None, root=None)
    assert [f.path for f in fetched.files] == ["alpha/SKILL.md"]


def test_the_fetch_floor_is_read_with_the_settings() -> None:
    """Re-review L-e: the deployment's floor is read when the settings are, as the worker
    reads its own, not first at a fetch's compile."""
    document = {
        "image": "registry.example.test/minimal@sha256:" + "1" * 64,
        "placement": KATA,
        "claim": "sandbox-science-fetch-anchor",
        "ceiling_file": "/private/ceiling.yaml",
        "targets_file": "/private/targets.yaml",
        "owner_addresses": ["not an address"],
    }
    with pytest.raises(ValidationError):
        ManagerFetches.model_validate(document)
    ManagerFetches.model_validate({**document, "owner_addresses": ["203.0.113.0/24"]})


async def test_an_auth_job_waiting_for_the_helper_sandboxes_goes_before_the_next_fetch(
    tmp_path: Path, fake_openshell: Path
) -> None:
    """Review L-4: the fetches take the helper sandboxes' lock one fetch at a time, at
    most ``BATCH`` a poll, so an auth job that waits for it (a refresh before its token's
    expiry) goes after the fetch under way, not after the whole batch."""
    control = Control(*(_pending(number) for number in range(1, 7)))
    lock = asyncio.Lock()
    owner = _owner(tmp_path, fake_openshell, control, Worker(), None, lock=lock, poll=3600.0)
    made: list[str] = []
    started, release = asyncio.Event(), asyncio.Event()

    async def fetched(pending: PendingFetch) -> None:
        made.append(f"fetch {pending.fetch}")
        if pending.fetch == 1:
            started.set()
            await release.wait()

    async def swept() -> bool:
        return True

    owner.fetch = fetched  # type: ignore[method-assign]
    owner.sweep = swept  # type: ignore[method-assign]
    stopping = asyncio.Event()
    kept = asyncio.create_task(owner.keep(stopping))
    await started.wait()

    async def auth() -> None:
        async with lock:
            made.append("auth")

    waiting = asyncio.create_task(auth())
    await asyncio.sleep(0.05)  # the auth job waits for the lock
    release.set()
    await asyncio.wait_for(waiting, 5)
    for _ in range(100):
        if len(made) >= 5:
            break
        await asyncio.sleep(0.01)
    stopping.set()
    await asyncio.wait_for(kept, 5)
    assert made == ["fetch 1", "auth", "fetch 2", "fetch 3", "fetch 4"]  # at most a batch
