# SPDX-License-Identifier: MIT
"""The Kubernetes runtime manager follows the managed records
(docs/specs/managed-connectors-and-skills.md, MC-25, MC-27, MC-28; fixtures F6 and F8),
against the fake OpenShell CLI, a fake control whose managed connectors the test changes as
an admin's change of the records, and a worker that answers each project's fence inputs:

- F8: a server assigned to a project whose policy declares it gives that project a
  connector within a poll, on an anchor slot the manager gives it, with no restart of
  control or the manager; unassigned, the project is fenced, its sandbox deleted and its
  slot freed;
- F6, the owner's side: a server its project's policy does not declare is registered as
  left out, ``awaiting_policy``; once the operator stores a revision that declares it, the
  next poll serves it;
- MC-28: with every slot held, another connector project waits, its servers
  ``awaiting_slot``, and is made once a slot frees;
- F5, the manager as the registrar (MC-20, CS-31): a credential set again updates the
  server's provider, and each connector that attaches the provider, whichever server it
  serves (MC-50), is attached again in its sandbox;
- F13 (MC-45): a server served to two projects is removed: each connector is fenced and
  replaced without it, and only once no connector sandbox made with it is left is its
  provider, the registrar's, deleted.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Sequence
from typing import Any, cast

import pytest

from sandbox_science.contracts import sealing
from sandbox_science.contracts.classifications import RuntimeClassifications
from sandbox_science.launcher.config import LauncherError
from sandbox_science.launcher.registrar import make_key
from sandbox_science.launcher.runtime_manager.connectors import ConnectorSandboxes, Held
from sandbox_science.launcher.runtime_manager.control import ControlError
from sandbox_science.launcher.runtime_owner import Owned
from sandbox_science.launcher.state import private_dir

from .test_connector_owner import Worker, bound_to
from .test_direct_mcp import LATTICE, ROOT
from .test_runtime_manager import Site, eventually, serving
from .test_runtime_manager import site as site
from .test_runtime_manager_connectors import (
    PAPERS,
    PROJECTS,
    SERVER,
    SLOTS,
    connected,
    connector_settings,
    connectors,
    created,
    managed,
    manager,
    mounted,
    of,
    worker,
)

pytestmark = pytest.mark.slow


def slot_of(site: Site, project: str) -> int | None:
    """The anchor slot the manager recorded for ``project``, or None."""
    path = site.root / "connectors" / project / "slot.json"
    return int(json.loads(path.read_text())["slot"]) if path.exists() else None


def no_claim_twice(site: Site) -> list[str]:
    """CS-39 with slots: no anchor claim was mounted by a new sandbox while another still
    held it, as the fake gateway's journal shows (``sandbox gone`` confirms one gone), and
    every connector sandbox mounted a claim of a slot."""
    claims = {made["name"]: mounted(made["driver_config"]) for made in created(site)}
    every = {claim for pair in SLOTS for claim in pair}
    found = [
        f"{name} mounts {claim}, of no slot" for name, claim in claims.items() if claim not in every
    ]
    holders: dict[str, str] = {}
    for step in site.steps():
        words = step.split()
        if words[1:3] == ["sandbox", "create"] and words[3] in claims:
            claim = claims[words[3]]
            if claim in holders:
                found.append(f"{words[3]} mounted {claim}, still {holders[claim]}'s")
            holders[claim] = words[3]
        elif words[1:3] == ["sandbox", "gone"]:
            holders = {claim: name for claim, name in holders.items() if name != words[3]}
    return found


def lattice_declares_the_server(found: Any) -> None:
    """The operator's ``policy add`` of a lattice revision that declares the server."""
    found.policies["lattice"] = bound_to(SERVER).encode()


async def test_an_assigned_server_gives_its_project_a_connector_within_a_poll(site: Site) -> None:
    """F8 and MC-25, MC-28: crypto alone is a connector project; an admin assigns the
    server to lattice, whose policy declares it: lattice's connector is made within a poll
    on the slot the manager gives it, crypto's is untouched, and nothing restarted. Once
    the records no longer make lattice a connector project, it is fenced, its sandbox
    deleted and unbound, and its slot freed."""
    site.set_fake(providers=[SERVER])
    site.control.managed = managed({"crypto": [SERVER]})
    found = worker(site)
    lattice_declares_the_server(found)
    held = manager(site, found)
    instance = site.control.instance
    async with serving(held):
        assert await site.ask(held, "bootstrap") is None
        await eventually(lambda: connected(site, "crypto"), describe="crypto's connector")
        (crypto,) = of(site, "crypto")
        assert slot_of(site, "crypto") == 0
        assert of(site, "lattice") == []
        assert "lattice" not in site.status()["connectors"]
        site.control.managed = managed({"crypto": [SERVER], "lattice": [SERVER]})
        await eventually(lambda: connected(site, "lattice"), describe="lattice's connector")
        (lattice,) = of(site, "lattice")
        assert slot_of(site, "lattice") == 1
        assert mounted(connectors(site)[lattice]["driver_config"]) in SLOTS[1]
        assert site.control.left_out["lattice"] == {}
        assert of(site, "crypto") == [crypto]
        assert site.control.instance == instance  # control did not restart
        lattice_id = connectors(site)[lattice]["id"]
        site.control.managed = managed({"crypto": [SERVER]})
        await eventually(lambda: of(site, "lattice") == [], describe="lattice's deletion")
        await eventually(lambda: lattice_id in found.unbound, describe="its unbinding")
        await eventually(lambda: slot_of(site, "lattice") is None, describe="its slot freed")
        assert site.control.reading("lattice") == "down"
        assert of(site, "crypto") == [crypto]
    assert no_claim_twice(site) == []


async def test_a_server_its_policy_does_not_declare_waits_for_the_operators_revision(
    site: Site,
) -> None:
    """F6, the owner's side, and MC-15: lattice's policy declares papers and not the
    server, so its connector serves papers and registers the server as left out,
    ``awaiting_policy``, with the revision it compared; once the operator stores a revision
    that declares it, the next poll replaces lattice's connector, which serves both."""
    site.set_fake(providers=[SERVER])
    site.control.managed = managed({"lattice": [SERVER, PAPERS]})
    found = worker(site)
    held = manager(site, found)
    async with serving(held):
        assert await site.ask(held, "bootstrap") is None
        await eventually(lambda: connected(site, "lattice"), describe="lattice's connector")
        assert site.control.left_out["lattice"] == {SERVER: "awaiting_policy"}
        assert site.control.connector_issues["lattice"][-1].servers == (PAPERS,)
        (first,) = of(site, "lattice")
        assert f"mcp-{SERVER}" not in connectors(site)[first]["policy"]
        found.policies["lattice"] = (
            bound_to(SERVER)
            .encode()
            .replace(
                b"mcp:\n  servers:\n",
                b"mcp:\n  servers:\n    papers:\n      url: https://papers.example.invalid/mcp\n"
                b'      revision: "2025-11-25"\n      auth: {mode: none}\n'
                b'      tools: {allow: ["papers_*"]}\n',
            )
        )

        def served() -> bool:
            # Its successor alone, running: the status the manager wrote last may still name
            # its predecessor for a moment after the successor's token was issued.
            issues = site.control.connector_issues["lattice"]
            names = of(site, "lattice")
            return (
                issues[-1].servers == (SERVER, PAPERS)
                and names != [first]
                and connected(site, "lattice")
            )

        await eventually(served, describe="the server served after the operator's revision")
        assert site.control.left_out["lattice"] == {}
        (second,) = of(site, "lattice")
        assert second != first
        assert f"mcp-{SERVER}" in connectors(site)[second]["policy"]
    assert no_claim_twice(site) == []


async def test_a_connector_project_waits_for_a_slot_until_one_frees(site: Site) -> None:
    """MC-28: one slot, two connector projects. One gets the slot and its connector; the
    other is registered with no server, each ``awaiting_slot``, its runs told so, and status
    says it waits. Once the first is no connector project and its sandbox is deleted, its
    slot frees and the other's connector is made on it."""
    site.set_fake(providers=[SERVER])
    site.control.managed = managed({p: [SERVER] for p in PROJECTS})
    found = worker(site)
    lattice_declares_the_server(found)
    settings = connector_settings(site)
    settings["connectors"]["anchor"] = {"slots": SLOTS[:1]}
    held = manager(site, found, connectors=settings["connectors"])
    async with serving(held):
        assert await site.ask(held, "bootstrap") is None

        def one_waits() -> bool:
            made = [project for project in PROJECTS if connected(site, project)]
            waiting = [
                project
                for project in PROJECTS
                if site.control.left_out.get(project) == {SERVER: "awaiting_slot"}
            ]
            return len(made) == 1 and len(waiting) == 1

        await eventually(one_waits, describe="one connector, the other awaiting a slot")
        (first,) = [project for project in PROJECTS if connected(site, project)]
        (other,) = [project for project in PROJECTS if project != first]
        assert slot_of(site, first) == 0
        assert slot_of(site, other) is None
        assert site.control.reading(other) == "policy"  # registered with none
        assert "awaiting_slot" in site.status()["connectors"][other]
        site.control.managed = managed({other: [SERVER]})
        await eventually(lambda: connected(site, other), describe="the other's connector")
        assert slot_of(site, other) == 0
        assert of(site, first) == []
        assert site.control.left_out[other] == {}
    assert no_claim_twice(site) == []


async def test_an_older_answer_or_a_failed_read_of_the_records_changes_nothing(
    site: Site,
) -> None:
    """Review of M2, finding 2: control's answer at an earlier revision than the manager
    follows, such as an empty one, and an answer it refuses (404 here, 503 before control's
    first read), change nothing; a newer answer naming no connector project retires them."""
    site.set_fake(providers=[SERVER])
    found = worker(site)
    held = manager(site, found)
    async with serving(held):
        assert await site.ask(held, "bootstrap") is None
        await eventually(lambda: connected(site, *PROJECTS), describe="the connectors")
        names = {project: of(site, project) for project in PROJECTS}
        reads = site.control.managed_reads
        site.control.managed = {"revision": 0, "servers": {}, "projects": {}}
        await eventually(lambda: site.control.managed_reads > reads + 3)
        site.control.managed = None  # refused
        await site.ticks(20)
        assert {project: of(site, project) for project in PROJECTS} == names
        assert connected(site, *PROJECTS)
        site.control.managed = {"revision": 2, "servers": {}, "projects": {}}
        await eventually(lambda: all(of(site, p) == [] for p in PROJECTS), describe="retired")


class StrictWorker(Worker):
    """The worker's route as it is: fence inputs that name no server are refused."""

    def __init__(self, inner: Worker) -> None:
        super().__init__(inner.policies, inner.store, inner.classifications)
        self.asked: list[tuple[str, tuple[str, ...]]] = []

    async def read(self, project: str, servers: Sequence[str]) -> RuntimeClassifications:
        self.asked.append((project, tuple(servers)))
        if not servers:
            raise LauncherError("the worker refused GET /v1/runtime-classifications: 400")
        return await super().read(project, servers)


async def test_a_connector_project_left_with_no_server_loses_its_connector(site: Site) -> None:
    """Review of M2, finding 3: once the records give crypto no server, the worker is not
    asked for fence inputs naming none; crypto is fenced and its connector retired and
    deleted, and status says why; given its server again, it gets a connector again."""
    site.set_fake(providers=[SERVER])
    found = StrictWorker(worker(site))
    held = manager(site, found)
    async with serving(held):
        assert await site.ask(held, "bootstrap") is None
        await eventually(lambda: connected(site, *PROJECTS), describe="the connectors")
        (first,) = of(site, "crypto")
        site.control.managed = managed({"crypto": [], "lattice": [SERVER, PAPERS]})
        await eventually(lambda: of(site, "crypto") == [], describe="crypto's retired")
        assert site.control.reading("crypto") == "down"
        shown = site.status()["connectors"]["crypto"]
        assert shown == "no connector: the managed records give its connector no server", shown
        assert ("crypto", ()) not in found.asked
        assert connected(site, "lattice")
        site.control.managed = managed()
        await eventually(lambda: connected(site, "crypto"), describe="crypto's again")
        assert of(site, "crypto") != [first]


def test_a_slot_a_project_the_settings_dropped_still_holds_is_given_to_none(
    site: Site,
) -> None:
    """Review of M2, L1: a slot recorded for a project the settings no longer name, whose
    sandbox may still mount its claim, is counted held; the next project is given another,
    and no two projects one."""
    settings = site.settings(**connector_settings(site))
    sandboxes = ConnectorSandboxes(
        settings, cli=cast(Any, None), env={}, control=cast(Any, None), api=cast(Any, None),
        read=cast(Any, None),
    )  # fmt: skip
    for project in PROJECTS:
        (site.root / "connectors" / project / "slot.json").unlink()
    old = site.root / "connectors" / "dropped"
    old.mkdir(mode=0o700)
    (old / "slot.json").write_text(json.dumps({"slot": 0}))
    assert sandboxes._free_slot() == 1
    assert sandboxes._take_slot("crypto") == tuple(SLOTS[1])
    assert sandboxes._take_slot("lattice") is None  # both held
    (old / "slot.json").unlink()
    assert sandboxes._take_slot("lattice") == tuple(SLOTS[0])


def test_a_slot_record_that_cannot_be_read_holds_every_slot(site: Site) -> None:
    """Re-check of M2: a slot record that cannot be read may hold any slot, so none is
    given to a project while it is there, said once; mended or removed, slots are given
    again. The project whose record it is keeps it, for the operator to mend."""
    said: list[str] = []
    settings = site.settings(**connector_settings(site))
    sandboxes = ConnectorSandboxes(
        settings, cli=cast(Any, None), env={}, control=cast(Any, None), api=cast(Any, None),
        read=cast(Any, None), say=said.append,
    )  # fmt: skip
    for project in PROJECTS:
        (site.root / "connectors" / project / "slot.json").unlink()
    old = site.root / "connectors" / "dropped"
    old.mkdir(mode=0o700)
    (old / "slot.json").write_text("{not json")
    assert sandboxes._free_slot() is None
    assert sandboxes._take_slot("crypto") is None
    assert sandboxes._take_slot("lattice") is None
    assert len([line for line in said if "dropped's anchor slot record" in line]) == 1
    assert "no slot is given to any project" in said[0]
    sandboxes._release_slot("dropped")
    assert (old / "slot.json").exists()
    (old / "slot.json").write_text(json.dumps({"slot": 0}))
    assert sandboxes._take_slot("crypto") == tuple(SLOTS[1])


def readable_slot(site: Site, project: str) -> int | None:
    """``slot_of``, or None while the record cannot be read."""
    try:
        return slot_of(site, project)
    except ValueError:
        return None


async def test_an_unreadable_slot_record_leaves_its_projects_connector_running(
    site: Site,
) -> None:
    """Second re-check of M2, NL-2: crypto's own slot record, become unreadable, is no
    change of its running connector's anchor claim: the manager writes the record again
    from the claim the connector mounts, and the connector is neither fenced nor
    replaced."""
    site.set_fake(providers=[SERVER])
    site.control.managed = managed({"crypto": [SERVER]})
    found = worker(site)
    held = manager(site, found)
    async with serving(held):
        assert await site.ask(held, "bootstrap") is None
        await eventually(lambda: connected(site, "crypto"), describe="crypto's connector")
        (crypto,) = of(site, "crypto")
        assert slot_of(site, "crypto") == 0
        (site.root / "connectors" / "crypto" / "slot.json").write_text("{not json")
        await eventually(
            lambda: readable_slot(site, "crypto") == 0, describe="its record written again"
        )
        for _ in range(10):  # polls after it: still the same connector
            await asyncio.sleep(0.05)
            assert of(site, "crypto") == [crypto]
        assert connected(site, "crypto")
    assert no_claim_twice(site) == []


def test_a_slot_record_is_written_again_only_from_a_slot_no_other_record_holds(
    site: Site,
) -> None:
    """Second re-check of M2, NL-2: the claim a connector mounts gives its project's
    unreadable record back its slot, said once; never a slot another project's record
    holds, nor a claim of no slot, either of which is a change of its anchor claim."""
    said: list[str] = []
    settings = site.settings(**connector_settings(site))
    sandboxes = ConnectorSandboxes(
        settings, cli=cast(Any, None), env={}, control=cast(Any, None), api=cast(Any, None),
        read=cast(Any, None), say=said.append,
    )  # fmt: skip
    for project in PROJECTS:
        (site.root / "connectors" / project / "slot.json").unlink()
    crypto = site.root / "connectors" / "crypto" / "slot.json"
    lattice = site.root / "connectors" / "lattice" / "slot.json"
    lattice.write_text(json.dumps({"slot": 1}))
    crypto.write_text("{not json")
    assert sandboxes._unclaimed("crypto", SLOTS[1][0]) == "anchor claim"  # lattice's slot
    assert sandboxes._unclaimed("crypto", "no-slots-claim") == "anchor claim"
    assert crypto.read_text() == "{not json"
    assert sandboxes._unclaimed("crypto", SLOTS[0][1]) is None
    assert json.loads(crypto.read_text()) == {"slot": 0}
    assert sum("written again" in line for line in said) == 1
    assert sandboxes._unclaimed("crypto", SLOTS[0][0]) is None


async def test_a_dropped_projects_connector_stays_held_until_its_fence_is_made(
    site: Site,
) -> None:
    """Review of M2, L2: when control does not take the fence of a project the records
    dropped, its connector stays held, for the next poll to fence and retire, never
    forgotten unfenced."""

    class Refusing:
        def unregister_connector(self, request: str, project: str) -> None:
            raise ControlError("control answered the connector unregister with HTTP 503")

    settings = site.settings(**connector_settings(site))
    sandboxes = ConnectorSandboxes(
        settings, cli=cast(Any, None), env={}, control=cast(Any, Refusing()),
        api=cast(Any, None), read=cast(Any, None),
    )  # fmt: skip
    sandboxes.fence_allowed = lambda: None
    held = Held(
        cast(Any, None), SLOTS[0][0], (SERVER,), "{}", Owned("ss-conn-0123456789", "id"),
        site.root / "record.json",
    )  # fmt: skip
    sandboxes.held["crypto"] = held
    with pytest.raises(ControlError):
        await sandboxes._drop("crypto", "the managed records make it no connector project")
    assert sandboxes.held["crypto"] is held
    assert not sandboxes.retiring


async def test_a_server_awaiting_its_classification_is_listed_until_an_admin_accepts_one(
    site: Site,
) -> None:
    """F9 in Kubernetes, the owner's side (MC-31): lattice's policy approves papers with
    ``classification: accepted`` and lattice has no revision of it in force. The manager
    makes lattice's connector, holding papers for listings only, its endpoint admitting no
    tool, and asks control for a token naming papers both among its servers and as
    ``awaiting_classification``. Once an admin's acceptance is in force, the next poll
    replaces the connector with one that serves papers's classified tools."""
    site.set_fake(providers=[SERVER])
    site.control.managed = managed({"lattice": [PAPERS]})
    found = worker(site)
    found.policies["lattice"] = LATTICE.replace(
        'tools: {allow: ["papers_*"]}', "classification: accepted"
    ).encode()
    held = manager(site, found)
    async with serving(held):
        assert await site.ask(held, "bootstrap") is None
        await eventually(lambda: connected(site, "lattice"), describe="lattice's connector")
        assert site.control.left_out["lattice"] == {PAPERS: "awaiting_classification"}
        assert site.control.connector_issues["lattice"][-1].servers == (PAPERS,)
        (first,) = of(site, "lattice")
        assert "tools/call" not in json.dumps(connectors(site)[first]["policy"])
        found.classifications["lattice"] = {
            PAPERS: "apiVersion: sandbox-science/v0alpha1\nkind: ToolClassification\n"
            'server: papers\ntools:\n  papers_search:\n    class: read\n    reason: "Reviewed."\n'
        }

        def served() -> bool:
            names = of(site, "lattice")
            return (
                site.control.left_out["lattice"] == {}
                and names != [first]
                and connected(site, "lattice")
            )

        await eventually(served, describe="papers served after the admin's acceptance")
        (second,) = of(site, "lattice")
        assert "papers_search" in json.dumps(connectors(site)[second]["policy"])


VALUE = "test-secret-rotated-client-id-0123456789"


def registrar(site: Site) -> tuple[sealing.SealingKey, dict[str, Any]]:
    """The public half of the registrar's key, made in a private file, and the connectors'
    settings naming that file."""
    key_file = private_dir(site.tmp_path / "sealing") / "registrar.json"
    key = make_key(key_file, "research/atlas-test")
    settings = connector_settings(site)["connectors"] | {"sealing_key_file": str(key_file)}
    site.control.credentials = {"pending": [], "removed": []}
    return key, settings


async def test_a_credential_set_again_updates_the_provider_and_attaches_its_connectors_again(
    site: Site,
) -> None:
    """F5 with the manager as the registrar (MC-20, CS-31): a pending envelope for the
    server's adopted provider is opened in a process of its own and the provider updated;
    control is told, and crypto's connector, which serves the server, is attached again in
    the same sandbox with a new token, its new process taking the new value. The manager
    says nothing that holds the value."""
    site.set_fake(providers=[SERVER])
    site.control.managed = managed({"crypto": [SERVER]})
    key, connectors_ = registrar(site)
    found = worker(site)
    held = manager(site, found, connectors=connectors_)
    async with serving(held):
        assert await site.ask(held, "bootstrap") is None
        await eventually(lambda: connected(site, "crypto"), describe="crypto's connector")
        (sandbox,) = of(site, "crypto")
        issued = len(site.control.connector_issues["crypto"])
        headers = {"CF-Access-Client-Id": "CF_ACCESS_CLIENT_ID"}
        bound = sealing.Bound(
            deployment=key.deployment, server=SERVER, write=sealing.new_write(),
            provider=SERVER, headers=headers,
        )  # fmt: skip
        envelope = sealing.seal(key, bound, {"CF_ACCESS_CLIENT_ID": VALUE})
        job = sealing.PendingCredential(
            server=SERVER, write=bound.write, provider=SERVER, headers=headers, envelope=envelope
        )
        assert site.control.credentials is not None
        site.control.credentials["pending"] = [job.model_dump(mode="json")]
        await eventually(lambda: site.control.credential_reports, describe="the outcome")
        ((server, said),) = site.control.credential_reports
        assert (server, said["state"], said["write"]) == (SERVER, "applied", bound.write)
        await eventually(
            lambda: (
                len(site.control.connector_issues["crypto"]) > issued and connected(site, "crypto")
            ),
            describe="crypto's connector attached again",
        )
        assert of(site, "crypto") == [sandbox]  # attached again, not replaced
    digest = hashlib.sha256(VALUE.encode()).hexdigest()
    assert site.fake()["provider_values"][SERVER] == {"CF_ACCESS_CLIENT_ID": digest}
    assert VALUE not in "\n".join(site.steps())
    assert VALUE not in json.dumps(site.status())


async def test_an_update_attaches_again_each_connector_that_attaches_the_provider(
    site: Site,
) -> None:
    """MC-50 with CS-31: servers may adopt one provider, and its update closes the
    connections of each sandbox that attaches it, whichever server that serves. A
    credential set for a server no project is given updates the provider it adopts, and
    crypto's connector, which serves another server adopting it, is attached again."""
    policy = (
        (ROOT / "examples/policy.yaml")
        .read_text()
        .replace(f"    {SERVER}:\n      url:", "    mirror:\n      url:")
        .replace(f"      classification: {SERVER}\n", "")
    )
    site.set_fake(providers=[SERVER])
    headers = {"CF-Access-Client-Id": "CF_ACCESS_CLIENT_ID"}
    site.control.managed = {
        "revision": 1,
        "servers": {
            "mirror": {"headers": headers, "provider": SERVER},
            "second": {"headers": headers, "provider": SERVER},
        },
        "projects": {"crypto": ["mirror"]},
    }
    key, connectors_ = registrar(site)
    found = Worker({"crypto": policy.encode(), "lattice": LATTICE.encode()})
    held = manager(site, found, connectors=connectors_)
    async with serving(held):
        assert await site.ask(held, "bootstrap") is None
        await eventually(lambda: connected(site, "crypto"), describe="crypto's connector")
        (sandbox,) = of(site, "crypto")
        issued = len(site.control.connector_issues["crypto"])
        bound = sealing.Bound(
            deployment=key.deployment, server="second", write=sealing.new_write(),
            provider=SERVER, headers=headers,
        )  # fmt: skip
        envelope = sealing.seal(key, bound, {"CF_ACCESS_CLIENT_ID": VALUE})
        job = sealing.PendingCredential(
            server="second", write=bound.write, provider=SERVER, headers=headers, envelope=envelope
        )
        assert site.control.credentials is not None
        site.control.credentials["pending"] = [job.model_dump(mode="json")]
        await eventually(lambda: site.control.credential_reports, describe="the outcome")
        ((server, said),) = site.control.credential_reports
        assert (server, said["state"]) == ("second", "applied")
        await eventually(
            lambda: (
                len(site.control.connector_issues["crypto"]) > issued and connected(site, "crypto")
            ),
            describe="crypto's connector attached again",
        )
        assert of(site, "crypto") == [sandbox]


async def test_a_removed_servers_provider_goes_after_every_connector_made_with_it(
    site: Site,
) -> None:
    """F13 (MC-45, CS-29, CS-30): a server served to crypto and lattice through the
    registrar's provider is removed: each project's connector is fenced and its sandbox
    deleted, and only then is the provider deleted, and control told."""
    provider = f"ss-mcp-{SERVER}"
    policy = (
        (ROOT / "examples/policy.yaml")
        .read_text()
        .replace(f"${{provider:{SERVER}.", f"${{provider:{provider}.")
    )
    # Made by the registrar from a profile it generated: one it deletes.
    site.set_fake(providers=[provider], provider_types={provider: "ss-mcp-" + "0a" * 12})
    credentials = {"CF-Access-Client-Id": "CF_ACCESS_CLIENT_ID"}
    site.control.managed = {
        "revision": 1,
        "servers": {SERVER: {"headers": credentials}},
        "projects": {"crypto": [SERVER], "lattice": [SERVER]},
    }
    _, connectors_ = registrar(site)
    found = Worker({"crypto": policy.encode(), "lattice": policy.encode()})
    held = manager(site, found, connectors=connectors_)
    async with serving(held):
        assert await site.ask(held, "bootstrap") is None
        await eventually(lambda: connected(site, "crypto", "lattice"), describe="both connectors")
        made = {project: of(site, project) for project in PROJECTS}
        # Removed: the records give neither project the server, and its provider is gone.
        site.control.managed = {"revision": 2, "servers": {}, "projects": {}}
        assert site.control.credentials is not None
        site.control.credentials["removed"] = [{"server": SERVER, "provider": provider}]
        await eventually(
            lambda: (
                [
                    (server, said["state"], said["provider"])
                    for server, said in site.control.credential_reports
                ]
                == [(SERVER, "deleted", provider)]
            ),
            describe="the provider's deletion",
        )
    steps = site.steps()
    deleted = steps.index(f"openshell provider delete {provider}")
    for names in made.values():
        (name,) = names
        assert steps.index(f"openshell sandbox gone {name}") < deleted
    assert provider not in site.fake()["providers"]
