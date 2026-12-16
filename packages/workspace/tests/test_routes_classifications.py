# SPDX-License-Identifier: MIT
"""The classification review routes pass the worker's records through, keep receipts and
answer the worker's refusals as the workspace's errors (CL-1 to CL-6)."""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from aiohttp.test_utils import TestClient

from sandbox_science.contracts import ErrorKind
from sandbox_science.contracts.classifications import ClassificationAcceptance, DriftAcceptance
from sandbox_science.contracts.permission_requests import AnsweredBy
from sandbox_science.orchestrator.worker_client import (
    ClassificationExport,
    WorkerAPIError,
    WorkerClient,
)
from sandbox_science.workspace.classifications import (
    ClassificationListing,
    ClassificationSource,
    ClassificationView,
    DraftListing,
    from_worker,
)
from sandbox_science.workspace.mcp_services import ServiceConfig

from .authentik_support import ADMINS, USERS, Authentik, as_user
from .route_support import (
    WORKER_SECRET,
    ServerFactory,
    error_of,
    fake_control,
    origin,
    workspace,
)

ClientFactory = Callable[..., Awaitable[TestClient[Any, Any]]]
DIGEST = "sha256:" + "d" * 64
PIN = "e" * 64
DRAFT = "ab12" * 16
BASE = "/api/v0/projects/p1"
EXPORTED = b"server: papers\ntools: {}\n"
REVISION = hashlib.sha256(EXPORTED).hexdigest()
WIDENING = "read passes without asking, where unclassified is escalate"


def _tool(name: str, effect: str, pin_state: str, **extra: object) -> dict[str, object]:
    return {
        "name": name,
        "effect": effect,
        "reason": "Fetches one page.",
        "rules": [{"argument": "actions", "present": True, "equals": None, "effect": "browse"}],
        "significant": {"url": "url"},
        "sha256": PIN,
        "pin_state": pin_state,
        "mentioned": True,
        "escalates": effect != "read",
        **extra,
    }


def _in_force(server: str) -> dict[str, object]:
    return {
        "server": server,
        "source": {
            "kind": "catalog",
            "name": server,
            "revision": None,
            "pinned": "2026-10-24",
            "accepted_at": None,
            "accepted_by": None,
            "reason": None,
        },
        "digest": DIGEST,
        "tools": [
            _tool("scrape", "read", "current"),
            _tool("crawl", "read", "changed"),
            _tool("monitor", "unclassified", "added", mentioned=False, escalates=True),
        ],
        "drift": {
            "at": "2026-10-25T09:00:00Z",
            "pin": DIGEST,
            "added": [{"name": "monitor", "sha256": PIN}],
            "removed": ["old"],
            "changed": [{"name": "crawl", "sha256": PIN}],
            "held": True,
            "drifts": [
                {
                    "listing": "e" * 64,
                    "at": "2026-10-25T09:00:00Z",
                    "source": "runtime",
                    "added": [{"name": "monitor", "sha256": PIN}],
                    "removed": ["old"],
                    "changed": [{"name": "crawl", "sha256": PIN}],
                }
            ],
        },
    }


class FakeClassifications:
    """The worker client's classification methods, answering from fixed records."""

    def __init__(self) -> None:
        self.calls: list[tuple[object, ...]] = []
        self.refusal: WorkerAPIError | None = None
        self.records: list[Any] = [_in_force("papers"), _in_force("web"), _in_force("elsewhere")]
        self.receipts: dict[str, tuple[tuple[object, ...], object]] = {}
        self.asked_by: list[AnsweredBy | None] = []
        """Who each acceptance and draft names, as the workspace relays them (MC-43)."""

    def _check(self) -> None:
        if self.refusal is not None:
            raise self.refusal

    async def classifications(self, project_id: str) -> object:
        self.calls.append(("classifications", project_id))
        self._check()
        return self.records

    async def classification_drafts(self, project_id: str, server: str) -> object:
        self.calls.append(("drafts", project_id, server))
        self._check()
        return [
            {
                "draft": DRAFT,
                "server": server,
                "created_at": "2026-10-25T08:00:00Z",
                "model": "test-model",
                "yaml": "server: papers\n",
                "tools": [
                    {
                        **_tool("scrape", "write", "current"),
                        "current_effect": "read",
                        "widening": True,
                        "widening_reasons": [WIDENING],
                    }
                ],
            }
        ]

    async def make_classification_draft(
        self, project_id: str, server: str, by: AnsweredBy | None = None
    ) -> object:
        self.calls.append(("draft", project_id, server))
        self.asked_by.append(by)
        self._check()
        drafts = await self.classification_drafts(project_id, server)
        return cast(list[object], drafts)[0]

    def _once(self, operation: str, request: tuple[object, ...], answer: object) -> object:
        """As the worker keeps receipts: a replay answers the first result, another
        request under the same operation ID is a conflict."""
        kept = self.receipts.get(operation)
        if kept is None:
            self.receipts[operation] = (request, answer)
            return answer
        if kept[0] != request:
            raise WorkerAPIError(ErrorKind.CONFLICT, "operation ID names another change", 409)
        return kept[1]

    async def accept_classification_draft(
        self, server: str, draft: str, acceptance: ClassificationAcceptance
    ) -> object:
        request = (
            "accept",
            acceptance.project,
            server,
            draft,
            acceptance.yaml,
            acceptance.reason,
            acceptance.operation_id,
        )
        self.calls.append(request)
        self.asked_by.append(acceptance.by)
        self._check()
        answer = {
            "revision": REVISION,
            "accepted_at": "2026-10-25T10:00:00Z",
            "widenings": ["scrape"],
            "widening_reasons": {"scrape": [WIDENING]},
        }
        return self._once(acceptance.operation_id, request[:-1], answer)

    async def accept_classification_drift(self, server: str, acceptance: DriftAcceptance) -> object:
        request = (
            "drift",
            acceptance.project,
            server,
            acceptance.reason,
            tuple(acceptance.listings),
            acceptance.operation_id,
        )
        self.calls.append(request)
        self.asked_by.append(acceptance.by)
        self._check()
        return self._once(
            acceptance.operation_id, request[:-1], {"accepted_at": "2026-10-25T10:05:00Z"}
        )

    async def export_classification(
        self, project_id: str, server: str, revision: str
    ) -> ClassificationExport:
        self.calls.append(("export", project_id, server, revision))
        self._check()
        return ClassificationExport(
            server, revision, EXPORTED, datetime(2026, 10, 25, 10, 0, tzinfo=UTC)
        )


async def _client(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path, fake: Any
) -> TestClient[Any, Any]:
    return await workspace(
        aiohttp_client,
        state_dir,
        static_dir,
        mcp_project="p1",
        mcp_inventory=(
            ServiceConfig(name="papers", purpose="Papers"),
            ServiceConfig(name="web", purpose="Web pages"),
        ),
        mcp_classifications=fake,
    )


async def test_in_force_views_pass_the_worker_records_through(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    fake = FakeClassifications()
    client = await _client(aiohttp_client, state_dir, static_dir, fake)
    response = await client.get(BASE + "/mcp-services/papers/classification")
    assert response.status == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert await response.json() == {**_in_force("papers"), "project": "p1"}
    listing = await (await client.get(BASE + "/classifications")).json()
    # Only the configured services, by name; a server the launcher does not configure is not
    # shown even when the worker classifies it.
    assert listing["project"] == "p1"
    assert [item["server"] for item in listing["classifications"]] == ["papers", "web"]
    drafts = await (await client.get(BASE + "/mcp-services/web/classification/drafts")).json()
    assert drafts["server"] == "web"
    assert drafts["drafts"][0]["draft"] == DRAFT
    assert drafts["drafts"][0]["tools"][0]["current_effect"] == "read"
    assert drafts["drafts"][0]["tools"][0]["widening_reasons"] == [WIDENING]
    # The answers are the shapes the browser's generated types describe.
    ClassificationView.model_validate(
        await (await client.get(BASE + "/mcp-services/web/classification")).json()
    )
    ClassificationListing.model_validate(listing)
    DraftListing.model_validate(drafts)
    assert ("drafts", "p1", "web") in fake.calls
    # Unknown or unconfigured service, unknown project, a query: refused before the worker.
    calls = len(fake.calls)
    await error_of(
        await client.get(BASE + "/mcp-services/elsewhere/classification"), 404, "not_found"
    )
    await error_of(
        await client.get(BASE + "/mcp-services/nope/classification/drafts"), 404, "not_found"
    )
    await error_of(
        await client.get("/api/v0/projects/no-such/mcp-services/papers/classification"),
        404,
        "not_found",
    )
    await error_of(
        await client.get(BASE + "/mcp-services/papers/classification?x=1"), 400, "invalid_request"
    )
    assert len(fake.calls) == calls
    # A configured service the worker does not classify has none in force.
    fake.records = [_in_force("web")]
    await error_of(await client.get(BASE + "/mcp-services/papers/classification"), 404, "not_found")
    # Another project configures no services here: an empty list, no worker call.
    other = await (await client.get("/api/v0/projects/p2/classifications")).json()
    assert other == {"project": "p2", "classifications": []}


async def test_accepting_a_draft_passes_its_operation_id_to_the_worker(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    fake = FakeClassifications()
    client = await _client(aiohttp_client, state_dir, static_dir, fake)
    path = BASE + f"/mcp-services/papers/classification/drafts/{DRAFT}/accept"
    body = {"yaml": "server: papers\ntools: {}\n", "reason": "Reviewed", "operation_id": "op-1"}

    async def post(value: dict[str, Any], status: int = 200, url: str = path) -> Any:
        response = await client.post(url, json=value, headers=origin(client))
        assert response.status == status, await response.text()
        return await response.json()

    first = await post(body)
    assert first == {
        "revision": REVISION,
        "accepted_at": "2026-10-25T10:00:00Z",
        "widenings": ["scrape"],
        "widening_reasons": {"scrape": [WIDENING]},
    }
    assert fake.calls[-1] == ("accept", "p1", "papers", DRAFT, body["yaml"], "Reviewed", "op-1")
    # The worker keeps the receipt: a retry reaches it again and gets the first answer.
    assert await post(body) == first
    # Another request under the same ID: the worker's conflict is the workspace's 409.
    refused = await post({**body, "reason": "Another"}, 409)
    assert refused["error"]["kind"] == "conflict"
    # Shapes: a reason is required and bounded; no unknown field; a hex draft ID; an ID.
    calls = len(fake.calls)
    for bad in (
        {**body, "operation_id": "op-2", "reason": ""},
        {**body, "operation_id": "op-2", "reason": "   "},
        {**body, "operation_id": "op-2", "reason": "x" * 501},
        {**body, "operation_id": "op-2", "author": "agent"},
        {**body, "operation_id": "-not an id"},
        {"yaml": body["yaml"], "reason": "Reviewed"},
    ):
        await post(bad, 400)
    await post({**body, "operation_id": "op-3"}, 400, path.replace(DRAFT, "NOT-HEX"))
    await post({**body, "operation_id": "op-3"}, 404, path.replace("papers", "elsewhere"))
    # Same origin only.
    for headers in ({}, {"Origin": "https://untrusted.invalid"}):
        assert (await client.post(path, json=body, headers=headers)).status == 403
    assert len(fake.calls) == calls


async def test_drift_reacceptance_needs_a_reason_and_passes_its_operation_id(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    fake = FakeClassifications()
    client = await _client(aiohttp_client, state_dir, static_dir, fake)
    path = BASE + "/mcp-services/web/drift/accept"
    response = await client.post(
        path, json={"reason": "", "operation_id": "d-1"}, headers=origin(client)
    )
    await error_of(response, 400, "invalid_request")
    assert fake.calls == []
    # Without the digests of the listings it showed, it is refused before the worker.
    missing = {"reason": "Checked the added tool", "operation_id": "d-1"}
    response = await client.post(path, json=missing, headers=origin(client))
    await error_of(response, 400, "invalid_request")
    assert fake.calls == []
    body = {**missing, "listings": ["e" * 64]}
    first = await (await client.post(path, json=body, headers=origin(client))).json()
    assert first == {"accepted_at": "2026-10-25T10:05:00Z"}
    assert fake.calls[-1] == (
        "drift", "p1", "web", "Checked the added tool", ("e" * 64,), "d-1",
    )  # fmt: skip
    assert await (await client.post(path, json=body, headers=origin(client))).json() == first
    response = await client.post(
        path, json={**body, "reason": "Something else"}, headers=origin(client)
    )
    await error_of(response, 409, "conflict")


async def test_a_revision_exports_as_its_yaml_with_the_workers_headers(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    fake = FakeClassifications()
    client = await _client(aiohttp_client, state_dir, static_dir, fake)
    path = BASE + f"/mcp-services/papers/classification/revisions/{REVISION}/export"
    response = await client.get(path)
    assert response.status == 200
    assert await response.read() == EXPORTED
    assert response.headers["Content-Type"].startswith("application/yaml")
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Classification-Server"] == "papers"
    assert response.headers["X-Classification-Revision"] == REVISION
    assert response.headers["X-Classification-Accepted-At"] == "2026-10-25T10:00:00+00:00"
    assert response.headers["Content-Disposition"].startswith("attachment;")
    assert fake.calls == [("export", "p1", "papers", REVISION)]
    # Not a revision, not a configured service, a query: refused before the worker.
    await error_of(await client.get(path.replace(REVISION, "NOT-HEX")), 400, "invalid_request")
    await error_of(await client.get(path.replace("papers", "elsewhere")), 404, "not_found")
    await error_of(await client.get(path + "?x=1"), 400, "invalid_request")
    assert len(fake.calls) == 1
    # The worker's refusal is the workspace's error.
    fake.refusal = WorkerAPIError(ErrorKind.NOT_FOUND, "no such revision", 404)
    await error_of(await client.get(path), 404, "not_found")


async def test_worker_refusals_answer_as_workspace_errors(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    fake = FakeClassifications()
    client = await _client(aiohttp_client, state_dir, static_dir, fake)
    path = BASE + f"/mcp-services/papers/classification/drafts/{DRAFT}/accept"
    body = {"yaml": "bad: [\n", "reason": "Reviewed", "operation_id": "r-1"}
    fake.refusal = WorkerAPIError(ErrorKind.INVALID_REQUEST, "line 1: not a classification", 400)
    error = await error_of(
        await client.post(path, json=body, headers=origin(client)), 400, "invalid_request"
    )
    assert error["message"] == "line 1: not a classification"
    fake.refusal = WorkerAPIError(ErrorKind.POLICY_DENIED, "only an admin accepts", 403)
    await error_of(
        await client.post(path, json={**body, "operation_id": "r-2"}, headers=origin(client)),
        403,
        "policy_denied",
    )
    fake.refusal = WorkerAPIError(ErrorKind.INTERNAL, WORKER_SECRET, 500)
    response = await client.get(BASE + "/mcp-services/papers/classification")
    await error_of(response, 503, "unavailable")
    assert WORKER_SECRET not in await response.text()
    fake.refusal = WorkerAPIError(ErrorKind.NOT_FOUND, "no such draft", 404)
    await error_of(
        await client.get(BASE + "/mcp-services/papers/classification/drafts"), 404, "not_found"
    )
    # A worker answer of the wrong shape is unavailable, not passed on.
    fake.refusal = None
    fake.records = [{"tools": []}]
    await error_of(await client.get(BASE + "/classifications"), 503, "unavailable")


async def test_without_the_worker_routes_classifications_are_unavailable(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    client = await _client(aiohttp_client, state_dir, static_dir, None)
    await error_of(await client.get(BASE + "/classifications"), 503, "unavailable")
    await error_of(
        await client.post(
            BASE + "/mcp-services/papers/drift/accept",
            json={"reason": "r", "operation_id": "n-1", "listings": []},
            headers=origin(client),
        ),
        503,
        "unavailable",
    )


def test_a_worker_client_is_a_source_only_with_every_route() -> None:
    class Partial:
        async def classifications(self, project_id: str) -> object:
            return []

    fake = FakeClassifications()
    assert from_worker(fake) is fake  # pyright: ignore[reportArgumentType]
    assert from_worker(Partial()) is None  # pyright: ignore[reportArgumentType]
    assert from_worker(None) is None


def test_the_workers_client_has_the_source_methods_with_the_sources_signatures() -> None:
    def as_source(worker: WorkerClient) -> ClassificationSource:
        return worker  # pyright checks every name, order and type against the client

    worker = WorkerClient("http://worker.invalid", "token")
    assert from_worker(worker) is worker
    assert as_source is not None


async def test_with_an_admin_group_accepting_is_the_admins(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    """D104 (CL-3, CL-4): a member reads classifications and drafts but neither accepts a
    draft nor re-accepts after drift; a member of the admin group does."""
    fake = FakeClassifications()
    authentik = Authentik()
    client = await workspace(
        aiohttp_client,
        state_dir,
        static_dir,
        login=False,
        mcp_project="p1",
        mcp_inventory=(ServiceConfig(name="papers", purpose="Papers"),),
        mcp_classifications=fake,
        forward_auth=authentik.verifier(ADMINS),
    )
    member = as_user(authentik.token("bob"))
    admin = as_user(authentik.token("carol", (USERS, ADMINS)))
    draft = BASE + f"/mcp-services/papers/classification/drafts/{DRAFT}/accept"
    drift = BASE + "/mcp-services/papers/drift/accept"
    accept = {"yaml": "server: papers\n", "reason": "Reviewed", "operation_id": "op-a"}
    reaccept = {"reason": "Checked", "operation_id": "op-d", "listings": ["e" * 64]}
    assert (await client.get(BASE + "/classifications", headers=member)).status == 200
    for path, body in ((draft, accept), (drift, reaccept)):
        response = await client.post(path, json=body, headers={**member, **origin(client)})
        error = await error_of(response, 403, "policy_denied")
        assert ADMINS in error["message"]
    assert [call[0] for call in fake.calls] == ["classifications"]
    for path, body in ((draft, accept), (drift, reaccept)):
        response = await client.post(path, json=body, headers={**admin, **origin(client)})
        assert response.status == 200, await response.text()
    assert [call[0] for call in fake.calls][-2:] == ["accept", "drift"]
    # Each names the admin who took it, which the worker records (MC-43, review note 5).
    assert [(by.user, by.sub) if by else None for by in fake.asked_by] == [
        ("authentik:carol", "sub-carol"),
        ("authentik:carol", "sub-carol"),
    ]


async def test_without_an_admin_group_every_user_accepts(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    fake = FakeClassifications()
    authentik = Authentik()
    client = await workspace(
        aiohttp_client,
        state_dir,
        static_dir,
        login=False,
        mcp_project="p1",
        mcp_inventory=(ServiceConfig(name="papers", purpose="Papers"),),
        mcp_classifications=fake,
        forward_auth=authentik.verifier(),
    )
    member = as_user(authentik.token("bob"))
    path = BASE + f"/mcp-services/papers/classification/drafts/{DRAFT}/accept"
    body = {"yaml": "server: papers\n", "reason": "Reviewed", "operation_id": "op-b"}
    response = await client.post(path, json=body, headers={**member, **origin(client)})
    assert response.status == 200, await response.text()


async def test_on_connector_sandboxes_each_project_reviews_its_own_services(
    aiohttp_client: ClientFactory, aiohttp_server: ServerFactory, state_dir: Path, static_dir: Path
) -> None:
    """The review stays per project, over the services control's status names for it: p1
    reviews papers and web, p2 papers alone, though the worker classifies web for it too.
    While control cannot be asked, the list and each service's routes say so (503), as the
    check and the settings do, never that the project has no service."""
    fake = FakeClassifications()
    control, checks = await fake_control(aiohttp_server)
    client = await workspace(
        aiohttp_client,
        state_dir,
        static_dir,
        mcp_inventory=(
            ServiceConfig(name="papers", purpose="Papers"),
            ServiceConfig(name="web", purpose="Web pages"),
        ),
        mcp_checks=checks,
        mcp_classifications=fake,
    )

    async def reviewed(project: str) -> list[object]:
        listing = await (await client.get(f"/api/v0/projects/{project}/classifications")).json()
        assert listing["project"] == project
        return [item["server"] for item in listing["classifications"]]

    assert await reviewed("p1") == ["papers", "web"]
    assert await reviewed("p2") == ["papers"]
    await error_of(
        await client.get("/api/v0/projects/p2/mcp-services/web/classification"), 404, "not_found"
    )
    assert ("classifications", "p2") in fake.calls
    control.down = True
    calls = len(fake.calls)
    said = await error_of(
        await client.get("/api/v0/projects/p1/classifications"), 503, "unavailable"
    )
    assert said["message"] == "control cannot be asked which services this project gets"
    for path in (
        "/mcp-services/papers/classification",
        "/mcp-services/papers/classification/drafts",
    ):
        await error_of(await client.get("/api/v0/projects/p1" + path), 503, "unavailable")
    accept = await client.post(
        "/api/v0/projects/p1/mcp-services/papers/drift/accept",
        json={"reason": "Reviewed", "operation_id": "op-d", "listings": []},
        headers=origin(client),
    )
    await error_of(accept, 503, "unavailable")
    assert len(fake.calls) == calls  # nothing asked of the worker meanwhile


async def test_a_draft_from_hints_is_an_admins_and_the_workers_to_make(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    """MC-32 and MC-42: an admin asks the worker for a draft of a service's classification
    from its listing's hints, which the workspace passes through with its project; a
    member is refused before the worker is asked, as is any body but ``{"source":
    "hints"}``, a service the project is not given, or a request from another origin."""
    fake = FakeClassifications()
    authentik = Authentik()
    client = await workspace(
        aiohttp_client,
        state_dir,
        static_dir,
        login=False,
        mcp_project="p1",
        mcp_inventory=(ServiceConfig(name="papers", purpose="Papers"),),
        mcp_classifications=fake,
        forward_auth=authentik.verifier(ADMINS),
    )
    member = as_user(authentik.token("bob"))
    admin = {**as_user(authentik.token("carol", (USERS, ADMINS))), **origin(client)}
    path = BASE + "/mcp-services/papers/classification/drafts"
    response = await client.post(
        path, json={"source": "hints"}, headers={**member, **origin(client)}
    )
    assert ADMINS in (await error_of(response, 403, "policy_denied"))["message"]
    for body in ({}, {"source": "model"}, {"source": "hints", "model": "main"}):
        await error_of(await client.post(path, json=body, headers=admin), 400, "invalid_request")
    elsewhere = path.replace("papers", "elsewhere")
    await error_of(
        await client.post(elsewhere, json={"source": "hints"}, headers=admin), 404, "not_found"
    )
    other = {**admin, "Origin": "https://untrusted.invalid"}
    assert (await client.post(path, json={"source": "hints"}, headers=other)).status == 403
    assert [call for call in fake.calls if call[0] == "draft"] == []
    response = await client.post(path, json={"source": "hints"}, headers=admin)
    assert response.status == 200, await response.text()
    found = await response.json()
    assert (found["project"], found["server"], found["draft"]) == ("p1", "papers", DRAFT)
    assert ("draft", "p1", "papers") in fake.calls
    (by,) = fake.asked_by  # the admin who asked, which the worker keeps with the draft
    assert by is not None
    assert (by.user, by.sub) == ("authentik:carol", "sub-carol")
