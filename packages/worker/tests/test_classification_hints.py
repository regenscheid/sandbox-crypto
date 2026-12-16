# SPDX-License-Identifier: MIT
"""A draft of a new server's classification from its listing's hints, and its acceptance
per project (docs/specs/managed-connectors-and-skills.md, MC-31 to MC-33, F9's worker
side): the worker drafts from the latest listing the project's client reported, no model
asked; an operator client alone asks for one, for its own projects; the draft is pinned to
the listing and accepted as any draft is, each project apart, and only then does the
server have tools with a class."""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient

from sandbox_science.event_store import EventStore
from sandbox_science.orchestrator.worker_client import WorkerAPIError, WorkerClient
from sandbox_science.policy import LoadedPolicy
from sandbox_science.policy.detection import pin_digest
from sandbox_science.policy.store import PolicyStore
from sandbox_science.testing import FakeClock
from sandbox_science.worker.app import create_app
from sandbox_science.worker.artifacts import Blobs
from sandbox_science.worker.backends import LocalBackend
from sandbox_science.worker.classifications import ClassificationDesk
from sandbox_science.worker.environments import Environments
from sandbox_science.worker.manager import ExecutionManager
from sandbox_science.worker.permissions import Permissions
from sandbox_science.worker.settings import ClientSettings, LocalBackendSettings, token_digest
from sandbox_science.worker.store import Store

from .test_classification_routes import NOW, POOL, TOKENS, headers

SEARCH, SAVE, ODD = "papers_search", "papers_save", "papers search"
PINS = {name: hashlib.sha256(name.encode()).hexdigest() for name in (SEARCH, SAVE, ODD)}
POLICY = b"""apiVersion: sandbox-science/v0alpha1
kind: ProjectPolicy
metadata: {name: lattice}
mcp:
  servers:
    papers:
      url: https://papers.example.invalid/mcp
      revision: "2025-11-25"
      auth: {mode: none}
      classification: accepted
    plain:
      url: https://plain.example.invalid/mcp
      revision: "2025-11-25"
      auth: {mode: none}
      tools: {allow: ["*"]}
    crypto-research-mcp:
      url: https://crypto.example.invalid/mcp
      revision: "2025-11-25"
      auth: {mode: none}
      classification: crypto-research-mcp
"""
"""A policy the operator approved for a server added through the managed records, one
whose entry names no classification, and one with the catalog's."""
ClientFactory = Callable[..., Awaitable[TestClient[Any, Any]]]


class Api:
    def __init__(
        self, client: TestClient[Any, Any], store: PolicyStore, policies: dict[str, LoadedPolicy]
    ) -> None:
        self.client, self.store, self.policies = client, store, policies
        self.operations = 0

    async def post(
        self, path: str, body: Mapping[str, object], who: str = "workspace"
    ) -> tuple[int, Any]:
        response = await self.client.post(path, data=json.dumps(body), headers=headers(who))
        return response.status, await response.json()

    async def get(self, path: str, who: str = "workspace") -> tuple[int, Any]:
        response = await self.client.get(path, headers=headers(who))
        return response.status, await response.json()

    async def report(
        self,
        project: str = "p1",
        server: str = "papers",
        *,
        by: str | None = "connector",
        under: str | None = None,
        **scope: str,
    ) -> dict[str, Any]:
        """The project's check or canary reports its listing of ``server`` as control does:
        listed by its connector (``by``; ``runtime`` for the direct path's client, None for
        a control that names none) whose registration was made under the revision ``under``
        (by default the project's in force; none for the runtime's), or a run's with
        ``scope``, its session and run: the search tool hinted read, the save tool hinted
        write, and a tool whose name no classification holds."""
        hints = {SEARCH: "read", SAVE: "write", ODD: "read"}
        tools = [{"name": name, "digest": PINS[name], "hint": hint} for name, hint in hints.items()]
        named: dict[str, object] = {} if by is None else {"reporter": by}
        if by == "connector" and not scope:
            named["policy"] = under or self.policies[project].digest
        body = {
            "project_id": project,
            "server": server,
            "tools": tools,
            "listing": pin_digest({tool["name"]: tool["digest"] for tool in tools}),
            **named,
            **scope,
        }
        status, found = await self.post("/v1/mcp-listings", body, "harness")
        assert status == 200, found
        assert found["drifted"] is (server == "crypto-research-mcp")  # papers has no pin
        return body

    async def accept(
        self, draft: str, text: str, project: str = "p1", **extra: object
    ) -> tuple[int, Any]:
        self.operations += 1
        body = {
            "project": project,
            "operation_id": f"op-{self.operations}",
            "yaml": text,
            "reason": "Reviewed the hints.",
            **extra,
        }
        return await self.post(f"/v1/classifications/papers/drafts/{draft}/accept", body)


@pytest_asyncio.fixture
async def api(aiohttp_client: ClientFactory, tmp_path: Path) -> AsyncIterator[Api]:
    worker = Store(tmp_path / "worker.sqlite3")
    manager = ExecutionManager(
        worker, LocalBackend(LocalBackendSettings(), tmp_path), Blobs(tmp_path / "artifacts"),
        pool_id="test", max_artifact_size=1024, state_dir=tmp_path,
    )  # fmt: skip
    root = tmp_path / "middleware"
    store = PolicyStore(root)
    loaded = store.add_policy(POLICY)
    for project in ("p1", "p2"):
        store.bind(f"sbx-{project}", loaded.digest, project=project)
    policies: dict[str, LoadedPolicy] = {"p1": loaded, "p2": loaded}
    events = EventStore(root / "events.db", timeout=5)
    permissions = Permissions(root / "events.db")
    desk = ClassificationDesk(
        store, permissions, policies.get, worker.classification_receipts, FakeClock(NOW),
        listings=worker.listing_reports,
    )  # fmt: skip
    environments = cast(
        Environments,
        SimpleNamespace(
            deleted=[], required_deleted=[], required_deleting=[], confirmed_deleted=[],
            reusing=[], records=SimpleNamespace(listed=lambda _projects: []),
        ),
    )  # fmt: skip
    clients = [
        ClientSettings(
            name=name, token_sha256=token_digest(token), projects=("p1", "p2"),
            operator=name == "workspace",
        )
        for name, token in TOKENS.items()
    ]  # fmt: skip
    client = await aiohttp_client(
        create_app(manager, POOL, environments, clients, classification_desk=desk)
    )
    try:
        yield Api(client, store, policies)
    finally:
        permissions.close()
        events.close()


async def classes(api: Api, project: str) -> dict[str, Any]:
    body = {
        "project_id": project,
        "server": "papers",
        "tools": [{"name": name, "digest": PINS[name]} for name in (SEARCH, SAVE)],
    }
    status, found = await api.post("/v1/mcp-tool-classes", body, "harness")
    assert status == 200, found
    return {tool["name"]: tool for tool in found["tools"]}


async def test_a_hints_draft_is_made_from_the_latest_listing_and_accepted_per_project(
    api: Api,
) -> None:
    """MC-32 and F9's worker side: before an acceptance, no tool of the server has a class.
    The workspace's operator client asks for a draft from hints: each listed tool pinned
    to its reported digest, ``read`` where its hint is and ``unclassified`` for the write
    hint, the one no classification can hold left out, and the read a widening over the
    listings-only server. Accepted for p1, the draft is p1's classification in force, its
    read tool classified ``read`` there; p2 has none until its own acceptance."""
    await api.report()
    await api.report("p2")
    assert {tool["state"] for tool in (await classes(api, "p1")).values()} == {"unclassified"}
    status, draft = await api.post(
        "/v1/classifications/papers/drafts", {"project": "p1", "source": "hints"}
    )
    assert status == 201, draft
    tools = {tool["name"]: tool for tool in draft["tools"]}
    assert set(tools) == {SEARCH, SAVE}
    assert (tools[SEARCH]["effect"], tools[SEARCH]["sha256"]) == ("read", PINS[SEARCH])
    assert (tools[SAVE]["effect"], tools[SAVE]["sha256"]) == ("unclassified", PINS[SAVE])
    assert tools[SEARCH]["widening"]
    assert not tools[SAVE]["widening"]
    assert draft["model"] is None
    assert "DRAFT from the reported listing's hints" in draft["yaml"]
    status, listed = await api.get("/v1/classifications/papers/drafts?project=p1")
    assert (status, [found["draft"] for found in listed]) == (200, [draft["draft"]])
    status, accepted = await api.accept(draft["draft"], draft["yaml"])
    assert status == 201, accepted
    assert accepted["widenings"] == [SEARCH]
    p1 = await classes(api, "p1")
    assert (p1[SEARCH]["state"], p1[SEARCH]["effect"]) == ("classified", "read")
    assert (p1[SAVE]["state"], p1[SAVE]["escalates"]) == ("classified", True)
    assert {tool["state"] for tool in (await classes(api, "p2")).values()} == {"unclassified"}
    status, found = await api.get("/v1/classifications?project=p1")
    kinds = {item["server"]: item["source"]["kind"] for item in found}
    assert kinds == {"papers": "project", "crypto-research-mcp": "catalog"}


async def test_an_edited_hints_draft_names_only_the_listings_tools_and_pins(api: Api) -> None:
    """MC-31: what an admin accepts is classified from the listing alone. An edit may
    change a class, but a tool the listing did not have, or a pin it did not give, is
    refused; so is a file that says what a class may do (MC-33)."""
    await api.report()
    _, draft = await api.post(
        "/v1/classifications/papers/drafts", {"project": "p1", "source": "hints"}
    )
    text = draft["yaml"]
    for edited in (
        text + '  papers_delete:\n    class: read\n    reason: "Invented."\n',
        text.replace(PINS[SAVE], "f" * 64),
        text + "effects:\n  read: {action: allow}\n",
    ):
        status, refused = await api.accept(draft["draft"], edited)
        assert status == 400, refused
    status, accepted = await api.accept(
        draft["draft"], text.replace("class: unclassified", "class: write")
    )
    assert status == 201, accepted


async def test_a_hints_draft_is_an_operator_clients_for_a_listed_server_with_a_classification(
    api: Api,
) -> None:
    """Only an operator client asks for a draft, for its own project's server; a server
    with no listing reported is not found, one its policy does not classify ``accepted``
    (none, or the catalog's) is a conflict, and no source but hints is taken (a model's
    draft is ``classify-draft``'s)."""
    body = {"project": "p1", "source": "hints"}
    status, found = await api.post("/v1/classifications/papers/drafts", body)
    assert (status, found["error"]["kind"]) == (404, "not_found")
    await api.report()
    status, found = await api.post("/v1/classifications/papers/drafts", body, "harness")
    assert (status, found["error"]["kind"]) == (403, "policy_denied")
    status, found = await api.post(
        "/v1/classifications/papers/drafts", {"project": "p3", "source": "hints"}
    )
    assert status == 403
    for server in ("plain", "crypto-research-mcp"):
        await api.report(server=server)
        status, found = await api.post(f"/v1/classifications/{server}/drafts", body)
        assert (status, found["error"]["kind"]) == (409, "conflict"), server
    status, found = await api.post("/v1/classifications/unknown/drafts", body)
    assert status == 404
    status, found = await api.post(
        "/v1/classifications/papers/drafts", {"project": "p1", "source": "model"}
    )
    assert status == 400


async def test_the_workspaces_worker_client_asks_for_a_hints_draft(api: Api) -> None:
    await api.report()
    url = str(api.client.make_url("/")).rstrip("/")
    async with WorkerClient(url, TOKENS["workspace"]) as worker:
        draft = await worker.make_classification_draft("p1", "papers")
        assert {tool.name for tool in draft.tools} == {SEARCH, SAVE}
    async with WorkerClient(url, TOKENS["harness"]) as other:
        with pytest.raises(WorkerAPIError) as refused:
            await other.make_classification_draft("p1", "papers")
    assert refused.value.status == 403


CAROL = {"kind": "user", "user": "authentik:carol", "sub": "sub-carol"}


async def test_a_hints_draft_is_made_from_a_checks_listing_under_the_policy_in_force(
    api: Api,
) -> None:
    """Review L-2: the draft is made only from a listing a check or a canary reported, not
    a run's, and only from one taken under the project's policy revision in force; the
    draft says which listing, when, whose and under which revision it was taken, and who
    asked for it, and the drafts listing says so too."""
    body = {"project": "p1", "source": "hints", "by": CAROL}
    await api.report(session="s1", run="20261026T120000000000Z-main-1")
    status, refused = await api.post("/v1/classifications/papers/drafts", body)
    assert (status, refused["error"]["kind"]) == (409, "conflict")
    assert "a run's" in refused["error"]["message"]
    checked = await api.report()
    status, draft = await api.post("/v1/classifications/papers/drafts", body)
    assert status == 201, draft
    assert draft["source"] == "hints"
    assert draft["requested_by"] == CAROL
    listing = draft["listing"]
    assert (listing["listing"], listing["scope"]) == (checked["listing"], "check")
    assert listing["policy"] == api.policies["p1"].digest
    assert listing["reported_at"] == "2026-10-25T12:00:00Z"
    status, listed = await api.get("/v1/classifications/papers/drafts?project=p1")
    assert (listed[0]["source"], listed[0]["listing"]) == ("hints", listing)
    # A new policy revision: the listing taken under the last one drafts nothing.
    api.policies["p1"] = api.store.add_policy(POLICY + b"    # a later revision\n")
    status, refused = await api.post("/v1/classifications/papers/drafts", body)
    assert (status, refused["error"]["kind"]) == (409, "conflict")
    assert "policy revision in force" in refused["error"]["message"]
    await api.report()
    status, again = await api.post("/v1/classifications/papers/drafts", body)
    assert status == 201, again


async def test_a_hints_draft_is_made_only_from_a_listing_a_connector_reported(api: Api) -> None:
    """Review round 2, low 3: a hints draft is made only from a listing the project's
    connector reported through control, never from the agent runtime's word (the direct
    path's canaries and checks, which its client reports) nor from one a control that
    names no reporter took."""
    body = {"project": "p1", "source": "hints", "by": CAROL}
    for by in ("runtime", None):
        await api.report(by=by)
        status, refused = await api.post("/v1/classifications/papers/drafts", body)
        assert status == 409, refused
        assert refused["error"]["kind"] == "conflict"
        assert "not one the project's connector reported" in refused["error"]["message"]
    await api.report()
    status, draft = await api.post("/v1/classifications/papers/drafts", body)
    assert status == 201, draft


async def test_a_hints_draft_is_made_only_under_the_revision_its_connector_was_made_under(
    api: Api,
) -> None:
    """Review round 2, note 3: a hints draft is made only from a listing by a connector
    whose registration was made under the project's policy revision in force, whatever
    revision the worker had in force when it took the report: a connector made under an
    earlier revision may list after the worker took a new one."""
    body = {"project": "p1", "source": "hints", "by": CAROL}
    earlier = api.policies["p1"].digest
    api.policies["p1"] = api.store.add_policy(POLICY + b"    # a later revision\n")
    await api.report(under=earlier)
    status, refused = await api.post("/v1/classifications/papers/drafts", body)
    assert status == 409, refused
    assert refused["error"]["kind"] == "conflict"
    assert "policy revision in force" in refused["error"]["message"]
    await api.report()
    status, draft = await api.post("/v1/classifications/papers/drafts", body)
    assert status == 201, draft
    assert draft["listing"]["policy"] == api.policies["p1"].digest


async def test_a_hints_draft_is_accepted_only_while_its_server_awaits_and_names_who(
    api: Api,
) -> None:
    """Review L-2 and note 5: a hints draft made while the policy classified the server
    ``accepted`` is refused once the policy names a checked-in classification for it; and
    an acceptance the workspace relays names the admin who made it, in the revision's
    record and its event, where one with none names the workspace's one user."""
    await api.report()
    _, draft = await api.post(
        "/v1/classifications/papers/drafts", {"project": "p1", "source": "hints"}
    )
    catalogued = POLICY.replace(
        b"classification: accepted", b"classification: crypto-research-mcp", 1
    )
    original = api.policies["p1"]
    api.policies["p1"] = api.store.add_policy(catalogued)
    status, refused = await api.accept(draft["draft"], draft["yaml"])
    assert (status, refused["error"]["kind"]) == (409, "conflict")
    assert "applies only while" in refused["error"]["message"]
    api.policies["p1"] = original
    status, accepted = await api.accept(draft["draft"], draft["yaml"], by=CAROL)
    assert status == 201, accepted
    record = api.store.acceptance("p1", "papers", accepted["revision"])
    assert record is not None
    assert record.accepted_by == "authentik:carol"
