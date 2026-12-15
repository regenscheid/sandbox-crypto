# SPDX-License-Identifier: MIT
"""The server side of the web app's credential form (docs/specs/managed-connectors-and-
skills.md, MC-18, MC-19, MC-22, MC-42; fixture F4's app part, whose page and WebCrypto
sealing are lane M6's): the public key for every user; an admin's sealed envelope stored as
the CLI's is, a member's refused; no answer or log line holds the value or the envelope."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient

from sandbox_science.contracts import sealing
from sandbox_science.orchestrator.control import ControlStore
from sandbox_science.orchestrator.control.store import store_path
from sandbox_science.orchestrator.managed import Actor, ManagedRecords, Server
from sandbox_science.orchestrator.managed.credentials import pending, record_key
from sandbox_science.orchestrator.projects import ProjectStore
from sandbox_science.workspace.app import create_app

from .authentik_support import ADMINS, USERS, Authentik, as_user
from .test_reviews import TOKEN

pytestmark = pytest.mark.asyncio
ClientFactory = Callable[..., Awaitable[TestClient[Any, Any]]]
VALUE = "test-secret-typed-in-the-form-0123456789"
NOTES = Server(
    url="https://notes.example.test/mcp", auth="bearer", headers={"Authorization": "NOTES_TOKEN"}
)


async def test_an_admins_sealed_credential_is_stored_and_a_members_refused(
    aiohttp_client: ClientFactory,
    state_dir: Path,
    static_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    key = sealing.generate("research/atlas-test")
    public = sealing.public(key)
    control = ControlStore(store_path(state_dir))
    records = ManagedRecords(control)
    records.add(Actor(way="cli", name="andy"), "server", "notes", NOTES)
    record_key(state_dir, public)
    authentik = Authentik()
    client = await aiohttp_client(
        create_app(
            ProjectStore(state_dir, readonly=True),
            static_dir,
            login_token=TOKEN,
            forward_auth=authentik.verifier(ADMINS),
        )
    )
    origin = {"Origin": str(client.make_url("/")).rstrip("/")}
    member = {**as_user(authentik.token("bob")), **origin}
    admin = {**as_user(authentik.token("carol", (USERS, ADMINS))), **origin}
    shown = await (await client.get("/api/v0/managed/key", headers=member)).json()
    assert shown == {**public.model_dump(mode="json"), "id": public.id}
    # What the page does: seal in the browser, to the key it was given, for a new write.
    bound = sealing.Bound(
        deployment=shown["deployment"], server="notes", write=sealing.new_write(),
        provider="ss-mcp-notes", headers=NOTES.headers,
    )  # fmt: skip
    envelope = sealing.seal(
        sealing.SealingKey(**{k: shown[k] for k in ("deployment", "key")}),
        bound,
        {"NOTES_TOKEN": VALUE},
    )
    body = {"expected": 0, "envelope": envelope.model_dump(mode="json")}
    url = "/api/v0/managed/servers/notes/credential"
    refused = await client.post(url, json=body, headers=member)
    assert refused.status == 403
    # A body that does not read is refused without repeating it, whatever it holds.
    for wrong in ({"envelope": {"sealed": VALUE}}, {"expected": 0, "envelope": VALUE}):
        malformed = await client.post(url, json=wrong, headers=admin)
        assert malformed.status == 400
        assert VALUE not in await malformed.text()
    stored = await client.post(url, json=body, headers=admin)
    assert stored.status == 200
    answer = await stored.text()
    made = json.loads(answer)
    assert made["body"]["state"] == "pending"
    assert "carol" in made["body"]["set_by"]
    assert VALUE not in answer
    assert envelope.sealed not in answer
    (job,) = pending(records).pending
    assert sealing.unseal(key, job.envelope, job.bound(key.deployment)) == {"NOTES_TOKEN": VALUE}
    (event,) = [e for e in records.events(kind="credential") if e.outcome == "done"]
    assert (event.actor.way, event.actor.admin, "carol" in event.actor.name) == ("app", True, True)
    assert event.actor.sub
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert VALUE not in logged
    assert envelope.sealed not in logged
    control.close()


async def test_without_an_admin_group_the_app_sets_no_credential(
    aiohttp_client: ClientFactory, state_dir: Path, static_dir: Path
) -> None:
    """A note of the review of M3 (D104): with no admin group every user is an admin, so
    the app sets no credential at all, and says the operator's CLI does; the key is still
    every user's to read."""
    key = sealing.generate("research/atlas-test")
    control = ControlStore(store_path(state_dir))
    records = ManagedRecords(control)
    records.add(Actor(way="cli", name="andy"), "server", "notes", NOTES)
    record_key(state_dir, sealing.public(key))
    client = await aiohttp_client(
        create_app(ProjectStore(state_dir, readonly=True), static_dir, login_token=TOKEN)
    )
    assert (
        await client.get("/login", params={"token": TOKEN}, allow_redirects=False)
    ).status == 303
    origin = {"Origin": str(client.make_url("/")).rstrip("/")}
    assert (await client.get("/api/v0/managed/key", headers=origin)).status == 200
    bound = sealing.Bound(
        deployment=key.deployment, server="notes", write=sealing.new_write(),
        provider="ss-mcp-notes", headers=NOTES.headers,
    )  # fmt: skip
    envelope = sealing.seal(sealing.public(key), bound, {"NOTES_TOKEN": VALUE})
    body = {"expected": 0, "envelope": envelope.model_dump(mode="json")}
    refused = await client.post(
        "/api/v0/managed/servers/notes/credential", json=body, headers=origin
    )
    assert refused.status == 403
    assert "needs an admin group" in (await refused.json())["error"]["message"]
    assert pending(records).pending == ()
    control.close()
