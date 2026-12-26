# SPDX-License-Identifier: MIT
"""The Kubernetes runtime manager's connector sandboxes (docs/specs/connector-sandboxes.md,
CS-10, CS-25, CS-28 to CS-31, CS-39) against the fake OpenShell CLI, a fake control and a
worker that answers each project's fence inputs as the test says:

- connectors are made only while the runtime has a record, each from its project's policy
  revision with one of its project's anchor claims mounted and none of OpenShell's own
  workspace claims, its files in a private directory under ``/tmp``, and ``request stop
  --delete`` ends them;
- a project's connectors mount its two anchor claims in turn: no claim is ever mounted by
  two sandboxes at once, and a replacement that finds both mounted waits, within its
  bound, saying so;
- a record the gateway settles is taken up, and only an uncertain one blocks its project
  alone, until the operator's ``request replace-connector`` settles it;
- a control restart, and the manager's own, attach every connector again with a new token
  and make none anew; a new policy revision fences the old connector first;
- beside connectors the runtime's sandbox is never bound, and ``request replace`` removes
  the binding an earlier runtime sandbox of the direct path kept;
- ``request refresh-provider`` asks the Pod's next start to update the provider.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from sandbox_science.launcher.config import LauncherError
from sandbox_science.launcher.infrastructure import RecoveryState
from sandbox_science.launcher.runtime_manager import RuntimeManager
from sandbox_science.launcher.runtime_manager.connectors import CREATE_GRACE, REMOTE
from sandbox_science.launcher.runtime_manager.settings import (
    ANCHOR_PATH,
    ManagerConnectors,
    connector_driver_config,
)
from sandbox_science.launcher.state import private_dir

from .manager_support import KATA, live_connectors
from .test_connector_owner import Worker
from .test_direct_mcp import LATTICE, SERVER, direct_files
from .test_runtime_manager import (
    Bindings,
    Site,
    eventually,
    running,
    serving,
)
from .test_runtime_manager import direct_files as direct_settings
from .test_runtime_manager import site as site

pytestmark = pytest.mark.slow

PROJECTS = ("crypto", "lattice")
PAPERS = "papers"
CLAIMS = {
    project: (f"research-anchor-{project}-a", f"research-anchor-{project}-b")
    for project in PROJECTS
}
"""The two anchor claims of each project's slot (MC-28): the manager gave crypto slot 0 and
lattice slot 1 before these tests' managers start (``slotted``)."""
SLOTS = [list(CLAIMS[project]) for project in PROJECTS]
PROJECT_LABEL = "sandbox-science.io/project"


def anchored(claim: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """A connector sandbox's volumes and mounts with ``claim`` mounted read-only under
    ``/sandbox``, and nothing else."""
    return (
        [
            {
                "name": "connector-anchor",
                "persistent_volume_claim": {"claim_name": claim, "read_only": True},
            }
        ],
        [{"name": "connector-anchor", "mount_path": ANCHOR_PATH, "read_only": True}],
    )


def mounted(driver_config: str) -> str:
    """The one anchor claim a connector sandbox's driver config mounts, read-only."""
    kubernetes = json.loads(driver_config)["kubernetes"]
    (volume,) = kubernetes["volumes"]
    claim: str = volume["persistent_volume_claim"]["claim_name"]
    found = (kubernetes["volumes"], kubernetes["containers"]["agent"]["volume_mounts"])
    assert found == anchored(claim)
    return claim


def claim_violations(tmp_path: Path) -> list[str]:
    """What the fake gateway's state and journal under ``tmp_path`` show against CS-39:
    every connector sandbox asked for mounts one of its project's anchor claims read-only
    and no other claim, and none a claim another sandbox mounts until the gateway confirmed
    that one gone (``sandbox gone``), never merely asked to delete it."""
    state = tmp_path / "openshell.json"
    created = json.loads(state.read_text()).get("created", []) if state.exists() else []
    found: list[str] = []
    claims: dict[str, str] = {}
    for made in created:
        if made["name"].startswith("ss-conn-"):
            if made["driver_config"] is None:
                found.append(f"{made['name']} has no driver config")
                continue
            claims[made["name"]] = claim = mounted(made["driver_config"])
            if claim not in CLAIMS[made["labels"][PROJECT_LABEL]]:
                found.append(f"{made['name']} mounts {claim}, not one of its project's")
    journal = tmp_path / "journal"
    holders: dict[str, str] = {}
    for step in journal.read_text().splitlines() if journal.exists() else ():
        words = step.split()
        if words[1:3] == ["sandbox", "create"] and words[3] in claims:
            claim = claims[words[3]]
            if claim in holders:
                found.append(f"{words[3]} mounted {claim}, still {holders[claim]}'s")
            holders[claim] = words[3]
        elif words[1:3] == ["sandbox", "gone"]:
            holders = {claim: name for claim, name in holders.items() if name != words[3]}
    return found


@pytest.fixture(autouse=True)
def every_connector_mounts_an_idle_anchor_claim(tmp_path: Path) -> Iterator[None]:
    """CS-39, after each test: ``claim_violations`` finds none, the replacements and
    recoveries included."""
    yield
    assert claim_violations(tmp_path) == []


def managed(projects: dict[str, list[str]] | None = None) -> dict[str, Any]:
    """The managed connectors control answers: crypto and lattice each assigned the server,
    with its credential header and adopted provider, and papers, unless ``projects`` says
    otherwise."""
    credentials = {"CF-Access-Client-Id": "CF_ACCESS_CLIENT_ID"}
    return {
        "revision": 1,
        "servers": {SERVER: {"headers": credentials, "provider": SERVER}, PAPERS: {}},
        "projects": projects if projects is not None else {p: [SERVER, PAPERS] for p in PROJECTS},
    }


def slotted(site: Site, *projects: str) -> None:
    """Each of ``projects`` holding the slot of its index, as a manager gave them."""
    for slot, project in enumerate(projects):
        directory = site.root / "connectors" / project
        directory.mkdir(parents=True, exist_ok=True)
        for made in (site.root, site.root / "connectors", directory):
            made.chmod(0o700)
        found = directory / "slot.json"
        found.write_text(json.dumps({"slot": slot}))
        found.chmod(0o600)


def connector_settings(site: Site, *, anchor: bool = True) -> dict[str, Any]:
    """Connector sandboxes for crypto (the example policy's server) and lattice (its papers
    server, the other left out by its policy), as the site generator writes them, and the
    managed records control answers, each project holding its slot."""
    files = direct_files(site.tmp_path)
    token = site.tmp_path / "secret" / "manager-worker.token"
    token.write_text("test-secret-manager-worker")
    if site.control.managed is None:
        site.control.managed = managed()
        slotted(site, *PROJECTS)
    return {
        "worker": {
            "url": "https://worker.example.test:8100",
            "ca_file": str(site.tls.certificate),
            "token_file": str(token),
            "project": "crypto",
        },
        "connectors": {
            "url": "https://control.example.test:8445",
            "projects": list(PROJECTS),
            "ceiling_file": str(files / "pool-ceiling.yaml"),
            "targets_file": str(files / "targets.yaml"),
            "providers": [SERVER],
            "placement": {
                **KATA,
                "requests": {
                    "cpu_millicores": 100,
                    "memory_mib": 256,
                    "ephemeral_storage_mib": 256,
                },
                "limits": {"cpu_millicores": 1000, "memory_mib": 768, "ephemeral_storage_mib": 512},
            },
            **({"anchor": {"slots": SLOTS}} if anchor else {}),
        },
    }


def worker(site: Site) -> Worker:
    files = direct_files(site.tmp_path)
    return Worker({"crypto": (files / "policy.yaml").read_bytes(), "lattice": LATTICE.encode()})


def manager(
    site: Site,
    found: Worker,
    bindings: Bindings | None = None,
    *,
    drain: float = 0.3,
    claim_wait: float | None = None,
    **changes: Any,
) -> RuntimeManager:
    settings = connector_settings(site) | changes
    return RuntimeManager(
        site.settings(**settings),
        binding=bindings,
        classifications=found.read,
        connector_api=found,
        poll=0.02,
        health_interval=0.05,
        delays=(0.02,) * 6,
        gateway_backoff=(0.05, 0.2),
        gateway_interval=0.5,
        connector_poll=0.05,
        connector_drain=drain,
        connector_claim_wait=claim_wait,
        connector_delete_delays=(0.2, 0.5, 1.0),
        connector_delete_bound=60.0,
    )


def connectors(site: Site) -> dict[str, dict[str, Any]]:
    """The fake gateway's connector sandboxes, by name."""
    return {
        name: sandbox
        for name, sandbox in site.fake()["sandboxes"].items()
        if name.startswith("ss-conn-")
    }


def created(site: Site) -> list[dict[str, Any]]:
    """Every connector sandbox the fake gateway was asked to create, deleted ones included."""
    return [made for made in site.fake().get("created", []) if made["name"].startswith("ss-conn-")]


def of(site: Site, project: str) -> list[str]:
    """The names of the project's connector sandboxes in the fake gateway."""
    return [
        name
        for name, sandbox in connectors(site).items()
        if sandbox.get("labels", {}).get("sandbox-science.io/project") == project
    ]


def connected(site: Site, *projects: str) -> bool:
    """Each project has one connector sandbox whose process runs, and status says so."""
    try:
        shown = site.status().get("connectors", {})
    except (FileNotFoundError, ValueError):
        return False
    running_in = set(live_connectors(site.tmp_path).values())
    return all(
        len(names := of(site, project)) == 1
        and names[0] in running_in
        and str(shown.get(project, "")).partition("; kept ")[0] == f"running in {names[0]}"
        for project in projects
    )


def token_of(site: Site, name: str) -> str:
    return site.uploaded(name, "connector.token").strip()


def in_private_directory(site: Site, name: str, policy: str) -> None:
    """A connector's files go into ``REMOTE`` under ``/tmp``, made mode 700 before anything
    is uploaded, which its policy lets it write: without a workspace claim ``/sandbox`` is
    the image's. Its process reads its settings there."""
    steps = [
        step for step in site.steps() if step.split()[1:3] in (["exec", name], ["upload", name])
    ]
    made = steps.index(f"openshell exec {name} mkdir -p {REMOTE}")
    private = steps.index(f"openshell exec {name} chmod 700 {REMOTE}")
    uploads = [index for index, step in enumerate(steps) if step.split()[1] == "upload"]
    assert made < private < min(uploads)
    assert all(steps[index].split()[-1].startswith(f"{REMOTE}/") for index in uploads)
    assert any(step.endswith(f" --settings {REMOTE}/connector.json") for step in steps)
    assert "/tmp" in yaml.safe_load(policy)["filesystem_policy"]["read_write"]


async def test_connectors_are_made_while_the_runtime_has_a_record_and_go_with_its_teardown(
    site: Site,
) -> None:
    """CS-25 and CS-39: nothing before the bootstrap; then each project's connector sandbox,
    labelled for it, with its own fence and providers and the first of its project's
    anchor claims mounted read-only, its files in a private directory under ``/tmp``,
    bound to its revision and holding its own token; the runtime's sandbox has
    no MCP egress, provider, label or binding. ``request stop --delete`` deletes them all
    by identity, unbound, and nothing makes them again."""
    site.set_fake(providers=[SERVER])
    found, bindings = worker(site), Bindings()
    async with serving(manager(site, found, bindings)) as serving_manager:
        await site.ticks()
        assert connectors(site) == {}
        assert site.count("openshell sandbox create") == 0
        assert await site.ask(serving_manager, "bootstrap") is None
        await eventually(running(site))
        await eventually(lambda: connected(site, "crypto"), describe="crypto's connector")
        # Lattice's policy declares papers alone: its connector serves that one server.
        await eventually(lambda: connected(site, "lattice"), describe="lattice's connector")
        record = site.record()
        assert record is not None
        runtime = site.fake()["sandboxes"][record["name"]]
        assert "labels" not in runtime
        assert runtime.get("providers", []) == []
        assert "mcp-" not in runtime["policy"]
        assert "volumes" not in json.loads(runtime["driver_config"])["kubernetes"]
        assert bindings.calls == []  # the runtime's sandbox is never bound beside connectors
        for project in PROJECTS:
            (name,) = of(site, project)
            sandbox = connectors(site)[name]
            assert mounted(sandbox["driver_config"]) == CLAIMS[project][0]
            kubernetes = json.loads(sandbox["driver_config"])["kubernetes"]
            assert kubernetes["pod"]["runtime_class_name"] == "kata"
            assert kubernetes["containers"]["agent"]["resources"]["limits"]["memory"] == str(
                768 * 1024**2
            )
            assert "sandbox-science-connector-control" in sandbox["policy"]
            assert "control.example.test" in sandbox["policy"]
            assert token_of(site, name) == site.control.connector_token(project)
            settings = json.loads(site.uploaded(name, "connector.json"))
            assert settings["project"] == project
            assert settings["control_url"] == "https://control.example.test:8445/connector"
            assert settings["control_ca_file"] == f"{REMOTE}/control-ca.crt"
            assert settings["token_file"] == f"{REMOTE}/connector.token"
            assert site.uploaded(name, "control-ca.crt") == site.tls.certificate.read_text()
            in_private_directory(site, name, sandbox["policy"])
        crypto, lattice = (connectors(site)[of(site, p)[0]] for p in PROJECTS)
        assert crypto.get("providers") == [SERVER]
        assert lattice.get("providers", []) == []
        assert f"mcp-{SERVER}" in crypto["policy"]
        assert f"mcp-{SERVER}" not in lattice["policy"]
        assert sorted(event[1] for event in found.events if event[0] == "bind") == sorted(PROJECTS)
        # The token is never on the manager's volume.
        for project in PROJECTS:
            token = site.control.connector_token(project)
            assert token is not None
            for path in site.root.rglob("*"):
                if path.is_file():
                    assert token not in path.read_text(errors="replace")
        ids = {sandbox["id"] for sandbox in connectors(site).values()}
        assert await site.ask(serving_manager, "stop") is None
        assert connectors(site) == {}
        assert ids <= set(found.unbound)
        assert site.record() is None
        await site.ticks()
        assert connectors(site) == {}
        assert site.status()["connectors"] == dict.fromkeys(
            PROJECTS, "not made: the runtime has no sandbox recorded"
        )


async def test_the_manager_makes_no_connector_without_an_anchor(site: Site) -> None:
    """Without the anchor claims no connector sandbox is made, so none ever gets
    OpenShell's own workspace claim; the fence, which comes before anything that can fail,
    registers the project with no server."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    async with serving(manager(site, found, **connector_settings(site, anchor=False))) as m:
        assert await site.ask(m, "bootstrap") is None
        await eventually(running(site))

        def refused() -> bool:
            journal = site.root / "connectors" / "crypto" / "infrastructure-recovery.json"
            if not journal.exists():
                return False
            return "anchor claim" in (json.loads(journal.read_text()).get("error") or "")

        await eventually(refused, describe="the refusal of crypto's connector")
        assert connectors(site) == {}
        issues = [issue for issued in site.control.connector_issues.values() for issue in issued]
        assert issues
        assert all((issue.servers, issue.token) == ((), None) for issue in issues)


def test_every_connector_driver_config_mounts_one_of_its_projects_anchor_claims(
    tmp_path: Path,
) -> None:
    """The one place a connector's driver config is made mounts the claim asked for,
    read-only, when it is one of an anchor slot's two (MC-28); it refuses a claim of no
    slot's, a pair no slot has, and any without the anchor claims. The settings name each
    slot's two claims, each claim one slot's, in the one layout built, and the deployment's
    projects once each."""
    placement = {
        **KATA,
        "requests": {"cpu_millicores": 100, "memory_mib": 256, "ephemeral_storage_mib": 256},
        "limits": {"cpu_millicores": 1000, "memory_mib": 768, "ephemeral_storage_mib": 512},
    }
    base: dict[str, Any] = {
        "url": "https://control.example.test:8445",
        "projects": list(PROJECTS),
        "ceiling_file": str(tmp_path / "ceiling.yaml"),
        "targets_file": str(tmp_path / "targets.yaml"),
        "placement": placement,
    }
    paired = ManagerConnectors.model_validate(base | {"anchor": {"slots": SLOTS}})
    crypto = CLAIMS["crypto"]
    for claim in crypto:
        assert mounted(connector_driver_config(paired, crypto, claim)) == claim
    unanchored = ManagerConnectors.model_validate(base)
    for connectors, pair, claim in (
        (paired, crypto, CLAIMS["lattice"][0]),
        (paired, ("research-anchor-other-a", "research-anchor-other-b"), "research-anchor-other-a"),
        (unanchored, crypto, crypto[0]),
    ):
        with pytest.raises(LauncherError, match="no connector is made"):
            connector_driver_config(connectors, pair, claim)
    for placement_change in ({"runtime_class_name": "runc"}, {"node_selector": {}}):
        with pytest.raises(ValidationError, match=r"Kata|amd64"):
            ManagerConnectors.model_validate(base | {"placement": placement | placement_change})
    (first, second) = crypto
    for changes in (
        {"anchor": {"slots": [[first, first]]}},
        {"anchor": {"slots": [[first, second], [second, first]]}},
        {"anchor": {"slots": SLOTS, "mode": "shared"}},
        {"anchor": {"slots": []}},
        {"projects": ["crypto", "crypto"]},
    ):
        with pytest.raises(ValidationError):
            ManagerConnectors.model_validate(base | changes)


@pytest.mark.parametrize(
    "recorded",
    ["no ID, absent", "no ID, absent, its create recent", "no ID, present", "another ID"],
)
async def test_a_record_the_gateway_settles_is_taken_up_and_only_an_uncertain_one_blocks(
    site: Site, recorded: str
) -> None:
    """CS-25: crypto's record with no ID is looked up at the gateway: absent once its
    create's bound and OpenShell's have passed, it is cleared; absent before, it is kept,
    holding its claim, since a sandbox may still come up under it, and crypto's connector
    mounts the other; present, it takes the ID the gateway reports, and that sandbox is
    deleted by it. Each way crypto's connector is made. A name the gateway reports under
    another ID blocks crypto alone, said in status, and fences it: the teardown refuses it,
    saying so, and leaves that sandbox alone, and so does ``request replace-connector
    --project crypto``, answered at once, which drops the record, so that crypto's connector
    is made. Lattice's is made throughout."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    name = "ss-conn-0123456789"
    records = private_dir(private_dir(private_dir(site.root) / "connectors") / "crypto")
    record = private_dir(records / "records") / "abcdef012345-a.json"
    if recorded == "another ID":
        record.write_text(json.dumps({"name": name, "id": "recorded-id"}))
        sandbox = {"id": "someone-else", "phase": "Ready", "image": "x", "policy": ""}
        site.set_fake(providers=[SERVER], sandboxes={name: sandbox})
    elif recorded == "no ID, present":
        record.write_text(json.dumps({"name": name, "id": None}))
        sandbox = {"id": "made-id", "phase": "Ready", "image": "x", "policy": ""}
        site.set_fake(providers=[SERVER], sandboxes={name: sandbox})
    else:
        record.write_text(json.dumps({"name": name, "id": None}))
    record.chmod(0o600)
    if recorded == "no ID, absent":
        settled = time.time() - site.settings().start_timeout - CREATE_GRACE - 60
        os.utime(record, (settled, settled))
    async with serving(manager(site, found)) as serving_manager:
        assert await site.ask(serving_manager, "bootstrap") is None
        await eventually(lambda: connected(site, "lattice"), describe="lattice's connector")
        if recorded == "another ID":

            def blocked() -> bool:
                return site.status()["connectors"].get("crypto", "").startswith("blocked: ")

            await eventually(blocked, describe="crypto's block")
            assert of(site, "crypto") == []
            error = await site.ask(serving_manager, "stop")
            assert error is not None
            assert "kept" in error
            assert record.exists()
            assert name in site.fake()["sandboxes"]  # never another's to delete
            assert await site.ask(serving_manager, "bootstrap") is None
            await eventually(blocked, describe="crypto's block again")
            assert site.control.reading("crypto") == "down"  # fenced while blocked
            assert await site.ask(serving_manager, "replace-connector", "crypto") is None
            await eventually(lambda: not record.exists(), describe="the record dropped")
            assert name in site.fake()["sandboxes"]
        await eventually(lambda: connected(site, "crypto"), describe="crypto's connector")
        if recorded == "no ID, present":
            assert name not in site.fake()["sandboxes"]
            assert "made-id" in found.unbound
        if recorded == "no ID, absent, its create recent":
            (made,) = of(site, "crypto")
            assert mounted(connectors(site)[made]["driver_config"]) == CLAIMS["crypto"][1]
            assert record.exists()
        else:
            assert not record.exists()


async def test_a_control_restart_attaches_every_connector_again_with_a_new_token(
    site: Site,
) -> None:
    """CS-31: control's restart unregisters every project and ends each connector's
    connection; the manager attaches each again in its sandbox, with its next token, and
    makes none anew."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    async with serving(manager(site, found)) as serving_manager:
        assert await site.ask(serving_manager, "bootstrap") is None
        await eventually(lambda: connected(site, *PROJECTS), describe="the connectors")
        names = {project: of(site, project)[0] for project in PROJECTS}
        tokens = {project: token_of(site, names[project]) for project in PROJECTS}
        created = site.count("openshell sandbox create")
        site.control.restart()

        def attached_again() -> bool:
            return connected(site, *PROJECTS) and all(
                token_of(site, names[project]) not in (tokens[project], "") for project in PROJECTS
            )

        await eventually(attached_again, describe="the connectors attached again")
        assert {project: of(site, project)[0] for project in PROJECTS} == names
        assert site.count("openshell sandbox create") == created
        for project in PROJECTS:
            assert token_of(site, names[project]) == site.control.connector_token(project)


async def test_a_restarted_manager_attaches_its_connectors_again_and_makes_none(
    site: Site,
) -> None:
    """The manager's stop ends each connector's exec and keeps its sandbox (KRB-15); the
    next manager attaches each again, with everything uploaded again, since a connector's
    settings and token live in its container under ``/tmp``, which does not outlive it."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    async with serving(manager(site, found)) as serving_manager:
        assert await site.ask(serving_manager, "bootstrap") is None
        await eventually(lambda: connected(site, *PROJECTS), describe="the connectors")
    names = {project: of(site, project)[0] for project in PROJECTS}
    await eventually(lambda: not live_connectors(site.tmp_path), describe="the execs' end")
    created = site.count("openshell sandbox create")
    asked = len(site.control.connector_asked)
    async with serving(manager(site, found)):
        await eventually(lambda: connected(site, *PROJECTS), describe="the connectors again")
    assert {project: of(site, project)[0] for project in PROJECTS} == names
    assert site.count("openshell sandbox create") == created
    assert len(site.control.connector_asked) == asked + len(PROJECTS)


async def test_a_new_policy_revision_fences_the_projects_connector_first(site: Site) -> None:
    """CS-29: within the poll of crypto's new revision, crypto's next token is asked for
    before its successor is created; the old sandbox goes after its drain, unbound, and
    lattice's connector is untouched."""
    site.set_fake(providers=[SERVER], behaviour="connector-busy")  # it drains its relays
    found = worker(site)
    async with serving(manager(site, found)) as serving_manager:
        assert await site.ask(serving_manager, "bootstrap") is None
        await eventually(lambda: connected(site, *PROJECTS), describe="the connectors")
        (first,) = of(site, "crypto")
        old_id = connectors(site)[first]["id"]
        (lattice,) = of(site, "lattice")
        lattice_token = token_of(site, lattice)
        asked = len(site.control.connector_asked)
        found.policies["crypto"] += b"# a new revision\n"
        revision = "sha256:" + hashlib.sha256(found.policies["crypto"]).hexdigest()

        def replaced() -> bool:
            names = of(site, "crypto")
            return names != [first] and len(names) == 1 and connected(site, "crypto")

        await eventually(replaced, describe="crypto's successor")
        (second,) = of(site, "crypto")
        # The successor mounts the claim its predecessor did not hold.
        made = {made["name"]: mounted(made["driver_config"]) for made in created(site)}
        assert (made[first], made[second]) == CLAIMS["crypto"]
        await eventually(lambda: old_id in found.unbound, describe="the old one's unbinding")
        assert first not in connectors(site)
        assert ("bind", "crypto", revision) in found.events
        # Fenced first: crypto's first request after the change unregisters it, before
        # anything that can fail; the successor holds the next one's token.
        (project, fence), (_, request) = site.control.connector_asked[asked : asked + 2]
        assert project == "crypto"
        issues = site.control.connector_issues["crypto"]
        fenced = next(issue for issue in issues if issue.request == fence)
        assert fenced.unregister
        issued = next(issue for issue in issues if issue.request == request)
        assert token_of(site, second) == issued.token
        creates = [step for step in site.steps() if step.startswith("openshell sandbox create")]
        assert creates[-1].split()[3] == second
        assert of(site, "lattice") == [lattice]
        assert token_of(site, lattice) == lattice_token


@pytest.mark.parametrize("outcome", ["freed", "bound", "teardown"])
async def test_a_replacement_waits_while_both_anchor_claims_are_mounted(
    site: Site, outcome: str
) -> None:
    """CS-39: crypto's second new revision while its first connector still drains finds
    both of crypto's claims mounted, by that connector and its successor, fenced and
    draining too: the replacement waits, and status says so. Once the first's process ends
    and it is deleted, its successor's successor mounts the claim it held; past the wait's
    bound the replacement fails, said, makes nothing; ``request stop --delete`` ends the
    wait and deletes them all."""
    site.set_fake(providers=[SERVER], behaviour="connector-busy")  # relays in flight
    found = worker(site)
    held = manager(site, found, drain=30.0, claim_wait=0.5 if outcome == "bound" else None)
    async with serving(held):
        assert await site.ask(held, "bootstrap") is None
        await eventually(lambda: connected(site, *PROJECTS), describe="the connectors")
        (first,) = of(site, "crypto")
        lattice = of(site, "lattice")

        def successor(*before: str) -> str | None:
            names = [name for name in of(site, "crypto") if name not in before]
            shown = site.status()["connectors"].get("crypto")
            live = set(live_connectors(site.tmp_path).values())
            if len(names) == 1 and names[0] in live and shown == f"running in {names[0]}":
                return names[0]
            return None

        def end(name: str) -> None:
            """The connector's process ends, as one does once control closes its drained
            connection (CS-30)."""
            for pid, sandbox in live_connectors(site.tmp_path).items():
                if sandbox == name:
                    os.kill(pid, signal.SIGTERM)

        found.policies["crypto"] += b"# a second revision\n"
        second = await eventually(lambda: successor(first), describe="crypto's successor")
        assert first in of(site, "crypto")  # still draining
        found.policies["crypto"] += b"# a third revision\n"

        def waiting() -> bool:
            shown = site.status()["connectors"].get("crypto", "")
            return shown.startswith("waiting for an anchor claim: both are mounted")

        await eventually(waiting, describe="the wait for an anchor claim")
        if outcome == "teardown":
            assert await site.ask(held, "stop") is None
            assert connectors(site) == {}
            assert site.record() is None
            assert [made["name"] for made in created(site) if made["name"] not in lattice] == [
                first,
                second,
            ]
            return
        if outcome == "bound":
            journal = site.root / "connectors" / "crypto" / "infrastructure-recovery.json"

            def refused() -> bool:
                if not journal.exists():
                    return False
                error = json.loads(journal.read_text()).get("error") or ""
                return "came free within 0.5 s" in error

            await eventually(refused, describe="the end of the wait")
            assert [
                made["name"] for made in created(site) if made["labels"][PROJECT_LABEL] == "crypto"
            ] == [first, second]
            assert site.status()["connectors"]["crypto"] != f"running in {second}"
            return
        end(first)
        third = await eventually(lambda: successor(first, second), describe="the third connector")
        made = {made["name"]: mounted(made["driver_config"]) for made in created(site)}
        assert (made[first], made[second], made[third]) == (*CLAIMS["crypto"], CLAIMS["crypto"][0])
        steps = site.steps()
        create = next(
            i
            for i, step in enumerate(steps)
            if step.startswith(f"openshell sandbox create {third} ")
        )
        assert steps.index(f"openshell sandbox delete {first}") < create
        assert of(site, "lattice") == lattice  # untouched


async def test_beside_connectors_replace_removes_the_old_runtime_sandboxs_binding(
    site: Site,
) -> None:
    """CS-38: a runtime sandbox the direct path made and bound keeps its binding until
    ``request replace`` deletes it; its successor beside connector sandboxes is never bound,
    labelled or given a provider."""
    site.set_fake(providers=[SERVER])
    bindings = Bindings()
    found = worker(site)
    async with serving(site.manager(bindings, found.read, **direct_settings(site))) as direct:
        assert await site.ask(direct, "bootstrap") is None
    old = site.record()
    assert old is not None
    assert bindings.calls == [("bind", old["id"])]
    async with serving(manager(site, found, bindings)) as serving_manager:
        assert await site.ask(serving_manager, "replace") is None
        new = site.record()
        assert new is not None
        assert new["id"] != old["id"]
        assert bindings.calls == [("bind", old["id"]), ("unbind", old["id"])]
        runtime = site.fake()["sandboxes"][new["name"]]
        assert "labels" not in runtime
        assert runtime.get("providers", []) == []
        assert "mcp-" not in runtime["policy"]


@pytest.mark.parametrize("action", ["refresh-provider", "replace-connector"])
async def test_a_connector_request_leaves_the_runtimes_own_recovery_alone(
    site: Site, action: str
) -> None:
    """A request about the connectors or their provider is no runtime action: the runtime's
    recovery journal, which says how its own attach goes, is as it was."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    async with serving(manager(site, found)) as serving_manager:
        assert await site.ask(serving_manager, "bootstrap") is None
        await eventually(lambda: connected(site, *PROJECTS), describe="the connectors")
        mid = RecoveryState(attempts=2, retry_after=1.0, error="an attempt of the runtime's")
        serving_manager.recovery.save(mid)
        project = "crypto" if action == "replace-connector" else None
        assert await site.ask(serving_manager, action, project) is None
        assert site.recovery() == mid.model_dump(mode="json")


async def test_a_refresh_provider_request_asks_the_pods_next_start(site: Site) -> None:
    """Only the Pod's registering init container holds the provider's values: the request
    leaves its marker on the manager's volume and says to restart the Pod; once the init
    container answered it, the next manager says so."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    async with serving(manager(site, found)) as serving_manager:
        assert await site.ask(serving_manager, "refresh-provider") is None
        # In the directory the init container mounts, and nothing else of the state's.
        marker = site.root / "provider" / "provider-refresh.json"
        assert "requested_at" in json.loads(marker.read_text())
        assert marker.stat().st_mode & 0o777 == 0o600
        assert marker.parent.stat().st_mode & 0o777 == 0o700
    marker.rename(marker.with_name("provider-refreshed.json"))  # as the init container answers
    async with serving(manager(site, found)):
        await site.ticks()
    assert not marker.with_name("provider-refreshed.json").exists()
