# SPDX-License-Identifier: MIT
"""Control follows the managed records (docs/specs/managed-connectors-and-skills.md, MC-25
to MC-27; fixture F6's control side): the connectors the records give the owners and
runs, within the deployment's projects; ``GET /managed/connectors`` for the Kubernetes
runtime manager and the host launcher, each with its own token; a run offered only the
servers the records still assign; and the approval control observes in an owner's
registration."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from sandbox_science.contracts.managed_connectors import ManagedConnectors
from sandbox_science.orchestrator.confinement.connector_access import ConnectorAccess, ManagedSource
from sandbox_science.orchestrator.confinement.connector_hub import ConnectorHub
from sandbox_science.orchestrator.confinement.server import ConnectorAccessSettings, create_app
from sandbox_science.orchestrator.control import ControlStore
from sandbox_science.orchestrator.control.store import store_path
from sandbox_science.orchestrator.managed import (
    Assignment,
    Behind,
    ManagedRecords,
    Project,
    Server,
)
from sandbox_science.orchestrator.managed.connectors import entry, view
from sandbox_science.testing import FakeClock

from .managed_support import OPERATOR, assign
from .test_confinement_control import private
from .test_confinement_credentials import FIRST, MANAGER, configured
from .test_confinement_tls import worker_ready

ACCESS = Server(
    url="https://research-mcp.example/mcp",
    auth="headers",
    headers={"CF-Access-Client-Id": "CF_ACCESS_CLIENT_ID"},
    provider="research-access",
    about="Cryptography research servers",
    index=False,
    behind={"e-print-mcp": Behind(about="IACR ePrint", index=True)},
)
LAUNCHER = "test-secret-launcher-fence-capability-0123456789"


def records_of(state: Path) -> ManagedRecords:
    return ManagedRecords(ControlStore(store_path(state)))


def test_the_records_give_the_owners_each_connector_projects_servers(tmp_path: Path) -> None:
    """MC-25 to MC-27, MC-45: each connector project of the deployment with the servers
    assigned to it, each with its URL, headers and provider; a disabled server is
    unassigned from every project; one whose credential is not applied is held back with
    its reason and given to no owner; a connector project not of the deployment is left
    out; what the index says comes from the servers' purposes."""
    state = tmp_path / "state"
    assign(state, {"crypto": ("research", "papers"), "lattice": ("papers",)}, {"research": ACCESS})
    records = records_of(state)
    records.add(OPERATOR, "server", "keys", Server(auth="bearer", headers={"X-Key": "KEY"}))
    records.add(OPERATOR, "assignment", "lattice/keys", Assignment())
    records.add(OPERATOR, "server", "gone", Server())
    records.add(OPERATOR, "assignment", "lattice/gone", Assignment())
    records.disable(OPERATOR, "gone", expected=1)
    records.add(OPERATOR, "project", "elsewhere", Project())
    found = view(records.control, ("crypto", "lattice"))
    records.control.close()
    served = found.served
    assert served.projects == {"crypto": ("papers", "research"), "lattice": ("papers",)}
    assert set(served.servers) == {"papers", "research"}
    research = served.servers["research"]
    assert (research.url, research.headers, research.provider) == (
        "https://research-mcp.example/mcp",
        {"CF-Access-Client-Id": "CF_ACCESS_CLIENT_ID"},
        "research-access",
    )
    assert research.providers("research", ("other",)) == {"research-access"}
    assert served.servers["papers"].providers("papers", ("other",)) == {"ss-mcp-papers", "other"}
    assert found.assigned == {"crypto": ("papers", "research"), "lattice": ("keys", "papers")}
    assert found.held == {"keys": "awaiting_credential"}
    assert found.outside == ("elsewhere",)
    assert found.about == {
        "research": "Cryptography research servers",
        "research/e-print-mcp": "IACR ePrint",
    }
    assert found.shown == ("keys", "papers", "research/e-print-mcp")
    assert served.revision > 0
    # The answer the owners read checks as theirs.
    assert ManagedConnectors.model_validate_json(served.model_dump_json()) == served


def test_the_policy_entry_a_server_needs_names_its_provider(tmp_path: Path) -> None:
    """MC-16: the entry for each auth mode, its headers bound to the server's provider, and
    none a classification or a tool rule, which stay the operator's."""
    assert entry("research", ACCESS) == {
        "url": "https://research-mcp.example/mcp",
        "revision": "2025-11-25",
        "auth": {
            "mode": "headers",
            "headers": {"CF-Access-Client-Id": "${provider:research-access.CF_ACCESS_CLIENT_ID}"},
        },
    }
    keyed = entry("keys", Server(auth="bearer", headers={"Authorization": "KEY"}))
    assert keyed["auth"] == {"mode": "bearer", "provider": "ss-mcp-keys"}
    assert entry("signed", Server(auth="oauth"))["auth"] == {
        "mode": "oauth",
        "registration": "dcr",
        "refresh": "gateway",
        "provider": "ss-mcp-signed",
    }


def test_a_read_that_fails_keeps_the_last_one(tmp_path: Path) -> None:
    """A read of the records that fails changes nothing a run sees: the last read stands,
    and before any, nothing is given."""
    state = tmp_path / "state"
    assign(state, {"crypto": ("papers",)})
    clock = FakeClock()
    control = ControlStore(store_path(state))
    source = ManagedSource(control, ("crypto",), clock=clock)
    assert source().served.projects == {"crypto": ("papers",)}
    control.close()
    store_path(state).write_bytes(b"not a database")
    clock.advance(5)
    assert source().served.projects == {"crypto": ("papers",)}


def test_a_run_is_offered_only_what_the_records_still_assign(tmp_path: Path) -> None:
    """MC-26: a registration the owner has not replaced yet names a server the records no
    longer assign: no run is offered it; a project the records no longer make a connector
    project is offered none, whatever its registration says."""
    state = tmp_path / "state"
    assign(state, {"crypto": ("papers", "web")})
    path = tmp_path / "crypto.json"
    path.write_text(json.dumps({"token_sha256": "0" * 64, "servers": ["papers", "web"]}))
    path.chmod(0o600)
    hub = ConnectorHub({"crypto": path}, image_revision="r")
    clock = FakeClock()
    control = ControlStore(store_path(state))
    access = ConnectorAccess(
        cast(Any, None), hub, ManagedSource(control, ("crypto",), fresh=1, clock=clock)
    )
    assert access.served("crypto") == ("papers", "web")
    records = ManagedRecords(control)
    records.remove(OPERATOR, "assignment", "crypto/web", expected=1)
    clock.advance(2)
    assert access.served("crypto") == ("papers",)
    records.remove(OPERATOR, "project", "crypto", expected=1)
    clock.advance(2)
    assert access.served("crypto") is None
    assert access.withheld("crypto") == {"offered": False, "reason": "not_configured"}
    control.close()


def test_control_observes_an_approval_in_the_owners_registration(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """F6's control side and MC-43: a server the owner left out awaiting its policy, served
    in its next registration after the operator's ``policy add``, is said as observed, with
    the revision, once."""
    path = tmp_path / "crypto.json"
    hub = ConnectorHub({"crypto": path}, image_revision="r")

    def registered(found: dict[str, object]) -> None:
        path.write_text(json.dumps({"token_sha256": "0" * 64, **found}))
        path.chmod(0o600)

    registered({"servers": ["papers"], "left_out": {"web": "awaiting_policy"}})
    assert hub.registration("crypto") is not None
    caplog.set_level(logging.INFO)
    revision = "sha256:" + "2" * 64
    registered({"servers": ["papers", "web"], "policy": revision})
    for _ in range(3):
        hub.registration("crypto")
    said = [r.getMessage() for r in caplog.records if "observed" in r.getMessage()]
    assert said == [
        f"managed change: observed crypto/web served under the policy revision {revision}, "
        "awaiting_policy before"
    ]


async def test_the_owners_read_the_managed_connectors_each_with_its_own_token(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    """MC-25: the Kubernetes runtime manager reads ``GET /managed/connectors`` on control's
    manager listener with its token, the host launcher on control's own listener with its
    fence token; anything else is 404, and the answer holds no value of a credential."""
    port, listen = unused_tcp_port_factory(), unused_tcp_port_factory()
    assign(tmp_path / "state", {"crypto": ("research",)}, {"research": ACCESS})
    worker = web.Application()
    worker.router.add_get("/v1/ready", worker_ready)
    async with TestServer(worker) as backend:
        settings = configured(
            tmp_path,
            str(backend.make_url("")),
            port,
            projects=("crypto", "lattice"),
            connectors=ConnectorAccessSettings(
                listen=f"127.0.0.1:{listen}", directory=tmp_path / "memory", issued=True
            ),
        )
        async with TestServer(create_app(settings)) as control, aiohttp.ClientSession() as http:
            manager = f"http://127.0.0.1:{port}/managed/connectors"
            for token in (None, "test-secret-wrong", LAUNCHER):
                headers = {"Authorization": f"Bearer {token}"} if token else {}
                async with http.get(manager, headers=headers) as refused:
                    assert refused.status == 404
            async with http.get(manager, headers={"Authorization": "Bearer " + MANAGER}) as ok:
                assert ok.status == 200
                found = ManagedConnectors.model_validate(await ok.json())
            assert found.projects == {"crypto": ("research",)}
            assert found.servers["research"].provider == "research-access"
            # Control's own listener has the route for the host launcher's fence token only,
            # which this deployment does not have.
            own = str(control.make_url("/managed/connectors"))
            async with http.get(own, headers={"Authorization": "Bearer " + MANAGER}) as none:
                assert none.status == 404
            # The manager's issue names only servers the records assign to the project.
            issue = {"request": FIRST, "project": "lattice", "servers": ["research"]}
            async with http.post(
                f"http://127.0.0.1:{port}/connectors/credentials",
                json=issue,
                headers={"Authorization": "Bearer " + MANAGER},
            ) as refused:
                assert refused.status == 400
    fence = private(tmp_path / "fence.sha256", hashlib.sha256(LAUNCHER.encode()).hexdigest())
    host = configured(
        tmp_path,
        "http://127.0.0.1:9",
        unused_tcp_port_factory(),
        projects=("crypto",),
        manager_token_sha256_file=None,
        fence_token_sha256_file=fence,
        connectors=ConnectorAccessSettings(
            listen=f"127.0.0.1:{unused_tcp_port_factory()}", directory=tmp_path / "connectors"
        ),
    )
    async with TestServer(create_app(host)) as control, aiohttp.ClientSession() as http:
        own = str(control.make_url("/managed/connectors"))
        async with http.get(own, headers={"Authorization": "Bearer " + MANAGER}) as refused:
            assert refused.status == 404
        async with http.get(own, headers={"Authorization": "Bearer " + LAUNCHER}) as ok:
            assert ok.status == 200
            assert ManagedConnectors.model_validate(await ok.json()).projects == {
                "crypto": ("research",)
            }
            assert "test-secret" not in await ok.text()
