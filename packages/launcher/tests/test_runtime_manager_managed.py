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
  ``awaiting_slot``, and is made once a slot frees.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from .test_connector_owner import bound_to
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
            issues = site.control.connector_issues["lattice"]
            return issues[-1].servers == (SERVER, PAPERS) and connected(site, "lattice")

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
