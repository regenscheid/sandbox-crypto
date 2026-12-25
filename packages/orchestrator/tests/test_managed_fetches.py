# SPDX-License-Identifier: MIT
"""The managed skill sources' fetches (docs/specs/managed-connectors-and-skills.md, MC-34
to MC-40; fixture F11, and F10's state at control): asking one, its states and events,
the check of a fetch sandbox's result against its commit, the import, the license line,
the pass's budget, the routes of control's manager listener, and the host's fetch owner.
Every repository is a local one made here."""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest
from aiohttp import web

from sandbox_science.orchestrator import cli
from sandbox_science.orchestrator.control import ControlError, ControlStore
from sandbox_science.orchestrator.control.store import store_path
from sandbox_science.orchestrator.documents import USER
from sandbox_science.orchestrator.managed import Actor, ManagedRecords, Source, fetches, owner
from sandbox_science.orchestrator.managed.listener import add_routes
from sandbox_science.orchestrator.skills import (
    Fetched,
    SkillStore,
    Snapshot,
    from_git,
    objects,
    packs,
    snapshot,
)
from sandbox_science.orchestrator.skills.objects import WITHHELD, verified

from .control_versions import at_version

ADMIN = Actor(way="app", name="alice", sub="sub-alice", admin=True)
MEMBER = Actor(way="app", name="bob", sub="sub-bob")
OPERATOR = Actor(way="cli", name="andy")
SKILL = "---\nname: {0}\ndescription: The {0} skill.\n---\nBody of {0}; see ../{0}/x.md.\n"
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "commit.gpgsign=false"]
GIT += ["-c", "tag.gpgsign=false"]


@pytest.fixture
def records(tmp_path: Path) -> Iterator[ManagedRecords]:
    control = ControlStore(store_path(tmp_path / "state"))
    yield ManagedRecords(control)
    control.close()


def _repo(tmp_path: Path, files: dict[str, str], name: str = "repo") -> Path:
    repo = tmp_path / name
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    subprocess.run([*GIT, "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run([*GIT, "-C", str(repo), "add", "-A"], check=True)
    subprocess.run([*GIT, "-C", str(repo), "commit", "-qm", "one"], check=True)
    return repo


PACK = {
    "skills/alpha/SKILL.md": SKILL.format("alpha"),
    "skills/beta/SKILL.md": SKILL.format("beta"),
    "skills/beta/run.sh": "echo beta\n",
    "docs/notes.md": "not the pack\n",
    "LICENSE": "\n  Apache License 2.0\nmore\n",
}


def _git(repo: Path, *args: str, data: bytes | None = None) -> bytes:
    done = subprocess.run(["git", "-C", str(repo), *args], input=data, capture_output=True)
    assert done.returncode == 0, done.stderr
    return done.stdout


def _result(repo: Path, *, commit: str | None = None, objects: list[str] | None = None) -> bytes:
    """A fetch sandbox's result for every object the commit reaches, or ``objects``: what
    an honest fetch program sends for a pack at the top."""
    commit = commit or _git(repo, "rev-parse", "HEAD").decode().strip()
    if objects is None:
        listed = _git(repo, "rev-list", "--objects", "--no-walk", commit, f"{commit}^{{tree}}")
        objects = list(dict.fromkeys(line.split()[0].decode() for line in listed.splitlines()))
        tree = _git(repo, "ls-tree", "-r", "-t", f"{commit}").decode().splitlines()
        objects += [line.split()[2] for line in tree]
    batch = _git(
        repo, "cat-file", "--batch", data="\n".join(dict.fromkeys(objects)).encode() + b"\n"
    )
    header = {"version": 1, "format": "sha1", "commit": commit, "default_branch": "main"}
    return json.dumps(header).encode() + b"\n" + batch


def _object(kind: str, content: bytes) -> bytes:
    oid = hashlib.sha1(f"{kind} {len(content)}\0".encode() + content).hexdigest()  # noqa: S324 - git's object ID
    return f"{oid} {kind} {len(content)}\n".encode() + content + b"\n"


def test_a_result_that_chains_to_its_commit_is_the_pack_with_its_license(tmp_path):
    """MC-37, MC-40: every object's ID is computed and chains to the commit; the pack is
    chosen as from git, with its files, and the license at the repository's top is named
    with its first line that is not blank."""
    repo = _repo(tmp_path, PACK)
    fetched, signed = verified(_result(repo), origin=str(repo), ref=None, root=None)
    assert fetched.root == "skills"
    assert [f.path for f in fetched.files] == ["alpha/SKILL.md", "beta/SKILL.md", "beta/run.sh"]
    assert fetched.commit == _git(repo, "rev-parse", "HEAD").decode().strip()
    assert (fetched.default_branch, fetched.license, signed) == (
        "main",
        ("LICENSE", "Apache License 2.0"),
        (),
    )
    # The same pack read with the user's git is the same snapshot.
    from_user = from_git(str(repo))
    assert [(f.path, f.content) for f in from_user.files] == [
        (f.path, f.content) for f in fetched.files
    ]
    assert from_user.license == fetched.license


def test_a_result_that_does_not_chain_to_its_commit_is_refused(tmp_path):
    """F11: an object sent under another's ID, an object no tree of the commit names, a
    tree of the pack left out, another commit than the full hash asked, and a header that
    is not a result's are each refused, naming why and nothing of the content."""
    repo = _repo(tmp_path, PACK)
    honest = _result(repo)
    alpha = _git(repo, "rev-parse", "HEAD:skills/alpha/SKILL.md").decode().strip()
    # The blob's content changed, its ID kept.
    good = _git(repo, "cat-file", "blob", alpha)
    forged = honest.replace(good, good.replace(b"Body", b"Evil"))
    with pytest.raises(ControlError, match="sent under another ID"):
        verified(forged, origin=str(repo), ref=None, root=None)
    # A blob of its own ID, which no tree of the commit names.
    with pytest.raises(ControlError, match="do not chain to the commit"):
        verified(honest + _object("blob", b"planted"), origin=str(repo), ref=None, root=None)
    # The pack's directory's tree left out.
    skills = _git(repo, "rev-parse", "HEAD:skills/alpha").decode().strip()
    tree = _git(repo, "cat-file", "tree", skills)
    cut = honest.replace(f"{skills} tree {len(tree)}\n".encode() + tree + b"\n", b"")
    cut = cut.replace(f"{alpha} blob {len(good)}\n".encode() + good + b"\n", b"")
    with pytest.raises(ControlError, match="lacks a tree"):
        verified(cut, origin=str(repo), ref=None, root=None)
    with pytest.raises(ControlError, match=r"not 0+, which was asked"):
        verified(honest, origin=str(repo), ref="0" * 40, root=None)
    with pytest.raises(ControlError, match="header"):
        verified(b'{"version": 2}\n', origin=str(repo), ref=None, root=None)
    with pytest.raises(ControlError, match="cut short"):
        verified(honest[:-5], origin=str(repo), ref=None, root=None)


def test_a_signature_and_a_tag_are_recorded_and_a_blob_left_out_is_said_withheld(tmp_path):
    """MC-37: a commit that carries a signature and an annotated tag that names the commit
    are recorded, never required; a blob the result leaves out is left out by the fetch,
    over 1 MiB or withheld, which the sandbox decides and the check cannot tell apart."""
    repo = _repo(tmp_path, {"one/SKILL.md": SKILL.format("one"), "one/big.bin": "x"})
    tree = _git(repo, "rev-parse", "HEAD^{tree}").decode().strip()
    text = (
        f"tree {tree}\nauthor t <t@example.test> 0 +0000\ncommitter t <t@example.test> 0 +0000\n"
        "gpgsig -----BEGIN SSH SIGNATURE-----\n U1NIU0lH\n -----END SSH SIGNATURE-----\n\nsigned\n"
    )
    commit = _git(repo, "hash-object", "-t", "commit", "-w", "--stdin", data=text.encode())
    commit_id = commit.decode().strip()
    tag = f"object {commit_id}\ntype commit\ntag v1\ntagger t <t@example.test> 0 +0000\n\nv1\n"
    tag_id = _git(repo, "hash-object", "-t", "tag", "-w", "--stdin", data=tag.encode())
    big = _git(repo, "rev-parse", "HEAD:one/big.bin").decode().strip()
    listed = _git(repo, "ls-tree", "-r", "-t", commit_id).decode().splitlines()
    objects = [commit_id, tag_id.decode().strip(), tree, *[line.split()[2] for line in listed]]
    result = _result(repo, commit=commit_id, objects=[o for o in objects if o != big])
    result = result.replace(
        b'"default_branch": "main"', b'"default_branch": null, "tag": "%s"' % tag_id.strip()
    )
    fetched, signed = verified(result, origin=str(repo), ref=None, root=None)
    assert signed == ("commit",)
    assert fetched.skipped == ({"path": "one/big.bin", "reason": WITHHELD},)


def _source(records: ManagedRecords, repo: Path, *, model_pass: bool = False) -> None:
    body = Source(kind="git", origin=str(repo), model_pass=model_pass)
    records.add(ADMIN, "source", "crypto", body)


def test_a_fetch_is_asked_by_an_admin_once_at_a_time_and_each_ask_is_an_event(tmp_path, records):
    """MC-38, MC-42, MC-43, MC-4: an admin or the operator asks a fetch of a git source;
    a member, an archive source, a source there is not, a bad ref and a second open fetch
    are refused, each refusal an event."""
    repo = _repo(tmp_path, PACK)
    _source(records, repo)
    asked = fetches.ask(records, ADMIN, "crypto", "main")
    assert (asked.state, asked.ref, asked.actor) == ("asked", "main", ADMIN)
    with pytest.raises(ControlError, match="admins"):
        fetches.ask(records, MEMBER, "crypto")
    with pytest.raises(ControlError, match="still open"):
        fetches.ask(records, OPERATOR, "crypto")
    with pytest.raises(ControlError, match="no source"):
        fetches.ask(records, OPERATOR, "other")
    with pytest.raises(ControlError, match="a branch, a tag"):
        fetches.ask(records, OPERATOR, "crypto", "../main")
    records.add(ADMIN, "source", "packed", Source(kind="archive", origin="/srv/pack.zip"))
    with pytest.raises(ControlError, match="archive"):
        fetches.ask(records, ADMIN, "packed")
    events = records.events(kind="source", name="crypto")
    assert [(e.operation, e.outcome) for e in events][:5] == [
        ("fetch", "refused"), ("fetch", "refused"), ("fetch", "refused"), ("fetch", "done"),
        ("add", "done"),
    ]  # fmt: skip
    (pending,) = fetches.pending(records)
    assert (pending.origin, pending.ref, pending.path) == (str(repo), "main", None)


async def test_a_fetch_waits_for_its_host_then_ends_with_its_import(tmp_path, records):
    """F10 at control, MC-36, MC-38: a fetch waits as ``awaiting_source_host``, said once;
    the owner's pack is imported as a skill import is, ``done`` with its commit and license;
    a fetch of the same commit adds nothing; a fetch never moves a pin."""
    repo = _repo(tmp_path, PACK)
    _source(records, repo)
    fetch = fetches.ask(records, ADMIN, "crypto").fetch
    fetches.report(records, fetch, "awaiting_source_host", "not listed")
    waits = fetches.report(records, fetch, "awaiting_source_host", "not listed")
    assert waits.state == "awaiting_source_host"
    said = [e for e in records.events(kind="source") if e.operation == "fetched"]
    assert len(said) == 1
    fetches.report(records, fetch, "running")
    done = await fetches.complete(records, fetch, from_git(str(repo)))
    assert (done.state, done.commit, done.detail["unchanged"]) == (
        "done",
        _git(repo, "rev-parse", "HEAD").decode().strip(),
        False,
    )
    assert done.detail["license"] == {"file": "LICENSE", "line": "Apache License 2.0"}
    (imported,) = SkillStore(records.control).imports("crypto")
    assert imported.import_id == done.import_id
    with pytest.raises(ControlError, match="ended done"):
        fetches.report(records, fetch, "failed", "too late")
    again = fetches.ask(records, OPERATOR, "crypto").fetch
    unchanged = await fetches.complete(records, again, from_git(str(repo)))
    assert unchanged.detail["unchanged"] is True
    assert len(SkillStore(records.control).imports("crypto")) == 1


async def test_a_pack_the_import_refuses_fails_its_fetch_and_keeps_nothing(tmp_path, records):
    repo = _repo(tmp_path, {"skills/HEAD": "x", "skills/a/SKILL.md": SKILL.format("a")})
    _source(records, repo)
    fetch = fetches.ask(records, ADMIN, "crypto").fetch
    with pytest.raises(ControlError, match="git's own files"):
        from_git(str(repo))
    result = _result(repo)
    with pytest.raises(ControlError, match="git's own files"):
        verified(result, origin=str(repo), ref=None, root=None)
    failed = fetches.report(records, fetch, "failed", "git's own files")
    assert failed.state == "failed"
    assert SkillStore(records.control).imports() == []


async def test_the_pass_runs_within_its_budget_and_is_refused_past_it(tmp_path, records):
    """MC-39: a source with the pass on has it run by its owner's runner, within the
    budget; past it, or without a runner, the import is kept without derived metadata."""
    repo = _repo(tmp_path, PACK)
    _source(records, repo, model_pass=True)
    ran: list[str] = []

    async def runner(skills: SkillStore, snap: Snapshot) -> dict[str, object]:
        ran.append(snap.sha256)
        return {"derived": {"alias": "main"}, "cost": 0.25}

    fetch = fetches.ask(records, ADMIN, "crypto").fetch
    done = await fetches.complete(records, fetch, from_git(str(repo)), runner=runner)
    estimated = cast(dict[str, int], done.detail["pass"])["estimated"]
    assert ran
    assert done.detail["pass"] == {
        "estimated": estimated,
        "derived": {"alias": "main"},
        "cost": 0.25,
    }
    fetch = fetches.ask(records, ADMIN, "crypto").fetch
    refused = await fetches.complete(
        records, fetch, from_git(str(repo)), runner=runner, budget=estimated - 1
    )
    assert "past a fetch's" in cast(dict[str, str], refused.detail["pass"])["refused"]
    assert len(ran) == 1
    fetch = fetches.ask(records, ADMIN, "crypto").fetch
    skipped = await fetches.complete(records, fetch, from_git(str(repo)))
    assert "no model connection" in cast(dict[str, str], skipped.detail["pass"])["skipped"]


def test_removing_a_source_fails_its_open_fetch(tmp_path, records):
    """MC-45: a removed source's fetches stop."""
    _source(records, _repo(tmp_path, PACK))
    fetch = fetches.ask(records, ADMIN, "crypto").fetch
    records.remove(ADMIN, "source", "crypto", expected=1)
    (found,) = fetches.fetches(records)
    assert (found.fetch, found.state, found.detail) == (
        fetch, "failed", {"reason": "its source was removed"},
    )  # fmt: skip
    assert fetches.pending(records) == []
    # Its ending is an event of the source, as every fetch's is (MC-43).
    (said,) = [e for e in records.events(kind="source") if e.operation == "fetched"]
    assert (said.actor, said.detail["fetch"], said.detail["state"]) == (ADMIN, fetch, "failed")


def test_the_passes_usage_is_summed_by_the_store_over_the_latest_fetches(records):
    """MC-39, review of M6 (P6): what the import passes took, which the workspace's
    overview shows at each read, is summed by the store over the latest fetches, no
    fetch's detail parsed whole for it: a pass skipped or refused took nothing, a JSON
    true is no number, and a fetch past the bound counts no more."""
    said = [
        {"pass": {"estimated": 100, "derived": {"cost": 0.25}}},
        {"pass": {"estimated": 50}},
        {"pass": {"skipped": "no budget", "estimated": 7}},
        {"pass": {"refused": "past its budget", "estimated": 9, "derived": {"cost": 1}}},
        {"pass": "not an object"},
        {"pass": {"estimated": True, "derived": {"cost": True}}},
        {"reason": "no pass at all"},
    ]
    when = "2026-12-15T00:00:00+00:00"
    with records.control.write() as tx:
        for detail in said:
            tx.sql.execute(
                "INSERT INTO managed_fetches(source,origin,ref,path,state,actor,asked,changed,"
                "detail) VALUES('pack','https://example.org/p.git',NULL,NULL,'failed',?,?,?,?)",
                (OPERATOR.model_dump_json(), when, when, json.dumps(detail)),
            )
    assert fetches.pass_usage(records) == (150, 0.25)
    assert fetches.pass_usage(records, limit=6) == (50, None)
    assert fetches.pass_usage(records, limit=5) == (0, None)


def test_a_sources_latest_imports_are_read_alone(tmp_path, records):
    """Review of M6: the overview shows a source's latest fetched revisions, and the store
    reads those alone, not every import the source ever had."""
    skills = SkillStore(records.control)
    made = []
    for at in range(4):
        repo = _repo(tmp_path, {**PACK, "skills/alpha/SKILL.md": SKILL.format(f"alpha{at}")},
                     name=f"repo{at}")  # fmt: skip
        made.append(skills.add("crypto", snapshot(from_git(str(repo))), USER)[0].import_id)
    latest = [found.import_id for found in skills.imports("crypto", limit=2)]
    assert latest == made[:-3:-1]
    assert [found.import_id for found in skills.imports("crypto")] == made[::-1]


def _listener(records: ManagedRecords) -> web.Application:
    app = web.Application(client_max_size=64 * 1024 * 1024)

    async def body_of(request: web.Request, bound: int) -> bytes | web.Response:
        body = await request.read()
        return body if len(body) <= bound else web.json_response({}, status=413)

    add_routes(app, records, body_of)
    return app


async def test_the_manager_listener_gives_fetches_and_takes_their_results(
    tmp_path, records, aiohttp_client
):
    """MC-36, MC-37, F11: the manager reads the open fetches, says one runs, and hands its
    result: one that chains is imported, one that does not fails the fetch and keeps
    nothing."""
    repo = _repo(tmp_path, PACK)
    _source(records, repo)
    client = await aiohttp_client(_listener(records))
    fetch = fetches.ask(records, ADMIN, "crypto").fetch
    listed = await (await client.get("/managed/fetches")).json()
    assert listed == [
        {"fetch": fetch, "source": "crypto", "origin": str(repo), "ref": None, "path": None}
    ]
    said = await client.post(f"/managed/fetches/{fetch}/state", json={"state": "running"})
    assert (said.status, (await said.json())["state"]) == (200, "running")
    planted = _result(repo) + _object("blob", b"planted")
    answer = await (await client.post(f"/managed/fetches/{fetch}/result", data=planted)).json()
    assert (answer["state"], "do not chain" in answer["reason"]) == ("failed", True)
    assert SkillStore(records.control).imports() == []
    again = await client.post(f"/managed/fetches/{fetch}/result", data=_result(repo))
    assert again.status == 409
    fetch = fetches.ask(records, ADMIN, "crypto").fetch
    answer = await (
        await client.post(f"/managed/fetches/{fetch}/result", data=_result(repo))
    ).json()
    assert answer == {"fetch": fetch, "state": "done", "reason": None}
    assert len(SkillStore(records.control).imports("crypto")) == 1
    wrong = await client.post(f"/managed/fetches/{fetch}/state", json={"state": "done"})
    assert wrong.status == 400


async def test_the_hosts_fetch_owner_fetches_only_from_listed_hosts(tmp_path, records, monkeypatch):
    """MC-35, MC-36 on a host: a source on a host ``source_hosts`` lists is fetched with
    the user's git; one on another host, or a local path, waits for its host."""
    repo = _repo(tmp_path, PACK)
    # The user's git maps the URL to the local repository: no network.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{repo.as_uri()}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://git.example.test/pack")
    records.add(
        ADMIN, "source", "crypto", Source(kind="git", origin="https://git.example.test/pack")
    )
    records.add(ADMIN, "source", "local", Source(kind="git", origin=str(repo)))
    for source in ("crypto", "local"):
        fetches.ask(records, ADMIN, source)
    made = await owner.own(records, frozenset({"git.example.test"}))
    states = {found.source: (found.state, found.detail.get("reason")) for found in made}
    assert states == {
        "crypto": ("done", None),
        "local": (
            "awaiting_source_host",
            "a local path is not among the launcher's [skills] source_hosts",
        ),
    }
    waiting = await owner.own(records, frozenset())
    assert [found.state for found in waiting] == ["awaiting_source_host"]
    assert owner.source_host("git@github.com:o/r.git", ("ssh",)) == "github.com"
    assert owner.source_host("https://user@github.com/o/r") == "github.com"
    assert owner.source_host("ssh://github.com/o/r") is None


def test_the_cli_asks_a_fetch_and_lists_the_fetches(tmp_path, capsys):
    repo = _repo(tmp_path, PACK)
    state = ["--state-dir", str(tmp_path / "state")]
    assert cli.main(["managed", "source", "add", "crypto", "--git", str(repo), *state]) == 0
    assert cli.main(["managed", "fetch", "crypto", "--ref", "main", *state]) == 0
    assert cli.main(["managed", "fetch", "crypto", *state]) == 1
    capsys.readouterr()
    assert cli.main(["managed", "fetches", *state]) == 0
    (listed,) = json.loads(capsys.readouterr().out)
    assert (listed["state"], listed["ref"], listed["actor"]["way"]) == ("asked", "main", "cli")


def test_a_store_from_version_100_gains_the_fetches(tmp_path):
    """Version 101: an older store gains the table; a fetch that ended is kept as it
    ended, and no fetch is deleted."""
    path = store_path(tmp_path)
    with at_version(100):
        ControlStore(path).close()
    control = ControlStore(path)
    records = ManagedRecords(control)
    try:
        _source(records, _repo(tmp_path, PACK))
        fetch = fetches.ask(records, ADMIN, "crypto").fetch
        fetches.report(records, fetch, "failed", "no")
        with control.write() as tx, pytest.raises(Exception, match="kept as it ended"):
            tx.sql.execute("UPDATE managed_fetches SET state='asked' WHERE fetch_id=?", (fetch,))
        with control.write() as tx, pytest.raises(Exception, match="kept as it ended"):
            tx.sql.execute("DELETE FROM managed_fetches")
    finally:
        control.close()


def _crafted(*objects: tuple[str, bytes], commit_tree: str) -> bytes:
    commit = f"tree {commit_tree}\nauthor t <t@example.test> 0 +0000\n\nx\n".encode()
    commit_id = hashlib.sha1(f"commit {len(commit)}\0".encode() + commit).hexdigest()  # noqa: S324 - git's object ID
    header = {"version": 1, "format": "sha1", "commit": commit_id, "default_branch": None}
    sent = b"".join(_object(kind, content) for kind, content in objects)
    return json.dumps(header).encode() + b"\n" + _object("commit", commit) + sent


def _id(kind: str, content: bytes) -> str:
    return hashlib.sha1(f"{kind} {len(content)}\0".encode() + content).hexdigest()  # noqa: S324 - git's object ID


def test_a_crafted_tree_too_deep_or_naming_a_path_is_refused():
    """Objects of the right IDs can still be ones git never writes: a tree entry named as a
    path, and a tree deeper than any pack's, refuse the result."""
    skill = SKILL.format("a").encode()
    blob = _id("blob", skill)
    flat = b"100644 a/SKILL.md\0" + bytes.fromhex(blob)
    with pytest.raises(ControlError, match="name git does not write"):
        verified(
            _crafted(("blob", skill), ("tree", flat), commit_tree=_id("tree", flat)),
            origin="https://git.example.test/pack", ref=None, root=None,
        )  # fmt: skip
    trees: list[tuple[str, bytes]] = [("blob", skill)]
    inner = b"100644 SKILL.md\0" + bytes.fromhex(blob)
    for _ in range(70):
        trees.append(("tree", inner))
        inner = b"40000 d\0" + bytes.fromhex(_id("tree", inner))
    trees.append(("tree", inner))
    with pytest.raises(ControlError, match="folders deep"):
        verified(
            _crafted(*trees, commit_tree=_id("tree", inner)),
            origin="https://git.example.test/pack", ref=None, root=None,
        )  # fmt: skip


def test_a_sources_own_ref_must_be_a_ref_to_be_fetched(tmp_path, records):
    """The source's ref reaches git's command line in the fetch sandbox: one that is not a
    branch, a tag or a hash is refused when a fetch is asked."""
    body = Source(kind="git", origin="https://git.example.test/pack", ref="--upload-pack=x")
    records.add(ADMIN, "source", "crypto", body)
    with pytest.raises(ControlError, match="a branch, a tag"):
        fetches.ask(records, ADMIN, "crypto")
    assert fetches.ask(records, ADMIN, "crypto", "main").ref == "main"


def test_trees_naming_a_shared_subtree_again_and_again_are_bounded():
    """Review H1: a few trees of the right IDs, each naming the next twice, would make the
    walk visit 2^depth paths; every entry visited counts toward the listing's bound, trees
    and revisits included, so the result is refused at once."""
    trees: list[tuple[str, bytes]] = []
    inner = b""
    trees.append(("tree", inner))
    for _ in range(16):
        child = bytes.fromhex(_id("tree", inner))
        inner = b"40000 a\0" + child + b"40000 b\0" + child
        trees.append(("tree", inner))
    with pytest.raises(ControlError, match="too large to list"):
        verified(
            _crafted(*trees, commit_tree=_id("tree", inner)),
            origin="https://git.example.test/pack", ref=None, root=None,
        )  # fmt: skip


def test_modes_are_read_as_git_reads_them():
    """Review L2: a zero-padded tree mode is a tree's, and a regular file's mode other than
    644 or 755 is a file's, executable by its owner's bit."""
    skill = SKILL.format("a").encode()
    blob, tool = _id("blob", skill), _id("blob", b"echo\n")
    inner = b"100664 SKILL.md\0" + bytes.fromhex(blob) + b"100775 run.sh\0" + bytes.fromhex(tool)
    top = b"040000 a\0" + bytes.fromhex(_id("tree", inner))
    fetched, _ = verified(
        _crafted(("blob", skill), ("blob", b"echo\n"), ("tree", inner), ("tree", top),
                 commit_tree=_id("tree", top)),
        origin="https://git.example.test/pack", ref=None, root=None,
    )  # fmt: skip
    assert [(f.path, f.executable) for f in fetched.files] == [
        ("a/SKILL.md", False), ("a/run.sh", True),
    ]  # fmt: skip


def test_a_full_hash_in_capitals_is_checked_and_kept_in_lower_case(tmp_path, records):
    """Review L1: git reads a full hash in either case, so one in capitals is checked
    against the commit, and a fetch keeps it in lower case."""
    repo = _repo(tmp_path, PACK)
    with pytest.raises(ControlError, match="which was asked"):
        verified(_result(repo), origin=str(repo), ref="A" * 40, root=None)
    head = _git(repo, "rev-parse", "HEAD").decode().strip()
    fetched, _ = verified(_result(repo), origin=str(repo), ref=head.upper(), root=None)
    assert fetched.commit == head
    _source(records, repo)
    assert fetches.ask(records, ADMIN, "crypto", head.upper()).ref == head


def test_a_fetch_keeps_the_inputs_it_was_asked_with(tmp_path, records):
    """Review L6: the origin, ref and path a fetch makes are fixed when it is asked: a
    change of the source after that is a later fetch's, and the owner is given the fetch's."""
    repo = _repo(tmp_path, PACK)
    _source(records, repo)
    asked = fetches.ask(records, ADMIN, "crypto", "main")
    changed = Source(kind="git", origin="https://git.example.test/other", ref="v2", path="x")
    records.change(ADMIN, "source", "crypto", changed, expected=1)
    (pending,) = fetches.pending(records)
    assert (pending.origin, pending.ref, pending.path) == (str(repo), "main", None)
    assert (asked.origin, asked.ref, asked.path) == (str(repo), "main", None)


def test_an_open_fetch_can_be_cancelled_and_another_asked(tmp_path, records, capsys):
    """Review L10: an admin or the operator ends an open fetch, with its event, and may ask
    another; a member may not, and there is nothing to cancel without one."""
    _source(records, _repo(tmp_path, PACK))
    fetch = fetches.ask(records, ADMIN, "crypto").fetch
    with pytest.raises(ControlError, match="admins"):
        fetches.cancel(records, MEMBER, "crypto")
    ended = fetches.cancel(records, OPERATOR, "crypto")
    assert (ended.fetch, ended.state, ended.detail) == (
        fetch, "failed", {"reason": "cancelled by cli:andy"},
    )  # fmt: skip
    said = [e for e in records.events(kind="source") if e.operation == "fetched"]
    assert said[0].actor == OPERATOR
    with pytest.raises(ControlError, match="no open fetch"):
        fetches.cancel(records, OPERATOR, "crypto")
    assert fetches.ask(records, ADMIN, "crypto").state == "asked"


async def test_an_import_is_the_askers_and_a_withheld_file_is_counted(tmp_path, records):
    """Notes and review L3: the import records who asked the fetch, and the fetch's detail
    counts the files the sandbox left out."""
    repo = _repo(tmp_path, PACK)
    _source(records, repo)
    fetch = fetches.ask(records, ADMIN, "crypto").fetch
    run = _git(repo, "rev-parse", "HEAD:skills/beta/run.sh").decode().strip()
    content = _git(repo, "cat-file", "blob", run)
    withheld = _result(repo).replace(f"{run} blob {len(content)}\n".encode() + content + b"\n", b"")
    fetched, _ = verified(withheld, origin=str(repo), ref=None, root=None)
    done = await fetches.complete(records, fetch, fetched)
    assert done.detail["withheld"] == 1
    with records.control.read() as tx:
        (author,) = tx.sql.execute("SELECT author FROM skill_imports").fetchone()
    assert json.loads(author)["user"] == "alice"


def test_the_estimate_counts_bytes_so_other_scripts_weigh_what_they_cost(tmp_path):
    """Reviews L4 and L-c: ASCII counts at four bytes a token, and every byte of another
    character as a token, so text no tokenizer has seen cannot pass the budget at a
    fraction of what it costs."""
    latin = _repo(tmp_path, {"skills/a/SKILL.md": SKILL.format("a") + "x" * 3000}, "latin")
    other = _repo(tmp_path, {"skills/a/SKILL.md": SKILL.format("a") + "格" * 3000}, "other")
    small, large = (fetches.estimate(snapshot(from_git(str(repo)))) for repo in (latin, other))
    # About 1,500 characters of each body are embedded: a quarter token each in the first,
    # three tokens each (three bytes of UTF-8) in the second.
    assert large - small > 1400 * 3 - 1500 // 4


def test_a_reason_keeps_no_control_character(tmp_path, records):
    _source(records, _repo(tmp_path, PACK))
    fetch = fetches.ask(records, ADMIN, "crypto").fetch
    failed = fetches.report(records, fetch, "failed", "git: \x1b[31mno\x07\r\n")
    assert failed.detail["reason"] == "git:  [31mno   "


def test_a_tree_entrys_mode_and_name_are_bounded_before_they_are_read():
    """Re-review HIGH: a mode of more than git's 7 bytes, zero-padded to stay a tree's, and
    a name of more than 255 bytes, refuse the result before either is sliced or decoded."""
    skill = SKILL.format("a").encode()
    blob = bytes.fromhex(_id("blob", skill))
    padded = b"0000000040000 a\0" + bytes.fromhex(_id("tree", b"100644 SKILL.md\0" + blob))
    named = b"100644 " + b"n" * 256 + b"\0" + blob
    for tree, why in ((padded, "mode over 7 bytes"), (named, "name over 255 bytes")):
        with pytest.raises(ControlError, match=why):
            verified(
                _crafted(("blob", skill), ("tree", tree), commit_tree=_id("tree", tree)),
                origin="https://git.example.test/pack", ref=None, root=None,
            )  # fmt: skip


def test_the_paths_a_walk_builds_are_bounded():
    """Re-review HIGH: every path below a folder repeats its name, so a deep chain of long
    names over many entries builds far more than it was sent: past a budget, it is refused,
    though each path alone would only be left out of the pack."""
    skill = SKILL.format("a").encode()
    blob = bytes.fromhex(_id("blob", skill))
    leaf = b"".join(
        b"100644 " + f"{i:04d}".encode() + b"x" * 251 + b"\0" + blob for i in range(1100)
    )
    trees: list[tuple[str, bytes]] = [("blob", skill), ("tree", leaf)]
    inner = leaf
    for _ in range(60):
        inner = b"40000 " + b"d" * 255 + b"\0" + bytes.fromhex(_id("tree", inner))
        trees.append(("tree", inner))
    own = b"100644 SKILL.md\0" + blob
    skills = b"40000 a\0" + bytes.fromhex(_id("tree", own)) + b"40000 z\0"
    skills += bytes.fromhex(_id("tree", inner))
    top = b"40000 skills\0" + bytes.fromhex(_id("tree", skills))
    trees += [("tree", own), ("tree", skills), ("tree", top)]
    with pytest.raises(ControlError, match="paths are too long to list"):
        verified(
            _crafted(*trees, commit_tree=_id("tree", top)),
            origin="https://git.example.test/pack", ref=None, root=None,
        )  # fmt: skip


def test_any_failure_in_reading_a_result_refuses_it(tmp_path, monkeypatch, caplog):
    """Re-review HIGH: whatever fails in reading an untrusted result refuses it, so its
    fetch fails, rather than being an error of control's listener; and it is logged by its
    kind, so that a fault of control's own stays seen."""
    repo = _repo(tmp_path, PACK)

    def failing(*args: object) -> None:
        raise ValueError("something nobody foresaw")

    monkeypatch.setattr(objects, "select", failing)
    with pytest.raises(ControlError, match=r"cannot be read \(ValueError\)"):
        verified(_result(repo), origin=str(repo), ref=None, root=None)
    assert "a fetch result could not be read: ValueError" in caplog.text


async def test_a_fetch_cancelled_while_its_pack_is_imported_keeps_nothing(
    tmp_path, records, monkeypatch
):
    """Re-review L-b: the import checks in its own transaction that its fetch is still
    open, so a cancel that lands while the pack is read keeps no import; and the host's
    owner goes on with its other fetches."""
    for source in ("crypto", "other"):
        _repo(tmp_path, PACK, source)
    # The user's git maps the host to the local repositories: no network.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{tmp_path.as_uri()}/.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://git.example.test/")
    for source in ("crypto", "other"):
        body = Source(kind="git", origin=f"https://git.example.test/{source}")
        records.add(ADMIN, "source", source, body)
        fetches.ask(records, ADMIN, source)
    real = snapshot

    def cancelling(fetched: Fetched) -> Snapshot:
        if fetches.fetches(records, "crypto")[0].state != "failed":
            fetches.cancel(records, OPERATOR, "crypto")  # as an admin does, meanwhile
        return real(fetched)

    monkeypatch.setattr(fetches, "snapshot", cancelling)
    made = await owner.own(records, frozenset({"git.example.test"}))
    assert [found.source for found in made] == ["other"]
    (crypto,) = fetches.fetches(records, "crypto")
    assert (crypto.state, crypto.import_id) == ("failed", None)
    assert [found.source for found in SkillStore(records.control).imports()] == ["other"]


async def test_control_goes_on_while_a_fetchs_pack_is_read(tmp_path, records, monkeypatch):
    """A pack at its limits takes seconds to read: the event loop answers meanwhile. One
    whose front matter takes over the limit fails its fetch, with why."""
    _source(records, _repo(tmp_path, PACK))
    fetch = fetches.ask(records, ADMIN, "crypto").fetch
    loop, real = asyncio.get_running_loop(), snapshot

    def reading(fetched: Fetched) -> Snapshot:
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0), loop).result(timeout=10)
        return real(fetched)

    monkeypatch.setattr(fetches, "snapshot", reading)
    monkeypatch.setattr(packs, "SKILL_SECONDS", -1.0)
    failed = await fetches.complete(records, fetch, from_git(str(tmp_path / "repo")))
    assert failed.state == "failed"
    assert "front matter took over" in str(failed.detail["reason"])
    monkeypatch.undo()
    monkeypatch.setattr(fetches, "snapshot", reading)
    fetch = fetches.ask(records, ADMIN, "crypto").fetch
    assert (await fetches.complete(records, fetch, from_git(str(tmp_path / "repo")))).import_id


async def test_a_fetch_cancelled_during_its_pass_keeps_no_import(tmp_path, records):
    """Re-review L-f: the pass runs before the import, and the import and the fetch's end
    are one transaction that finds the fetch still open, so a cancel while the pass runs
    keeps no import a pin could name; what the pass cost is an event of the source."""
    repo = _repo(tmp_path, PACK)
    _source(records, repo, model_pass=True)
    fetch = fetches.ask(records, ADMIN, "crypto").fetch

    async def cancelled_meanwhile(skills: SkillStore, snap: Snapshot) -> dict[str, object]:
        fetches.cancel(records, OPERATOR, "crypto")
        return {"derived": {"alias": "main"}, "cost": 0.25}

    with pytest.raises(ControlError, match="no import is kept"):
        await fetches.complete(records, fetch, from_git(str(repo)), runner=cancelled_meanwhile)
    assert SkillStore(records.control).imports() == []
    (ended,) = fetches.fetches(records)
    assert (ended.state, ended.import_id, ended.detail) == (
        "failed", None, {"reason": "cancelled by cli:andy"},
    )  # fmt: skip
    (paid,) = [e for e in records.events(kind="source") if e.operation == "pass"]
    assert paid.detail["fetch"] == fetch
    assert cast(dict[str, object], paid.detail["pass"])["cost"] == 0.25


def test_a_mode_git_does_not_read_refuses_the_result():
    """Re-review L-g: a mode is octal digits alone, as git reads one: a sign, an underscore
    or white space, which Python's own reading of a number takes, refuse the result."""
    skill = SKILL.format("a").encode()
    inner = b"100644 SKILL.md\0" + bytes.fromhex(_id("blob", skill))
    for mode in (b"\t40000", b"+40000", b"4_0000", b"40000\n"):
        top = mode + b" a\0" + bytes.fromhex(_id("tree", inner))
        with pytest.raises(ControlError, match="mode git does not read"):
            verified(
                _crafted(("blob", skill), ("tree", inner), ("tree", top),
                         commit_tree=_id("tree", top)),
                origin="https://git.example.test/pack", ref=None, root=None,
            )  # fmt: skip


async def test_the_hosts_owner_takes_the_pass_budget_it_is_given(tmp_path, records, monkeypatch):
    """Re-review notes: the pass's budget is the operator's setting, given to the host's
    owner ([skills] pass_budget), not only the default."""
    repo = _repo(tmp_path, PACK)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{repo.as_uri()}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://git.example.test/pack")
    body = Source(kind="git", origin="https://git.example.test/pack", model_pass=True)
    records.add(ADMIN, "source", "crypto", body)
    fetches.ask(records, ADMIN, "crypto")

    async def runner(skills: SkillStore, snap: Snapshot) -> dict[str, object]:
        raise AssertionError("a pass past its budget is not run")

    (done,) = await owner.own(records, frozenset({"git.example.test"}), runner, budget=10)
    assert "past a fetch's 10" in cast(dict[str, str], done.detail["pass"])["refused"]


async def test_a_pass_its_budget_refuses_keeps_none_of_its_pack_first(
    tmp_path, records, monkeypatch
):
    """Final check L-h: a pass's snapshot is kept before the import only for a pass that
    runs, so a fetch cancelled after its budget refused the pass leaves no content."""
    repo = _repo(tmp_path, PACK)
    _source(records, repo, model_pass=True)
    fetch = fetches.ask(records, ADMIN, "crypto").fetch
    kept: list[Snapshot] = []
    monkeypatch.setattr(SkillStore, "keep", lambda self, snap: kept.append(snap))

    async def runner(skills: SkillStore, snap: Snapshot) -> dict[str, object]:
        raise AssertionError("a pass past its budget is not run")

    done = await fetches.complete(records, fetch, from_git(str(repo)), runner=runner, budget=1)
    assert "past a fetch's 1" in cast(dict[str, str], done.detail["pass"])["refused"]
    assert kept == []
    fetch = fetches.ask(records, ADMIN, "crypto", ref="main").fetch

    async def run(skills: SkillStore, snap: Snapshot) -> dict[str, object]:
        return {"derived": {}}

    await fetches.complete(records, fetch, from_git(str(repo)), runner=run)
    assert len(kept) == 1
