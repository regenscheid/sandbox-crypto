# SPDX-License-Identifier: MIT
"""The MCP egress the launcher compiles (D98): the direct path's (``compile_direct``), which
the Kubernetes runtime manager compiles for the agent runtime's sandbox until connector
sandboxes replace it there too, and each project's connector sandbox's
(``compile_connector_egress``, docs/specs/connector-sandboxes.md). On a host the runtime's
sandbox has none: ``up`` gives each connector project a connector sandbox, which holds the
providers (test_connector_sandboxes.py). The OpenShell CLI is a stand-in."""

from __future__ import annotations

import hashlib
import json
import signal
import stat
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from sandbox_science.launcher import direct_mcp, managed_file, orchestrator, parts
from sandbox_science.launcher.config import LauncherError, McpDirectServer, load_config
from sandbox_science.launcher.state import Layout
from sandbox_science.policy.classification import revision_classification
from sandbox_science.policy.openshell import GATEWAY_ROUTES, compile_orchestrator
from sandbox_science.policy.store import Acceptance, FenceClassifications, PolicyStore

ROOT = Path(__file__).parents[3]
SERVER = "crypto-research-mcp"
CREDENTIAL = "CF-Access-Client-Id"
URL = "https://mcp.example.invalid/crypto-research"
"""The example policy's placeholder address for the server."""
DIRECT: dict[str, Any] = {
    "servers": {SERVER: {"credentials": {"CF-Access-Client-Id": "CF_ACCESS_CLIENT_ID"}}},
    "providers": [SERVER],
    "about": {SERVER: "Cryptography research servers"},
}
PROFILE = ROOT / "examples/openshell/profiles/cloudflare-access.yaml"
ID = "test-secret-client-id-direct"
SECRET = "test-secret-client-secret-direct"


def direct_files(tmp_path: Path) -> Path:
    """The site's policy, targets and pool ceiling as a deployment has them (the config
    fixture writes placeholders)."""
    site = tmp_path / "site"
    site.mkdir(exist_ok=True)
    (site / "policy.yaml").write_text((ROOT / "examples/policy.yaml").read_text())
    (site / "targets.yaml").write_text((ROOT / "examples/openshell/targets.yaml").read_text())
    (site / "pool-ceiling.yaml").write_text(
        "apiVersion: sandbox-science/v0alpha1\nkind: PoolCeiling\n"
    )
    return site


@pytest.mark.parametrize(
    ("url", "first"),
    [
        ("https://gateway.example.invalid/v1", "/v1/chat/completions"),
        ("https://gateway.example.invalid/llm/v1/", "/llm/v1/chat/completions"),
        ("https://gateway.example.invalid", "/chat/completions"),
    ],
)
def test_the_runtime_reaches_only_the_gateway_routes_under_its_urls_path(
    url: str, first: str
) -> None:
    target = orchestrator.runtime_target(
        worker="http://127.0.0.1:8100",
        model=url,
        control="http://127.0.0.1:8200",
        python="/opt/sandbox-science/bin/python",
    )
    gateway = compile_orchestrator(target).network_policies["sandbox-science-model-gateway"]
    (endpoint,) = gateway.endpoints
    assert endpoint.access is None
    assert endpoint.rules is not None
    assert endpoint.rules[0].allow.path == first
    assert len(endpoint.rules) == len(GATEWAY_ROUTES)


def direct_egress(config: Any) -> direct_mcp.DirectEgress:
    """The direct path's egress for the config's one connector project, with its
    classification revisions in force from the policy store, as the Kubernetes runtime
    manager compiles it for the runtime's sandbox."""
    environments = config.openshell.environments
    (project,) = config.connector_projects()
    servers = config.mcp_direct.servers
    return direct_mcp.compile_direct(
        policy=config.worker.policy,
        ceiling=environments.ceiling,
        targets=environments.targets,
        project=project,
        servers=servers,
        python=config.orchestrator.python,
        classifications=PolicyStore(environments.policy_store).fence_classifications(
            project, sorted(servers)
        ),
    )


def test_the_direct_path_compiles_its_egress_beside_the_platform_services(
    make_config: Any, tmp_path: Path
) -> None:
    direct_files(tmp_path)
    config = load_config(make_config({"mcp_direct": DIRECT}))
    egress = direct_egress(config)
    target = orchestrator.runtime_target(
        worker="http://127.0.0.1:8100",
        model=config.model.url,
        control="http://127.0.0.1:8202",
        python=orchestrator.configured(config).python,
    )
    policy = yaml.safe_load(
        direct_mcp.merged(compile_orchestrator(target), egress.fragment).to_yaml()
    )
    networks = policy["network_policies"]
    # The platform services, as without the direct path, and one mcp endpoint.
    assert {"sandbox-science-worker-api", "sandbox-science-state-service"} <= networks.keys()
    assert "sandbox-science-mcp-proxy" not in networks
    (endpoint,) = networks[f"mcp-{SERVER}"]["endpoints"]
    assert (endpoint["host"], endpoint["protocol"], endpoint["path"]) == (
        "mcp.example.invalid",
        "mcp",
        "/crypto-research",
    )
    assert endpoint["credential_binding"]["provider"] == SERVER
    assert networks[f"mcp-{SERVER}"]["binaries"] == [{"path": "/opt/sandbox-science/bin/python*"}]
    # The policy middleware decides the server's host, for the project, as the runtime.
    (middleware,) = policy["network_middlewares"].values()
    assert middleware["middleware"] == "sandbox-science-policy"  # the targets file's name
    assert middleware["endpoints"] == {"include": ["mcp.example.invalid"]}
    assert middleware["config"]["mcp"] == {"project": "crypto", "caller": "agent-runtime"}
    # The runtime's client: the policy's URL, the placeholders' variables, and the tools
    # the compiled endpoint admits, from the same endpoint.
    runtime = egress.runtime()
    server = runtime["servers"][SERVER]
    assert runtime["project"] == "crypto"
    assert server["url"] == URL
    assert server["credentials"] == {"CF-Access-Client-Id": "CF_ACCESS_CLIENT_ID"}
    allowed = {
        name
        for rule in endpoint["rules"]
        if rule["allow"]["method"] == "tools/call"
        for name in rule["allow"]["tool"]["any"]
    }
    assert allowed
    assert set(server["tools"]["allow"]) == allowed


def test_on_a_host_the_runtime_has_no_mcp_egress_and_control_has_the_connectors(
    make_config: Any, tmp_path: Path
) -> None:
    """CS-8 and CS-23: the runtime's sandbox reaches its platform services alone, and its
    settings name no MCP client; control's run service sends each project's calls to its
    connector, whose registration the connector owner writes, the servers and the connector
    projects being the managed records' (MC-26); and control has the operator's approval
    commands of this host (MC-16)."""
    direct_files(tmp_path)
    config = load_config(make_config({"mcp_direct": DIRECT}))
    layout = parts.prepare(config)
    directory, upload = orchestrator.prepare(config, layout)
    policy = yaml.safe_load((directory / "policy.yaml").read_text())
    assert "network_middlewares" not in policy
    assert not any(name.startswith("mcp-") for name in policy["network_policies"])
    assert "mcp" not in json.loads((upload / "runtime.json").read_text())
    host = json.loads((directory / "control.json").read_text())
    assert "direct" not in host
    assert "proxy" not in host
    assert host["connectors"] == {
        "listen": "127.0.0.1:8203",
        "directory": str(layout.root / "connectors"),
        "max": 8,
    }
    assert host["check_token_sha256_file"].endswith("workspace-check.sha256")
    commands = host["approval_commands"]
    assert (
        f"policy add --settings {layout.worker_settings} --project {{project}}"
        in (commands["policy"])
    )
    assert set(commands) == {"policy", "ceiling", "max", "provider"}
    assert "[mcp_direct] providers" in commands["provider"]


def test_on_a_host_the_launcher_holds_the_registrars_key_and_control_its_public_half(
    make_config: Any, tmp_path: Path
) -> None:
    """MC-19: on a host the launcher makes the registrar's key pair once, mode 600 in a
    directory of mode 700 under its state directory, and gives control its public half;
    a later ``up`` keeps it, so that nothing pending under it fails."""
    from sandbox_science.contracts import sealing

    direct_files(tmp_path)
    config = load_config(make_config({"mcp_direct": DIRECT}))
    layout = parts.prepare(config)
    directory, _ = orchestrator.prepare(config, layout)
    key_file = orchestrator.sealing_key_file(layout)
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(key_file.parent.stat().st_mode) == 0o700
    private = sealing.RegistrarKey.model_validate_json(key_file.read_text())
    assert private.deployment.startswith("host-")
    host = json.loads((directory / "control.json").read_text())
    assert host["sealing"] == sealing.public(private).model_dump(mode="json")
    assert "PRIVATE KEY" not in (directory / "control.json").read_text()
    directory, _ = orchestrator.prepare(config, layout)
    assert json.loads((directory / "control.json").read_text())["sealing"] == host["sealing"]


def test_control_is_told_each_projects_own_servers(make_config: Any, tmp_path: Path) -> None:
    """Re-check of C4, item 3, as MC-26 moves it: the file ``launcher`` makes records that
    give each connector project its own servers, as the deployment's config names them for
    it (a server's ``projects``), which its runs are offered, waiting, while its connector is
    not registered (CS-34): never one the config keeps for another project."""
    direct_files(tmp_path)
    two = [
        {"id": "crypto", "profile": "minimal", "sessions": ["main"]},
        {"id": "lattice", "profile": "minimal", "sessions": ["main"]},
    ]
    servers = {**DIRECT["servers"], "papers": {"projects": ["lattice"]}}
    spec = {**DIRECT, "projects": ["crypto", "lattice"], "servers": servers}
    config = load_config(make_config({"mcp_direct": spec, "projects": two}))
    projects = tomllib.loads(managed_file.host_document(config))["projects"]
    assert {project: entry["servers"] for project, entry in projects.items()} == {
        "crypto": [SERVER],
        "lattice": [SERVER, "papers"],
    }


def test_without_the_direct_path_nothing_of_it_is_compiled(
    make_config: Any, tmp_path: Path
) -> None:
    config = load_config(make_config())
    directory, upload = orchestrator.prepare(config, parts.prepare(config))
    policy = yaml.safe_load((directory / "policy.yaml").read_text())
    assert "network_middlewares" not in policy
    assert not any(name.startswith("mcp-") for name in policy["network_policies"])
    assert "mcp" not in json.loads((upload / "runtime.json").read_text())
    host = json.loads((directory / "control.json").read_text())
    assert "direct" not in host
    assert "connectors" not in host


@pytest.mark.parametrize(
    ("servers", "message"),
    [
        ({"papers": {}}, "is not one of the project policy's MCP servers"),
        ({SERVER: {"url": "https://elsewhere.example/mcp"}}, "differs from the project policy"),
    ],
)
def test_a_server_the_policy_does_not_declare_so_is_refused(
    make_config: Any, tmp_path: Path, servers: dict[str, Any], message: str
) -> None:
    direct_files(tmp_path)
    config = load_config(make_config({"mcp_direct": {"servers": servers}}))
    with pytest.raises(LauncherError) as error:
        direct_egress(config)
    assert message in str(error.value)


def test_a_server_the_ceiling_rules_out_is_refused(make_config: Any, tmp_path: Path) -> None:
    site = direct_files(tmp_path)
    (site / "pool-ceiling.yaml").write_text(
        "apiVersion: sandbox-science/v0alpha1\nkind: PoolCeiling\nmcp_servers: [other-server]\n"
    )
    config = load_config(make_config({"mcp_direct": DIRECT}))
    with pytest.raises(LauncherError) as error:
        direct_egress(config)
    assert f"mcp_direct.servers.{SERVER}: not compiled" in str(error.value)


READ_TOOL = "attack-catalog-mcp_search_attacks"
NEW_TOOL = "attack-catalog-mcp_brand_new"


def admitted(egress: direct_mcp.DirectEgress) -> tuple[set[str], set[str]]:
    """The tools the compiled endpoint allows and denies by name, and the client's."""
    policy = yaml.safe_load(egress.fragment.to_yaml())
    (endpoint,) = policy["network_policies"][f"mcp-{SERVER}"]["endpoints"]
    allowed = {
        name
        for rule in endpoint["rules"]
        if rule["allow"]["method"] == "tools/call"
        for name in rule["allow"]["tool"]["any"]
    }
    client = egress.runtime()["servers"][SERVER]
    assert set(client["tools"]["allow"]) == allowed  # the client's, from the same endpoint
    return allowed, set(client["tools"]["deny"])


def accept_revision(tmp_path: Path, tools: dict[str, str]) -> str:
    """A revision the user accepted for the project, in the store the worker and the
    middleware share (``[openshell.environments] policy_store``)."""
    entries = "".join(
        f'  {name}:\n    class: {effect}\n    reason: "Reviewed."\n'
        for name, effect in tools.items()
    )
    data = (
        "apiVersion: sandbox-science/v0alpha1\nkind: ToolClassification\n"
        f"server: {SERVER}\ntools:\n{entries}"
    ).encode()
    found = PolicyStore(tmp_path / "site" / "policy-store").accept_classification(
        "crypto", SERVER, data, Acceptance("user", datetime.now(UTC), "reviewed")
    )
    assert found.revision is not None
    return found.revision


def test_the_fence_follows_the_projects_revision_at_each_compile(
    make_config: Any, tmp_path: Path
) -> None:
    direct_files(tmp_path)
    config = load_config(make_config({"mcp_direct": DIRECT}))
    # No revision: the checked-in classification.
    first = direct_egress(config)
    before, _ = admitted(first)
    assert READ_TOOL in before
    assert NEW_TOOL not in before
    assert first.fence_notes() == [
        f"{SERVER}'s tools are admitted by the checked-in classification, without warnings"
    ]
    # A revision accepted while a sandbox runs reaches its fence at the next compile.
    hex_ = accept_revision(tmp_path, {READ_TOOL: "browse", NEW_TOOL: "read"})
    egress = direct_egress(config)
    after, _ = admitted(egress)
    assert NEW_TOOL in after  # widened
    assert READ_TOOL not in after  # narrowed: browse is denied while automation is off
    assert f"accepted classification revision {hex_[:12]}" in " ".join(egress.fence_notes())
    assert egress.revisions == {SERVER: hex_}


@pytest.mark.parametrize("binding", ["not json", '{"revision": "' + "c" * 64 + '"}'])
def test_an_unreadable_binding_leaves_the_fence_on_the_checked_in_file(
    make_config: Any, tmp_path: Path, binding: str
) -> None:
    direct_files(tmp_path)
    config = load_config(make_config({"mcp_direct": DIRECT}))
    catalog = admitted(direct_egress(config))
    accept_revision(tmp_path, {READ_TOOL: "read", NEW_TOOL: "read"})
    current = tmp_path / "site/policy-store/classifications/crypto" / SERVER / "current.json"
    current.write_text(binding)
    egress = direct_egress(config)
    assert admitted(egress) == catalog
    out = " ".join([*egress.warnings(), *egress.fence_notes()])
    assert "classification binding cannot be read" in out
    assert f"{SERVER}'s tools are admitted by the checked-in classification, with a warning" in out
    assert "the policy middleware refuses the server's calls" in out


def many_tools() -> dict[str, str]:
    """A revision that loads but does not compile into a fence: more tools than a tool
    admission may name."""
    return {f"attack-catalog-mcp_t{i}": "read" for i in range(5000)}


def test_a_revision_that_does_not_compile_leaves_the_fence_on_the_checked_in_file(
    make_config: Any, tmp_path: Path
) -> None:
    direct_files(tmp_path)
    config = load_config(make_config({"mcp_direct": DIRECT}))
    catalog = admitted(direct_egress(config))
    accept_revision(tmp_path, many_tools())
    # No compile fails: the server's fence takes the checked-in file.
    egress = direct_egress(config)
    assert admitted(egress) == catalog
    out = " ".join(egress.warnings())
    assert "does not compile into the fence" in out
    assert "the policy middleware decides each call by the revision" in out
    assert egress.revisions == {}


@pytest.mark.parametrize(
    ("found", "said", "unsaid"),
    [
        (FenceClassifications({}, {SERVER: "not JSON"}), "refuses the server's calls", "decides"),
        (
            FenceClassifications({}, {}, {SERVER: "the worker did not answer"}),
            "decides each call by the classification in force",
            "refuses",
        ),
    ],
)
def test_a_fallback_warning_says_what_the_middleware_does(
    tmp_path: Path, found: FenceClassifications, said: str, unsaid: str
) -> None:
    site = direct_files(tmp_path)
    egress = direct_mcp.compile_direct(
        policy=site / "policy.yaml",
        ceiling=site / "pool-ceiling.yaml",
        targets=site / "targets.yaml",
        project="crypto",
        servers={SERVER: McpDirectServer()},
        python="/opt/sandbox-science/bin/python",
        classifications=found,
    )
    (warning,) = [w for w in egress.warnings() if ".classification:" in w]
    assert said in warning
    assert unsaid not in warning


@pytest.mark.slow
def test_up_registers_the_provider_and_attaches_it_to_the_connector_alone(
    site: dict[str, Any], fake_openshell: Path, tmp_path: Path
) -> None:
    direct_files(tmp_path)
    state = tmp_path / "openshell.json"
    state.write_text(json.dumps({"providers": [], "sandboxes": {}}))
    owners = tmp_path / "cloudflare.env"
    owners.write_text(f"CF_ACCESS_CLIENT_ID={ID}\nCF_ACCESS_CLIENT_SECRET={SECRET}\n")
    owners.chmod(0o600)
    launcher = site["launch"](
        mcp_direct={
            **DIRECT,
            "provider_env_file": str(owners),
            "provider_profile": str(PROFILE),
        }
    )
    launcher.expect("Stop:")
    steps = site["journal"].read_text().splitlines()
    # The provider is registered from the owner's file before anything starts.
    assert steps[:3] == [
        "openshell provider profile lint cloudflare-access.yaml",
        "openshell provider profile import cloudflare-access.yaml",
        f"openshell provider create cloudflare-access {SERVER} "
        "CF_ACCESS_CLIENT_ID CF_ACCESS_CLIENT_SECRET",
    ]
    made = json.loads(state.read_text())["sandboxes"]
    (name,) = [name for name in made if name.startswith("ss-conn-")]
    (runtime,) = [made[found] for found in made if found.startswith("ss-orch-")]
    connector = made[name]
    # Attached to the project's connector sandbox, whose policy has the server's endpoint,
    # and not to the runtime's (CS-6, CS-8).
    assert connector["providers"] == [SERVER]
    assert "providers" not in runtime
    # Labelled with its project, which the worker reads before a scoped client binds it.
    assert connector["labels"] == {"sandbox-science.io/project": "crypto"}
    assert "labels" not in runtime
    assert f"mcp-{SERVER}" in yaml.safe_load(connector["policy"])["network_policies"]
    assert any(f"sandbox create {name}" in step and f"provider {SERVER}" in step for step in steps)
    # Bound once Ready to the revision its fence was compiled from: the policy granted.
    bindings = site["journal"].with_name("journal.bindings").read_text().splitlines()
    granted = hashlib.sha256((tmp_path / "site" / "policy.yaml").read_bytes()).hexdigest()
    assert bindings == [f"bind crypto {connector['id']} sha256:{granted}"]
    uploaded = json.loads((tmp_path / "uploads" / name / "connector.json").read_text())
    assert uploaded["servers"][SERVER]["tools"]["allow"]
    launcher.process.send_signal(signal.SIGINT)
    assert launcher.finish() == 0
    assert ID not in launcher.output
    assert SECRET not in launcher.output
    layout = Layout(load_config(launcher.config).state_dir)
    for path in layout.root.rglob("*"):
        if path.is_file():
            assert SECRET.encode() not in path.read_bytes(), path


@pytest.mark.slow
def test_up_refuses_a_missing_provider_of_the_direct_path(
    site: dict[str, Any], tmp_path: Path
) -> None:
    direct_files(tmp_path)
    (tmp_path / "openshell.json").write_text(json.dumps({"providers": [], "sandboxes": {}}))
    launcher = site["launch"](mcp_direct=DIRECT)
    assert launcher.finish() == 1
    assert f"the OpenShell provider {SERVER} does not exist" in launcher.output
    assert site["journal"].read_text() == ""


LATTICE = """apiVersion: sandbox-science/v0alpha1
kind: ProjectPolicy
metadata: {name: lattice}
mcp:
  servers:
    papers:
      url: https://papers.example.invalid/mcp
      revision: "2025-11-25"
      auth: {mode: none}
      tools: {allow: ["papers_*"]}
    closed:
      url: https://closed.example.invalid/mcp
      revision: "2025-11-25"
      auth: {mode: none}
      tools: {deny: ["**"]}
"""
"""A second project's policy: one server of its own, one whose rules admit no tool, and
none of the first project's."""


def connector_egress(
    site: Path,
    project: str,
    policy: str | None = None,
    servers: dict[str, McpDirectServer] | None = None,
) -> direct_mcp.DirectEgress:
    from sandbox_science.policy import parse_policy

    text = policy if policy is not None else (ROOT / "examples/policy.yaml").read_text()
    return direct_mcp.compile_connector_egress(
        policy=parse_policy(text),
        ceiling=site / "pool-ceiling.yaml",
        targets=site / "targets.yaml",
        project=project,
        servers=servers or {SERVER: McpDirectServer.model_validate(DIRECT["servers"][SERVER])},
        python="/opt/sandbox-science/bin/python",
    )


def test_each_projects_connector_egress_is_compiled_from_its_own_policy(tmp_path: Path) -> None:
    """Connector sandboxes, CS-4 and CS-22: one project's egress carries its servers, its
    revision and its project in the middleware's config, and the providers its endpoints
    bind; a server another project's policy lacks is left out of that project's alone."""
    from sandbox_science.policy import parse_policy

    site = direct_files(tmp_path)
    servers = {
        SERVER: McpDirectServer.model_validate(DIRECT["servers"][SERVER]),
        "papers": McpDirectServer(),
        "closed": McpDirectServer(),
    }
    crypto = connector_egress(site, "crypto", servers={SERVER: servers[SERVER]})
    lattice = connector_egress(site, "lattice", LATTICE, servers)
    assert (sorted(crypto.servers), crypto.providers) == ([SERVER], (SERVER,))
    assert (sorted(lattice.servers), lattice.providers) == (["papers"], ())
    for egress, project, policy in (
        (crypto, "crypto", parse_policy((ROOT / "examples/policy.yaml").read_text())),
        (lattice, "lattice", parse_policy(LATTICE)),
    ):
        middlewares = egress.fragment.network_middlewares
        assert middlewares is not None
        (entry,) = middlewares.values()
        assert entry.config == {
            "policy": {"name": policy.policy.metadata.name, "digest": policy.digest},
            "mcp": {"project": project, "caller": "agent-runtime"},
        }
    assert lattice.fragment.network_middlewares is not None
    (entry,) = lattice.fragment.network_middlewares.values()
    assert entry.endpoints.include == ("papers.example.invalid",)
    assert list(lattice.fragment.network_policies) == ["mcp-papers"]
    warned = {f.subject: f.message for f in lattice.findings if f.severity.value == "warning"}
    assert "its policy does not declare the server" in warned[f"mcp.servers.{SERVER}"]
    assert "its policy admits none of its tools" in warned["mcp.servers.closed"]
    assert "left out of project lattice's connectors" in warned["mcp.servers.closed"]


BOUNDED = """apiVersion: sandbox-science/v0alpha1
kind: ProjectPolicy
metadata: {name: lattice}
mcp:
  servers:
    papers:
      url: https://papers.example.invalid/mcp
      revision: "2025-11-25"
      auth: {mode: none}
      tools: {allow: ["papers_*"]}
    blocked:
      url: https://blocked.example.invalid/mcp
      revision: "2025-11-25"
      auth: {mode: none}
      tools: {allow: ["*"]}
    inside:
      url: https://169.254.169.254/mcp
      revision: "2025-11-25"
      auth: {mode: none}
      tools: {allow: ["*"]}
    closed:
      url: https://closed.example.invalid/mcp
      revision: "2025-11-25"
      auth: {mode: none}
      tools: {deny: ["**"]}
"""
"""A policy whose servers the floor, the pool ceiling and its own rules each leave out."""


def test_each_server_a_connector_leaves_out_has_its_reason(tmp_path: Path) -> None:
    """F7 and MC-15, at the compile: a server the pool ceiling's ``mcp_servers`` omits is
    ``awaiting_ceiling``, one on the floor (a metadata address) ``refused_floor``, and
    nothing is compiled for either; one the policy does not declare, or whose headers it
    binds to a provider that is not the server's, ``awaiting_policy``; one whose rules
    admit no tool ``not_in_policy``. Only the one left is served."""
    site = direct_files(tmp_path)
    (site / "pool-ceiling.yaml").write_text(
        "apiVersion: sandbox-science/v0alpha1\nkind: PoolCeiling\n"
        "mcp_servers: [papers, inside, closed]\n"
    )
    named = ("papers", "blocked", "inside", "closed")
    servers = {name: McpDirectServer() for name in named}
    servers[SERVER] = McpDirectServer.model_validate(DIRECT["servers"][SERVER])
    egress = connector_egress(site, "lattice", BOUNDED, servers)
    assert sorted(egress.servers) == ["papers"]
    assert list(egress.fragment.network_policies) == ["mcp-papers"]
    assert egress.left_out == {
        "blocked": "awaiting_ceiling",
        "inside": "refused_floor",
        "closed": "not_in_policy",
        SERVER: "awaiting_policy",
    }
    # The example policy binds the server's headers to its own provider: a server whose
    # record names another waits for a policy that binds it (MC-13).
    from sandbox_science.policy import parse_policy

    crypto = direct_mcp.compile_connector_egress(
        policy=parse_policy((ROOT / "examples/policy.yaml").read_text()),
        ceiling=site / "pool-ceiling.yaml",
        targets=site / "targets.yaml",
        project="crypto",
        servers={SERVER: servers[SERVER]},
        python="/opt/sandbox-science/bin/python",
        providers={SERVER: {f"ss-mcp-{SERVER}"}},
    )
    (site / "pool-ceiling.yaml").write_text(
        "apiVersion: sandbox-science/v0alpha1\nkind: PoolCeiling\n"
    )
    assert (crypto.servers, crypto.providers) == ({}, ())
    assert crypto.left_out == {SERVER: "awaiting_ceiling"}
    bound = direct_mcp.compile_connector_egress(
        policy=parse_policy((ROOT / "examples/policy.yaml").read_text()),
        ceiling=site / "pool-ceiling.yaml",
        targets=site / "targets.yaml",
        project="crypto",
        servers={SERVER: servers[SERVER]},
        python="/opt/sandbox-science/bin/python",
        providers={SERVER: {f"ss-mcp-{SERVER}"}},
    )
    assert (bound.servers, bound.providers, bound.left_out) == ({}, (), {SERVER: "awaiting_policy"})
    assert any("binds the provider" in f.message for f in bound.findings)
    served = direct_mcp.compile_connector_egress(
        policy=parse_policy((ROOT / "examples/policy.yaml").read_text()),
        ceiling=site / "pool-ceiling.yaml",
        targets=site / "targets.yaml",
        project="crypto",
        servers={SERVER: servers[SERVER]},
        python="/opt/sandbox-science/bin/python",
        providers={SERVER: {f"ss-mcp-{SERVER}", SERVER}},
    )
    assert (list(served.servers), served.providers, served.left_out) == ([SERVER], (SERVER,), {})
    # A record whose headers the policy does not name, or with another key, is not served:
    # the policy's ``auth`` names them (MC-13).
    for headers in ({"X-Other": "CF_ACCESS_CLIENT_ID"}, {CREDENTIAL: "CF_ACCESS_CLIENT_SECRET"}):
        moved = direct_mcp.compile_connector_egress(
            policy=parse_policy((ROOT / "examples/policy.yaml").read_text()),
            ceiling=site / "pool-ceiling.yaml",
            targets=site / "targets.yaml",
            project="crypto",
            servers={SERVER: McpDirectServer(credentials=headers)},
            python="/opt/sandbox-science/bin/python",
            providers={SERVER: {SERVER}},
        )
        assert (moved.servers, moved.left_out) == ({}, {SERVER: "awaiting_policy"}), headers


ACCEPTED = """apiVersion: sandbox-science/v0alpha1
kind: ProjectPolicy
metadata: {name: lattice}
mcp:
  servers:
    papers:
      url: https://papers.example.invalid/mcp
      revision: "2025-11-25"
      auth: {mode: none}
      classification: accepted
      tools: {allow: ["*"]}
    closed:
      url: https://closed.example.invalid/mcp
      revision: "2025-11-25"
      auth: {mode: none}
      tools: {deny: ["**"]}
"""
"""A policy that approved papers, added through the managed records with no checked-in
classification (MC-32), and closed, whose rules admit no tool."""


def test_a_server_awaiting_its_classification_is_held_for_listings_only(tmp_path: Path) -> None:
    """MC-31 at the compile: a server its policy classifies ``accepted``, with no revision
    of the project's in force, is kept, its endpoint admitting the listing methods and no
    tool, whatever its tool rules say, so that its connector lists it; it is
    ``awaiting_classification`` beside, where a server whose rules admit no tool is still
    left out, ``not_in_policy``. Once a revision is in force it is served with the tools
    the revision admits, and the reason goes."""
    from sandbox_science.policy import parse_policy

    site = direct_files(tmp_path)
    servers = {"papers": McpDirectServer(), "closed": McpDirectServer()}

    def compiled(revisions: dict[str, str]) -> direct_mcp.DirectEgress:
        found = FenceClassifications(
            {
                name: revision_classification(text.encode(), name)
                for name, text in revisions.items()
            },
            {},
        )
        return direct_mcp.compile_connector_egress(
            policy=parse_policy(ACCEPTED),
            ceiling=site / "pool-ceiling.yaml",
            targets=site / "targets.yaml",
            project="lattice",
            servers=servers,
            python="/opt/sandbox-science/bin/python",
            classifications=found,
        )

    awaiting = compiled({})
    assert list(awaiting.servers) == ["papers"]
    assert awaiting.left_out == {"papers": "awaiting_classification", "closed": "not_in_policy"}
    assert awaiting.servers["papers"]["tools"] == {"allow": [], "deny": []}
    assert awaiting.servers["papers"]["listed"] is True  # its client makes no run's request
    assert list(awaiting.fragment.network_policies) == ["mcp-papers"]
    assert "awaits the project's accepted classification" in " ".join(awaiting.fence_notes())
    revision = (
        "apiVersion: sandbox-science/v0alpha1\nkind: ToolClassification\nserver: papers\n"
        'tools:\n  papers_search:\n    class: read\n    reason: "Reviewed."\n'
    )
    served = compiled({"papers": revision})
    assert served.left_out == {"closed": "not_in_policy"}
    assert "listed" not in served.servers["papers"]
    assert served.servers["papers"]["tools"]["allow"] == ["**"]  # its rules, once classified
    assert served.revisions["papers"] == hashlib.sha256(revision.encode()).hexdigest()


KEYED = """apiVersion: sandbox-science/v0alpha1
kind: ProjectPolicy
metadata: {name: lattice}
mcp:
  servers:
    keys:
      url: https://keys.example.invalid/mcp
      revision: "2025-11-25"
      auth: {mode: bearer, provider: shared-access%s}
      tools: {allow: ["*"]}
"""
"""A policy with a bearer server whose provider is a shared one: ``%s`` adds its header and
key, or not."""


def keyed(site: Path, policy: str, credentials: dict[str, str]) -> direct_mcp.DirectEgress:
    from sandbox_science.policy import parse_policy

    return direct_mcp.compile_connector_egress(
        policy=parse_policy(policy),
        ceiling=site / "pool-ceiling.yaml",
        targets=site / "targets.yaml",
        project="lattice",
        servers={"keys": McpDirectServer(credentials=credentials)},
        python="/opt/sandbox-science/bin/python",
        providers={"keys": {"shared-access"}},
        attachable=("shared-access",),
    )


def test_a_bearer_server_sends_only_the_header_and_key_its_policy_names(tmp_path: Path) -> None:
    """Review of M2, finding 1 (MC-13, MC-21): a bearer policy names the header the token
    goes in and the provider's key that holds it; a managed server's record that sends any
    other header or key, such as another server's secret from the shared provider, is left
    out, ``awaiting_policy``; one whose policy names no key approves no record's."""
    site = direct_files(tmp_path)
    named = KEYED % ", header: X-Api-Key, key: API_TOKEN"
    served = keyed(site, named, {"x-api-key": "API_TOKEN"})
    assert (list(served.servers), served.left_out) == (["keys"], {})
    for credentials in (
        {"Cookie": "CF_ACCESS_CLIENT_SECRET"},
        {"X-Api-Key": "CF_ACCESS_CLIENT_SECRET"},
        {"Authorization": "API_TOKEN"},
        {"X-Api-Key": "API_TOKEN", "Cookie": "API_TOKEN"},
    ):
        moved = keyed(site, named, credentials)
        assert (moved.servers, moved.left_out) == ({}, {"keys": "awaiting_policy"}), credentials
    # A bearer policy of before, which names no key, approves no record's credential.
    unnamed = keyed(site, KEYED % "", {"Authorization": "TOKEN"})
    assert (unnamed.servers, unnamed.left_out) == ({}, {"keys": "awaiting_policy"})
    assert any("credential headers and keys" in f.message for f in unnamed.findings)


def test_a_server_whose_provider_its_owner_does_not_attach_is_left_out(tmp_path: Path) -> None:
    """Review of M2, L4 and its re-check's L-c: the operator's providers gate what either
    owner attaches; a server whose policy binds its own provider, which the operator's list
    lacks, is left out, ``provider_not_attached``, never shown served without its
    provider."""
    from sandbox_science.policy import parse_policy

    site = direct_files(tmp_path)
    found = direct_mcp.compile_connector_egress(
        policy=parse_policy((ROOT / "examples/policy.yaml").read_text()),
        ceiling=site / "pool-ceiling.yaml",
        targets=site / "targets.yaml",
        project="crypto",
        servers={SERVER: McpDirectServer.model_validate(DIRECT["servers"][SERVER])},
        python="/opt/sandbox-science/bin/python",
        providers={SERVER: {SERVER}},
        attachable=("another-provider",),
    )
    assert (found.servers, found.providers, found.left_out) == (
        {},
        (),
        {SERVER: "provider_not_attached"},
    )


def test_a_connector_leaves_out_what_its_project_cannot_have_instead_of_refusing(
    tmp_path: Path,
) -> None:
    """Where the runtime's compile refuses the start, a connector's leaves the server out
    for its project, and with none left it serves nothing: its project gets no connector."""
    site = direct_files(tmp_path)
    elsewhere = McpDirectServer.model_validate(
        {**DIRECT["servers"][SERVER], "url": "https://other.example.invalid/mcp"}
    )
    moved = connector_egress(site, "crypto", servers={SERVER: elsewhere})
    assert moved.servers == {}
    assert moved.fragment.network_policies == {}
    assert moved.fragment.network_middlewares is None
    assert any("at another URL" in f.message for f in moved.findings)
    (site / "pool-ceiling.yaml").write_text(
        "apiVersion: sandbox-science/v0alpha1\nkind: PoolCeiling\nmcp_servers: [other-server]\n"
    )
    ruled_out = connector_egress(site, "crypto")
    assert (ruled_out.servers, ruled_out.providers) == ({}, ())
    assert any(
        f.subject == f"mcp.servers.{SERVER}" and "left out of project crypto's" in f.message
        for f in ruled_out.findings
    )
    # The runtime's own compile still refuses what a connector leaves out.
    with pytest.raises(LauncherError, match="not compiled"):
        direct_mcp.compile_direct(
            policy=site / "policy.yaml",
            ceiling=site / "pool-ceiling.yaml",
            targets=site / "targets.yaml",
            project="crypto",
            servers={SERVER: McpDirectServer.model_validate(DIRECT["servers"][SERVER])},
            python="/opt/sandbox-science/bin/python",
        )


TWO_PROVIDERS = """apiVersion: sandbox-science/v0alpha1
kind: ProjectPolicy
metadata: {name: lattice}
mcp:
  servers:
    keys:
      url: https://keys.example.invalid/mcp
      revision: "2025-11-25"
      auth:
        mode: headers
        headers:
%s
      tools: {allow: ["*"]}
"""


def headed(site: Path, headers: str, credentials: dict[str, str]) -> direct_mcp.DirectEgress:
    from sandbox_science.policy import parse_policy

    return direct_mcp.compile_connector_egress(
        policy=parse_policy(TWO_PROVIDERS % headers),
        ceiling=site / "pool-ceiling.yaml",
        targets=site / "targets.yaml",
        project="lattice",
        servers={"keys": McpDirectServer(credentials=credentials)},
        python="/opt/sandbox-science/bin/python",
        providers={"keys": {"first", "second"}},
        attachable=("first", "second"),
    )


def test_a_server_whose_policy_binds_no_one_provider_is_not_shown_served(
    tmp_path: Path,
) -> None:
    """Re-check of M2, L-d: a headers policy naming two providers binds neither, so no
    credential reaches the server's calls: it is left out, ``awaiting_policy``, never
    served while every call fails."""
    site = direct_files(tmp_path)
    two = '          X-Id: "${provider:first.ID}"\n          X-Secret: "${provider:second.SECRET}"'
    found = headed(site, two, {"X-Id": "ID", "X-Secret": "SECRET"})
    assert (found.servers, found.left_out) == ({}, {"keys": "awaiting_policy"})
    assert any("binds no one provider" in f.message for f in found.findings)
    one = '          X-Id: "${provider:first.ID}"'
    assert list(headed(site, one, {"X-Id": "ID"}).servers) == ["keys"]


def test_a_header_is_compared_with_the_one_its_policy_names_never_folded(
    tmp_path: Path,
) -> None:
    """Re-check of M2, L-b: a policy that names a header twice in two cases names neither
    for certain, so a record's header is checked against each alike and not served."""
    site = direct_files(tmp_path)
    twice = '          x-id: "${provider:first.OTHER}"\n          X-Id: "${provider:first.ID}"'
    found = headed(site, twice, {"X-Id": "ID"})
    assert (found.servers, found.left_out) == ({}, {"keys": "awaiting_policy"})


def test_an_owner_attaches_the_registrars_provider_of_each_server_and_no_other(
    tmp_path: Path,
) -> None:
    """MC-20 and the owners' gate: beside the operator's providers, an owner attaches the
    registrar's ``ss-mcp-<name>`` of each server the records give the project that adopts
    none, its own and no other server's; without it the server is
    ``provider_not_attached``. A bearer server's scheme reaches its connector (MC-24)."""
    from sandbox_science.contracts.managed_connectors import ConnectorServer, ManagedConnectors
    from sandbox_science.launcher.connectors import attachable, managed_servers

    managed = ManagedConnectors(
        revision=1,
        servers={
            "keys": ConnectorServer(headers={"X-Api-Key": "API_TOKEN"}, scheme="Token"),
            "adopted": ConnectorServer(provider="shared-access"),
        },
        projects={"lattice": ("keys", "adopted")},
    )
    assert attachable(managed, "lattice", ("operators",)) == ("operators", "ss-mcp-keys")
    assert attachable(managed, "crypto", ("operators",)) == ("operators",)
    servers, providers = managed_servers(managed, "lattice", ())
    site = direct_files(tmp_path)

    def compiled(bound: str, gate: tuple[str, ...]) -> direct_mcp.DirectEgress:
        from sandbox_science.policy import parse_policy

        policy = KEYED.replace("shared-access", bound) % ", header: X-Api-Key, key: API_TOKEN"
        return direct_mcp.compile_connector_egress(
            policy=parse_policy(policy),
            ceiling=site / "pool-ceiling.yaml",
            targets=site / "targets.yaml",
            project="lattice",
            servers={"keys": servers["keys"]},
            python="/opt/sandbox-science/bin/python",
            providers={"keys": providers["keys"]},
            attachable=gate,
        )

    served = compiled("ss-mcp-keys", attachable(managed, "lattice", ()))
    assert (list(served.servers), served.providers) == (["keys"], ("ss-mcp-keys",))
    assert served.servers["keys"]["scheme"] == "Token"
    unattached = compiled("ss-mcp-keys", ())
    assert unattached.left_out == {"keys": "provider_not_attached"}
    another = compiled("ss-mcp-adopted", ("ss-mcp-adopted", *attachable(managed, "lattice", ())))
    assert another.left_out == {"keys": "awaiting_policy"}


OAUTH = """apiVersion: sandbox-science/v0alpha1
kind: ProjectPolicy
metadata: {name: lattice}
mcp:
  servers:
    keys:
      url: https://keys.example.invalid/mcp
      revision: "2025-11-25"
      auth: {mode: oauth, registration: dcr, refresh: gateway, provider: ss-mcp-keys}
      tools: {allow: ["*"]}
"""


def test_an_oauth_entry_approves_the_access_token_in_authorization_alone(tmp_path: Path) -> None:
    """MC-16, MC-56: a connected oauth server's record sends its provider's access token as
    a bearer token in ``Authorization``; its policy entry, ``mode: oauth`` with the server's
    own provider, approves that and nothing else."""
    from sandbox_science.policy import parse_policy

    site = direct_files(tmp_path)

    def compiled(credentials: dict[str, str]) -> direct_mcp.DirectEgress:
        return direct_mcp.compile_connector_egress(
            policy=parse_policy(OAUTH),
            ceiling=site / "pool-ceiling.yaml",
            targets=site / "targets.yaml",
            project="lattice",
            servers={"keys": McpDirectServer(credentials=credentials, scheme="Bearer")},
            python="/opt/sandbox-science/bin/python",
            providers={"keys": {"ss-mcp-keys"}},
            attachable=("ss-mcp-keys",),
        )

    served = compiled({"Authorization": "OAUTH_ACCESS_TOKEN"})
    assert (list(served.servers), served.left_out, served.providers) == (
        ["keys"], {}, ("ss-mcp-keys",),
    )  # fmt: skip
    assert served.servers["keys"]["scheme"] == "Bearer"
    for credentials in ({"Authorization": "OTHER_KEY"}, {"X-Token": "OAUTH_ACCESS_TOKEN"}):
        moved = compiled(credentials)
        assert (moved.servers, moved.left_out) == ({}, {"keys": "awaiting_policy"}), credentials


def test_a_project_whose_policy_names_its_scopes_is_given_no_connection_holding_more(
    tmp_path: Path,
) -> None:
    """MC-58, review M4: one connection serves every project given the server (MC-51); a
    project whose policy's oauth entry names the scopes it may have is not given one whose
    grant holds a scope beyond them, and is told which; one that names none is given it."""
    from sandbox_science.policy import parse_policy

    site = direct_files(tmp_path)
    bounded = OAUTH.replace("provider: ss-mcp-keys}", "provider: ss-mcp-keys, scopes: [keys:read]}")

    def compiled(policy: str, scopes: tuple[str, ...]) -> direct_mcp.DirectEgress:
        server = McpDirectServer(
            credentials={"Authorization": "OAUTH_ACCESS_TOKEN"}, scheme="Bearer"
        )
        return direct_mcp.compile_connector_egress(
            policy=parse_policy(policy),
            ceiling=site / "pool-ceiling.yaml",
            targets=site / "targets.yaml",
            project="lattice",
            servers={"keys": server},
            python="/opt/sandbox-science/bin/python",
            providers={"keys": {"ss-mcp-keys"}},
            attachable=("ss-mcp-keys",),
            granted={"keys": scopes},
        )

    assert list(compiled(bounded, ("keys:read",)).servers) == ["keys"]
    beyond = compiled(bounded, ("keys:read", "keys:admin"))
    assert (beyond.servers, beyond.left_out) == ({}, {"keys": "awaiting_policy"})
    assert any("keys:admin" in warning for warning in beyond.warnings())
    assert list(compiled(OAUTH, ("keys:read", "keys:admin")).servers) == ["keys"]
    # Review note 5: a grant whose scopes are not known may hold any, so a policy that
    # names the scopes approves none of it; one that names none takes it.
    unknown = compiled(bounded, ())
    assert (unknown.servers, unknown.left_out) == ({}, {"keys": "awaiting_policy"})
    assert any("not known" in warning for warning in unknown.warnings())
    assert list(compiled(OAUTH, ()).servers) == ["keys"]
