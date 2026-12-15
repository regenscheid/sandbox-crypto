# SPDX-License-Identifier: MIT
"""The host launcher's connector sandboxes (docs/specs/connector-sandboxes.md, CS-1 to
CS-8, CS-21, CS-25, CS-28 to CS-31; fixtures F8 to F10): ``up`` gives each project
``[mcp_direct] projects`` names a connector sandbox of its own, compiled from that project's
policy revision in force, labelled and bound for it, with the providers its endpoints bind,
and run with a token registered first; the agent runtime's sandbox has no MCP egress.

``up`` runs with the stand-ins of test_up.py and the OpenShell CLI's (fake_openshell.py),
whose connector exec says it is ready with the token its sandbox holds; the worker
stand-in answers each project's fence inputs. The fence's poll, the recovery's bound and
the real connector process (F9, F10) are test_connector_owner.py's, in its process."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from sandbox_science.launcher.config import load_config
from sandbox_science.launcher.state import Layout

from .conftest import LAUNCHER_WAIT, free_port
from .test_direct_mcp import DIRECT, LATTICE, PROFILE, SERVER, direct_files

pytestmark = pytest.mark.slow

PAPERS = "papers"
"""The second project's server, which its policy declares and the first's does not."""
TWO = [
    {"id": "crypto", "profile": "minimal", "sessions": ["main"]},
    {"id": "lattice", "profile": "minimal", "sessions": ["main"]},
]
CONNECTORS: dict[str, Any] = {
    "projects": ["crypto", "lattice"],
    "servers": {**DIRECT["servers"], PAPERS: {}},
    "providers": [SERVER],
    "about": DIRECT["about"],
}


def wait_for(condition: Callable[[], bool], what: str, timeout: float = LAUNCHER_WAIT) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, what
        time.sleep(0.1)


def revision(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def two_projects(tmp_path: Path, site: dict[str, Any]) -> dict[str, Path]:
    """The deployment's files, the gateway's provider, and each project's own policy as
    the worker answers it: crypto the example policy's, lattice a policy of its own."""
    files = direct_files(tmp_path)
    lattice = files / "lattice-policy.yaml"
    lattice.write_text(LATTICE)
    policies = {"crypto": files / "policy.yaml", "lattice": lattice}
    site["journal"].with_name("journal.policies").write_text(
        json.dumps({project: str(path) for project, path in policies.items()})
    )
    (tmp_path / "openshell.json").write_text(json.dumps({"providers": [SERVER], "sandboxes": {}}))
    return policies


def sandboxes(tmp_path: Path) -> dict[str, dict[str, Any]]:
    return json.loads((tmp_path / "openshell.json").read_text())["sandboxes"]


def connector_of(made: dict[str, dict[str, Any]], project: str) -> tuple[str, dict[str, Any]]:
    (found,) = [
        (name, sandbox)
        for name, sandbox in made.items()
        if name.startswith("ss-conn-")
        and sandbox.get("labels", {}).get("sandbox-science.io/project") == project
    ]
    return found


def tokens(journal: Path, name: str) -> list[str]:
    """The digests of the tokens the connector of sandbox ``name`` ran with, in order."""
    return [
        line.split()[-1]
        for line in journal.read_text().splitlines()
        if line.startswith(f"openshell connector {name} token ")
    ]


def registered(layout: Layout, project: str) -> dict[str, Any]:
    return json.loads((layout.root / "connectors" / project / "registration.json").read_text())


def test_up_gives_each_project_a_connector_sandbox_and_the_runtime_no_mcp_egress(
    site: dict[str, Any], tmp_path: Path
) -> None:
    """F8 and test_up's two projects: each project's connector sandbox is labelled for it,
    bound to the revision its fence was compiled from, its middleware config naming its
    project, and attaches only the providers its endpoints bind; a server a project's policy
    does not declare is left out of that project's alone. The runtime's sandbox has no MCP
    endpoint, middleware, provider, label or binding, and no endpoint of control's connector
    listener. Each connector runs with the token registered for its project. The stop
    deletes and unbinds them, and forgets their registrations."""
    policies = two_projects(tmp_path, site)
    listen = free_port(site["taken"])
    launcher = site["launch"](
        projects=TWO,
        mcp_direct=CONNECTORS,
        orchestrator={"connector_listen": f"127.0.0.1:{listen}"},
    )
    launcher.expect("Stop:")
    layout = Layout(load_config(launcher.config).state_dir)
    made = sandboxes(tmp_path)
    crypto_name, crypto = connector_of(made, "crypto")
    lattice_name, lattice = connector_of(made, "lattice")
    (runtime_name,) = [name for name in made if name.startswith("ss-orch-")]
    runtime = made[runtime_name]
    # Each connector attaches the providers its endpoints bind, of [mcp_direct] providers.
    assert crypto["providers"] == [SERVER]
    assert "providers" not in lattice
    crypto_policy = yaml.safe_load(crypto["policy"])
    lattice_policy = yaml.safe_load(lattice["policy"])
    assert set(crypto_policy["network_policies"]) == {
        f"mcp-{SERVER}",
        "sandbox-science-connector-control",
    }
    assert set(lattice_policy["network_policies"]) == {
        f"mcp-{PAPERS}",
        "sandbox-science-connector-control",
    }
    for policy, project in ((crypto_policy, "crypto"), (lattice_policy, "lattice")):
        (endpoint,) = policy["network_policies"]["sandbox-science-connector-control"]["endpoints"]
        assert (endpoint["host"], endpoint["ports"]) == ("host.openshell.internal", [listen])
        (middleware,) = policy["network_middlewares"].values()
        assert middleware["config"]["mcp"] == {"project": project, "caller": "agent-runtime"}
        assert middleware["config"]["policy"]["digest"] == revision(policies[project])
    assert "left out of project crypto's connectors" in launcher.output
    assert "left out of project lattice's connectors" in launcher.output
    # Bound once Ready to the revision each fence was compiled from; the runtime is not.
    bindings = site["journal"].with_name("journal.bindings").read_text().splitlines()
    assert sorted(bindings) == sorted(
        [
            f"bind crypto {crypto['id']} {revision(policies['crypto'])}",
            f"bind lattice {lattice['id']} {revision(policies['lattice'])}",
        ]
    )
    # The runtime's sandbox: its platform services alone (CS-8).
    assert "providers" not in runtime
    assert "labels" not in runtime
    runtime_policy = yaml.safe_load((layout.root / "orchestrator/policy.yaml").read_text())
    assert "network_middlewares" not in runtime_policy
    assert not any(name.startswith("mcp-") for name in runtime_policy["network_policies"])
    ports = {
        port
        for entry in runtime_policy["network_policies"].values()
        for endpoint in entry["endpoints"]
        for port in endpoint.get("ports", [])
    }
    assert listen not in ports
    assert "mcp" not in json.loads((layout.root / "orchestrator/upload/runtime.json").read_text())
    # Each connector runs with its project's registered token and its own settings.
    named = ((crypto_name, "crypto", [SERVER]), (lattice_name, "lattice", [PAPERS]))
    for name, project, servers in named:
        found = registered(layout, project)
        assert found["servers"] == servers
        # Control reads the token's digest alone, beside what the owner left out and the
        # revision it compiled; the connector holds the token.
        assert set(found) == {"token_sha256", "servers", "left_out", "policy"}
        uploaded = (tmp_path / "uploads" / name / "connector.token").read_text().strip()
        assert hashlib.sha256(uploaded.encode()).hexdigest() == found["token_sha256"]
        assert tokens(site["journal"], name) == [found["token_sha256"][:16]]
        uploaded = json.loads((tmp_path / "uploads" / name / "connector.json").read_text())
        assert uploaded["project"] == project
        assert sorted(uploaded["servers"]) == servers
        assert uploaded["control_url"] == f"http://host.openshell.internal:{listen}/connector"
        mode = os.stat(tmp_path / "uploads" / name / "connector.token").st_mode
        assert mode & 0o077 == 0
    for name in (crypto_name, lattice_name):
        token = (tmp_path / "uploads" / name / "connector.token").read_text().strip()
        assert token not in launcher.output
    host = json.loads((layout.root / "orchestrator/control.json").read_text())
    assert host["connectors"]["directory"] == str(layout.root / "connectors")
    # The servers and connector projects are the records the file launcher makes (MC-26).
    records = json.loads(Path(f"{site['journal']}.managed.json").read_text())
    assert list(records["servers"]) == [SERVER, PAPERS]
    assert set(records["projects"]) == {"crypto", "lattice"}
    shown = launcher.command("status")
    assert shown.returncode == 0, shown.stdout + shown.stderr
    for project, name in (("crypto", crypto_name), ("lattice", lattice_name)):
        assert f"  connector-{project}: process" in shown.stdout
        assert f"  project {project}'s connector: running in {name}" in shown.stdout
    launcher.process.send_signal(signal.SIGINT)
    assert launcher.finish() == 0
    assert not any(name.startswith("ss-conn-") for name in sandboxes(tmp_path))
    unbound = site["journal"].with_name("journal.bindings").read_text().splitlines()
    assert f"unbind {crypto['id']}" in unbound
    assert f"unbind {lattice['id']}" in unbound
    for project in ("crypto", "lattice"):
        assert not (layout.root / "connectors" / project / "registration.json").exists()
        assert list((layout.root / "connectors" / project / "records").iterdir()) == []


def test_a_connector_whose_process_ends_is_attached_again_with_a_new_token(
    site: dict[str, Any], tmp_path: Path
) -> None:
    """CS-31 and CS-10: its sandbox kept, its process runs again, with a token registered
    first, so the process that ended could never connect again."""
    direct_files(tmp_path)
    (tmp_path / "openshell.json").write_text(json.dumps({"providers": [SERVER], "sandboxes": {}}))
    launcher = site["launch"](parts={"openshell": "connector-exits-once"}, mcp_direct=DIRECT)
    launcher.expect("Stop:")
    layout = Layout(load_config(launcher.config).state_dir)
    name, _ = connector_of(sandboxes(tmp_path), "crypto")
    launcher.expect("automatic project crypto's connector replacement attempt 1/10")
    wait_for(lambda: len(tokens(site["journal"], name)) == 2, "the connector was not attached")
    first, second = tokens(site["journal"], name)
    assert first != second
    assert registered(layout, "crypto")["token_sha256"][:16] == second
    # The same sandbox: attached again, not replaced.
    assert [n for n in sandboxes(tmp_path) if n.startswith("ss-conn-")] == [name]
    launcher.process.send_signal(signal.SIGINT)
    assert launcher.finish() == 0


def test_down_deletes_the_connector_sandboxes_a_killed_launcher_left(
    site: dict[str, Any], tmp_path: Path
) -> None:
    direct_files(tmp_path)
    (tmp_path / "openshell.json").write_text(json.dumps({"providers": [SERVER], "sandboxes": {}}))
    launcher = site["launch"](mcp_direct=DIRECT)
    launcher.expect("Stop:")
    name, _ = connector_of(sandboxes(tmp_path), "crypto")
    launcher.process.kill()
    launcher.finish()
    shown = launcher.command("status")
    assert shown.returncode == 4
    assert f"but project crypto's connector sandbox {name} may be left" in shown.stdout
    stopped = launcher.command("down")
    assert stopped.returncode == 0, stopped.stdout + stopped.stderr
    assert f"deleted the connector sandbox {name}" in stopped.stdout
    assert name not in sandboxes(tmp_path)
    assert launcher.command("status").returncode == 3


def test_an_upgrade_from_a_one_project_deployment_leaves_no_runtime_with_mcp_egress(
    site: dict[str, Any], tmp_path: Path
) -> None:
    """CS-38: the recorded runtime sandbox, which held the provider and the MCP egress, is
    deleted and unbound; the older ``project`` is read as ``projects``, with a notice."""
    direct_files(tmp_path)
    old = {
        "id": "0" * 32,
        "phase": "Ready",
        "image": "sandbox-science/orchestrator:old",
        "providers": [SERVER],
        "labels": {"sandbox-science.io/project": "crypto"},
        "policy": "network_policies: {mcp-crypto-research-mcp: {}}\n",
    }
    (tmp_path / "openshell.json").write_text(
        json.dumps({"providers": [SERVER], "sandboxes": {"ss-orch-0123456789": old}})
    )
    # The state directory an earlier launcher left, as make_config names it.
    state = tmp_path / "site" / "state"
    for directory in (state, state / "orchestrator"):
        directory.mkdir(mode=0o700, exist_ok=True)
        directory.chmod(0o700)
    record = state / "orchestrator" / "sandbox.json"
    record.write_text(json.dumps({"name": "ss-orch-0123456789", "id": old["id"]}) + "\n")
    record.chmod(0o600)
    launcher = site["launch"](mcp_direct={**DIRECT, "project": "crypto"})
    launcher.expect("Stop:")
    assert "mcp_direct.project is read as projects = ['crypto']" in launcher.output
    made = sandboxes(tmp_path)
    assert "ss-orch-0123456789" not in made
    (runtime,) = [sandbox for name, sandbox in made.items() if name.startswith("ss-orch-")]
    assert "providers" not in runtime
    connector_of(made, "crypto")
    bindings = site["journal"].with_name("journal.bindings").read_text().splitlines()
    assert f"unbind {old['id']}" in bindings
    launcher.process.send_signal(signal.SIGINT)
    assert launcher.finish() == 0


def test_a_provider_is_updated_only_on_refresh_and_before_any_connector_is_made(
    site: dict[str, Any], tmp_path: Path
) -> None:
    """CS-31: each update disconnects every sandbox the provider is attached to, so ``up``
    updates it only when the gateway lacks it or ``--refresh-provider`` asks, before it
    makes any connector, which then takes the new value."""
    direct_files(tmp_path)
    (tmp_path / "openshell.json").write_text(json.dumps({"providers": [], "sandboxes": {}}))
    owners = tmp_path / "cloudflare.env"
    owners.write_text("CF_ACCESS_CLIENT_ID=test-secret-id\nCF_ACCESS_CLIENT_SECRET=test-secret\n")
    owners.chmod(0o600)
    direct = {**DIRECT, "provider_env_file": str(owners), "provider_profile": str(PROFILE)}
    journal = site["journal"]

    def run(*options: str) -> list[str]:
        start = len(journal.read_text().splitlines())
        launcher = site["launch"](mcp_direct=direct, options=options)
        launcher.expect("Stop:")
        launcher.process.send_signal(signal.SIGINT)
        assert launcher.finish() == 0
        return [line for line in journal.read_text().splitlines()[start:] if "provider" in line
                or "sandbox create ss-conn-" in line]  # fmt: skip

    first = run()
    assert first[0].startswith("openshell provider profile lint")
    created = f"openshell provider create cloudflare-access {SERVER}"
    assert any(line.startswith(created) for line in first)
    assert not any("provider update" in line for line in first)
    refreshed = run("--refresh-provider")
    update = next(i for i, line in enumerate(refreshed) if "openshell provider update" in line)
    create = next(i for i, line in enumerate(refreshed) if "sandbox create ss-conn-" in line)
    assert update < create
    again = run()
    assert not any("provider update" in line or "provider create" in line for line in again)
