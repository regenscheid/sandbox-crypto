# SPDX-License-Identifier: MIT
"""``sandbox-science-kubernetes site``: every Secret's contents, consistent with each
other and with the bundle, each settings file loaded through its service's own model."""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import re
import stat
import tomllib
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from cryptography.x509.oid import NameOID

from sandbox_science.contracts.openshell_version import OPENSHELL_VERSION
from sandbox_science.launcher import kubernetes_site, toml
from sandbox_science.launcher.kubernetes_bundle import render
from sandbox_science.launcher.kubernetes_cli import main
from sandbox_science.launcher.kubernetes_config import (
    CACHE_ATTRIBUTION_KEY,
    REQUIRED_FILES,
    BundleError,
    projected_files,
)
from sandbox_science.launcher.kubernetes_config import load as load_bundle
from sandbox_science.launcher.kubernetes_site import plan, site_notices, write
from sandbox_science.launcher.kubernetes_site_config import CACHE_ECOSYSTEMS, load
from sandbox_science.launcher.runtime_manager import settings as manager_settings
from sandbox_science.launcher.runtime_manager.fence import compile_egress
from sandbox_science.orchestrator.confinement.server import ControlSettings
from sandbox_science.package_cache.settings import Settings as CacheSettings
from sandbox_science.package_cache.settings import load_settings as load_cache
from sandbox_science.policy import parse_policy
from sandbox_science.policy.helpers import HelperHosts, helper_hosts
from sandbox_science.policy.openshell import compile_orchestrator
from sandbox_science.policy_middleware.settings import load_settings as load_middleware
from sandbox_science.worker.settings import load_settings as load_worker
from sandbox_science.worker.settings import token_digest

ROOT = Path(__file__).resolve().parents[3]
NAME, NAMESPACE, GATEWAY = "research", "research-test", "test-gateway"
REVISION = "0123456789abcdef0123456789abcdef01234567"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _image(name: str) -> str:
    return f"ghcr.io/test/{name}@sha256:{_digest(name)}"


def _resources(cpu: int, memory: int) -> dict[str, int]:
    return {"cpu_millicores": cpu, "memory_mib": memory, "ephemeral_storage_mib": 1024}


DIRECT: dict[str, Any] = {
    "project": "crypto",
    "servers": {
        "crypto-research-mcp": {"credentials": {"CF-Access-Client-Id": "CF_ACCESS_CLIENT_ID"}}
    },
    "about": {"crypto-research-mcp": "Cryptography research servers"},
    "provider_secret": "test-mcp-provider",
}
"""The bundle's ``[mcp_direct]``: the example policy's server, on the direct path (D98)."""


CONNECTORS: dict[str, Any] = {"anchor": {"openshell_workspace": "default"}}
"""The bundle's ``[connectors]``: the anchor claims' workspace alone, every other key its
default."""


def bundle_values(
    *, cache: bool = False, direct: bool = False, connectors: dict[str, Any] | None = None
) -> dict[str, Any]:
    secrets: dict[str, Any] = {
        "control": {"name": "test-control", "extra_files": ["s3-credentials"]},
        "workspace": {"name": "test-workspace"},
        "worker": {
            "name": "test-worker",
            "extra_files": ["pool-token", "ceiling.yaml", "targets.yaml"],
        },
        "middleware": {
            "name": "test-middleware",
            "extra_files": ["ceiling.yaml", "targets.yaml", "gateway-public.pem"],
        },
        "runtime_manager": {"name": "test-runtime-manager"},
    }
    network: dict[str, Any] = {
        "dns": {"namespace_labels": {"kubernetes.io/metadata.name": "kube-system"}},
        "runtimes": [
            {
                "namespace_labels": {"kubernetes.io/metadata.name": "runtimes"},
                "pod_labels": {
                    "openshell.ai/component": "supervisor",
                    "openshell.ai/gateway-id": "openshell",
                },
            }
        ],
        "supervisors": [{"cidr": "192.0.2.15/32"}],
        "gateway": {"peer": {"cidr": "192.0.2.16/32"}, "ports": [8080]},
    }
    if cache:
        secrets["cache"] = {"name": "test-cache"}
        network["sandboxes"] = [{"cidr": "192.0.2.17/32"}]
    return {
        "name": NAME,
        "namespace": NAMESPACE,
        "images": {role: _image(f"trusted-{role}") for role in ("app", "worker")},
        "models": {
            "main": {"alias": "test-main"},
            "delegated": {"alias": "test-main"},
            "reviewer": {"alias": "test-reviewer", "effort": "low"},
        },
        "app": {"architecture": "arm64", "storage_gib": 10},
        "pool": {"architecture": "amd64", "storage_gib": 20},
        "runtime_manager": {
            "architecture": "arm64",
            "storage_gib": 1,
            "openshell_gateway": GATEWAY,
        },
        "secrets": secrets,
        "network": network,
        **({"mcp_direct": DIRECT} if direct or connectors is not None else {}),
        **(
            {"connectors": connectors, "sandboxes": {"namespace": "openshell-sandboxes"}}
            if connectors is not None
            else {}
        ),
    }


def _pem_key(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def _certificate(
    subject: str, key: ec.EllipticCurvePrivateKey, issuer: x509.Name, signer: Any, ca: bool
) -> x509.Certificate:
    now = datetime.datetime.now(datetime.UTC)
    return (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)]))
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
        .sign(signer, hashes.SHA256())
    )


def identity(directory: Path, name: str) -> dict[str, str]:
    """A synthetic OpenShell client identity: its CA, certificate and key."""
    directory.mkdir()
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test gateway client CA")])
    ca = _certificate("test gateway client CA", ca_key, ca_name, ca_key, True)
    key = ec.generate_private_key(ec.SECP256R1())
    certificate = _certificate(name, key, ca_name, ca_key, False)
    paths = {"ca": directory / "ca.crt", "certificate": directory / "tls.crt"}
    paths["ca"].write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    paths["certificate"].write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    paths["key"] = directory / "tls.key"
    paths["key"].write_bytes(_pem_key(key))
    paths["key"].chmod(0o600)
    return {field: str(path) for field, path in paths.items()}


def _private(path: Path, text: str) -> str:
    path.write_text(text)
    path.chmod(0o600)
    return str(path)


def site_values(
    tmp_path: Path,
    *,
    cache: bool = False,
    domain: str | None = None,
    direct: bool = False,
    connectors: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A site file's values and every file it names, all synthetic; ``domain`` is the
    cluster's DNS domain, the default when None."""
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    bundle = inputs / "bundle.toml"
    bundle.write_text(toml.dumps(bundle_values(cache=cache, direct=direct, connectors=connectors)))
    targets = (ROOT / "examples/openshell/targets.yaml").read_text()
    if cache:
        targets = targets.replace(
            "package-cache.sandbox-science.internal",
            f"{NAME}-cache.{NAMESPACE}.svc.{domain or 'cluster.local'}",
        )
    (inputs / "targets.yaml").write_text(targets)
    (inputs / "ceiling.yaml").write_text(
        "apiVersion: sandbox-science/v0alpha1\nkind: PoolCeiling\n"
    )
    public = ed25519.Ed25519PrivateKey.generate().public_key()
    (inputs / "gateway-public.pem").write_bytes(
        public.public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    placement = {
        "node_selector": {"test.example/kata-capable": "true"},
        "requests": _resources(1000, 1024),
        "limits": _resources(2000, 2048),
    }
    values: dict[str, Any] = {
        "bundle": "inputs/bundle.toml",
        "worker_policy": str(ROOT / "examples/policy.yaml"),
        "targets": "inputs/targets.yaml",
        "ceiling": "inputs/ceiling.yaml",
        "projects": [
            {"id": "crypto", "profile": "crypto-base", "sessions": ["main"]},
            {"id": "notes", "profile": "minimal"},
        ],
        "skills": {"embedding_model": "test-embedding", "metadata_model": "test-main"},
        "model": {
            "url": "http://litellm.litellm.svc.cluster.local:4000/v1",
            "api_key_file": _private(inputs / "model.key", "test-secret-model-key"),
            "watcher": "test-watcher",
            "api": {"test-watcher": "chat"},
            "reasoning_effort": {"watcher": "low"},
        },
        "runtime": {"image": _image("orchestrator"), "revision": REVISION, **placement},
        "profiles": {
            "minimal": {"image": _image("minimal"), **placement},
            "crypto-base": {
                "image": _image("crypto-base"),
                **placement,
                "node_selector": {"test.example/compute-tier": "high"},
            },
        },
        "openshell": {
            "endpoint": "https://openshell.openshell.svc.cluster.local:8080",
            "jwt_public_key": "inputs/gateway-public.pem",
            "manager": identity(inputs / "manager", "sandbox-science-manager"),
            "worker": identity(inputs / "worker", "sandbox-science-worker"),
        },
        "extra_files": {"control": {"s3-credentials": _private(inputs / "s3", "test-secret-s3")}},
    }
    if cache:
        values["cache"] = {"max_size": "10Gi", "pypi": {}}
    if domain is not None:
        values["cluster_domain"] = domain
    return values


def site_file(tmp_path: Path, values: dict[str, Any] | None = None, **options: Any) -> Path:
    path = tmp_path / "site.toml"
    path.write_text(toml.dumps(site_values(tmp_path, **options) if values is None else values))
    return path


def generate(tmp_path: Path, **options: Any) -> Path:
    output = tmp_path / "out"
    write(output, plan(*load(site_file(tmp_path, **options))))
    return output


@pytest.mark.parametrize("cache", [False, True])
def test_each_settings_file_loads_through_the_model_its_service_starts_with(tmp_path, cache):
    output = generate(tmp_path, cache=cache)
    secrets = output / "secrets"
    control = ControlSettings.model_validate_json((secrets / "control/control.json").read_text())
    assert control.listen == "0.0.0.0:8443"
    assert control.manager_listen == "0.0.0.0:8444"
    assert control.tls is not None
    assert str(control.tls.certificate) == "/private/control.crt"
    assert control.worker == f"https://{NAME}-worker.{NAMESPACE}.svc:8100"
    assert str(control.runtime_token_file).startswith("/run/sandbox-science/runtime-credentials/")
    assert str(control.generation_file) == "/var/lib/sandbox-science/control/runtime-generation"
    assert str(control.manager_token_sha256_file) == "/private/runtime-manager-token.sha256"
    assert control.projects == ("crypto", "notes")
    assert control.image_revision == REVISION
    # The catalog's efforts, defaulted as the workspace's options default them.
    assert control.reasoning_effort == {
        "main": "max",
        "delegated": "max",
        "reviewer": "low",
        "watcher": "low",
    }
    # The catalog names no API: the run service chooses those from the gateway, with
    # responses as the default (CM-41).
    assert control.apis == {"test-watcher": "chat"}
    assert control.default_api == "responses"
    # The research roles' default on Messages, which the run service applies when it
    # chooses Messages for their aliases.
    assert control.messages_reasoning_effort == {"main": "high", "delegated": "high"}

    worker = load_worker(secrets / "worker/worker.toml")
    assert worker.listen == "0.0.0.0:8100"
    assert worker.tls is not None
    openshell = worker.openshell
    assert openshell is not None
    assert openshell.environments is not None
    assert openshell.isolation_tier == 3
    assert openshell.node_kernel_releases == ("*-talos",)
    assert openshell.env == {"XDG_CONFIG_HOME": "/var/lib/sandbox-science/worker-config"}
    for profile in openshell.environments.kubernetes.values():
        assert profile.runtime_class_name == "kata"
        assert profile.node_selector["kubernetes.io/arch"] == "amd64"
    assert openshell.environments.kubernetes["crypto-base"].node_selector == {
        "kubernetes.io/arch": "amd64",
        "test.example/compute-tier": "high",
    }
    assert openshell.environments.profiles["minimal"] == _image("minimal")
    assert (openshell.package_cache is not None) == cache
    assert not openshell.environments.label_environments

    middleware = load_middleware(secrets / "middleware/middleware.toml")
    assert middleware.listen == "0.0.0.0:50051"
    assert middleware.tokens is not None
    assert str(middleware.tokens.public_key) == "/private/gateway-public.pem"
    assert middleware.admin_hosts == ("openshell.openshell.svc.cluster.local",)
    assert openshell.environments.admin_hosts == middleware.admin_hosts
    assert middleware.owner_addresses == openshell.environments.owner_addresses == ()
    if cache:
        # A sandbox resolves only the fully qualified name.
        assert openshell.package_cache == f"http://{NAME}-cache.{NAMESPACE}.svc.cluster.local:8090"
        settings = load_cache(secrets / "cache/cache.toml")
        assert settings.public_url == openshell.package_cache
        assert str(settings.cache_dir) == "/var/lib/sandbox-science/package-cache"
        # The worker's state, on the same PVC: its lockfiles pin what environments use.
        assert str(settings.worker_state_dir) == "/var/lib/sandbox-science/worker"
        # Both name the key both Secrets hold, where the copy init puts it.
        key = f"/private/{CACHE_ATTRIBUTION_KEY}"
        assert str(settings.attribution_key_file) == key
        assert str(middleware.cache_attribution_key_file) == key
    else:
        assert not (secrets / "cache").exists()
        assert middleware.cache_attribution_key_file is None
        assert not (secrets / "middleware" / CACHE_ATTRIBUTION_KEY).exists()

    manager = manager_settings.load(secrets / "runtime-manager/runtime-manager.json")
    # The runtime resolves control inside its sandbox: only the qualified name works.
    control_host = f"{NAME}-control.{NAMESPACE}.svc.cluster.local"
    assert manager.control_url == f"https://{control_host}:8443"
    assert manager.manager_url == f"https://{control_host}:8444"
    assert manager.image == _image("orchestrator")
    assert manager.revision == REVISION
    assert manager.runtime.node_selector["test.example/kata-capable"] == "true"
    assert manager.policy.state_service is not None
    assert manager.policy.state_service.host == control_host
    assert manager.policy.model_gateway is not None
    assert manager.policy.model_gateway.host == "litellm.litellm.svc.cluster.local"
    # The runtime completes TLS to control and the worker itself, against their CA.
    assert manager.policy.state_service.relay_tls
    assert manager.policy.worker_api.relay_tls
    assert not manager.policy.model_gateway.relay_tls
    relayed = compile_orchestrator(manager.policy).network_policies
    assert relayed["sandbox-science-state-service"].endpoints[0].tls == "skip"
    models = manager.model_copy(
        update={"control_models_file": secrets / "runtime-manager/control-models.json"}
    ).models()
    assert models.aliases() == (
        "test-main",
        "test-reviewer",
        "test-watcher",
        "test-embedding",
    )
    runtime = json.loads(manager.runtime_json(models, "runtime-test"))
    assert runtime["control_url"] == f"https://{control_host}:8443/control"


def test_the_bundles_owner_addresses_reach_the_worker_and_the_middlewares_floor(tmp_path):
    site = site_file(tmp_path)
    bundle = tmp_path / "inputs/bundle.toml"
    data = tomllib.loads(bundle.read_text())
    data["network"]["owner_addresses"] = ["198.51.100.7", "2001:db8:5::/48"]
    bundle.write_text(toml.dumps(data))
    output = tmp_path / "out"
    write(output, plan(*load(site)))
    worker = load_worker(output / "secrets/worker/worker.toml")
    middleware = load_middleware(output / "secrets/middleware/middleware.toml")
    assert worker.openshell is not None
    assert worker.openshell.environments is not None
    expected = ("198.51.100.7/32", "2001:db8:5::/48")
    assert worker.openshell.environments.owner_addresses == expected
    assert middleware.owner_addresses == expected


def test_the_direct_path_binds_the_runtimes_sandbox_and_gives_it_its_servers(tmp_path):
    output = generate(tmp_path, direct=True)
    secrets = output / "secrets"
    server = "crypto-research-mcp"
    # Control's run service takes the direct path.
    control = ControlSettings.model_validate_json((secrets / "control/control.json").read_text())
    assert control.direct is not None
    assert (control.direct.project, control.direct.servers) == ("crypto", (server,))
    assert control.direct.about == {server: "Cryptography research servers"}
    # The worker knows the manager as an operator of the direct path's project alone.
    worker = load_worker(secrets / "worker/worker.toml")
    (client,) = [client for client in worker.clients if client.name == "manager"]
    assert client.binding_only
    assert not client.operator
    assert client.projects == ("crypto",)
    assert not client.recovery_control
    token = (secrets / "runtime-manager/manager-worker.token").read_text()
    assert client.token_sha256 == token_digest(token)
    # The middleware reads whole listings for the direct path.
    assert load_middleware(secrets / "middleware/middleware.toml").mcp_listings
    # The manager binds through the worker, with the CA that signs the worker's certificate.
    manager = manager_settings.load(secrets / "runtime-manager/runtime-manager.json")
    assert manager.worker is not None
    assert manager.worker.url == f"https://{NAME}-worker.{NAMESPACE}.svc:8100"
    assert manager.worker.project == "crypto"
    assert str(manager.worker.token_file) == "/private/manager-worker.token"
    ca = x509.load_pem_x509_certificate((secrets / "runtime-manager/control-ca.crt").read_bytes())
    issued = x509.load_pem_x509_certificate((secrets / "worker/worker.crt").read_bytes())
    assert issued.issuer == ca.subject
    assert manager.mcp is not None
    assert manager.mcp.providers == ("crypto-research-mcp",)
    # The manager compiles the runtime sandbox's egress from the site's files in its Secret,
    # as `up` does: the server's endpoint and the middleware, and the client's tool admission.
    assert set(manager.mcp.servers) == {server}
    private = secrets / "runtime-manager"
    local = manager.model_copy(
        update={
            "mcp": manager.mcp.model_copy(
                update={
                    "project_policy_file": private / "agent-mcp-project-policy.yaml",
                    "ceiling_file": private / "agent-mcp-ceiling.yaml",
                    "targets_file": private / "agent-mcp-targets.yaml",
                }
            ),
            "control_models_file": private / "control-models.json",
        }
    )
    said: list[str] = []
    egress = asyncio.run(compile_egress(local, None, said.append))
    assert egress is not None
    # A fence on the checked-in classification is logged too, as a bound revision is.
    assert (
        f"the agent runtime's MCP egress: {server}'s tools are admitted by the checked-in "
        "classification, without warnings"
    ) in said
    assert list(egress.fragment.network_policies) == [f"mcp-{server}"]
    (middleware,) = (egress.fragment.network_middlewares or {}).values()
    assert middleware.config is not None
    assert middleware.config["mcp"] == {"project": "crypto", "caller": "agent-runtime"}
    runtime = json.loads(local.runtime_json(local.models(), "runtime-test", egress.runtime()))
    assert runtime["mcp"]["project"] == "crypto"
    assert runtime["mcp"]["servers"][server]["tools"]["allow"]
    # The README says what the operator creates: the provider's Secret, by its file.
    readme = (output / "README.md").read_text()
    assert "kubectl -n research-test create secret generic test-mcp-provider" in readme
    assert "--from-env-file=<path>" in readme


def test_the_direct_path_gives_the_workspace_its_check_token_and_the_middleware_inspection(
    tmp_path,
):
    from sandbox_science.launcher.kubernetes_site import INSPECT_DEFAULTS
    from sandbox_science.policy_middleware.settings import InspectSettings

    output = generate(tmp_path, direct=True)
    secrets = output / "secrets"
    # The workspace's token for the user's availability check; control keeps its digest,
    # which control.json names, and no other Secret has the token.
    token = (secrets / "workspace/mcp-check-token").read_text()
    assert len(token) >= 32
    assert (secrets / "control/mcp-check-token.sha256").read_text() == _digest(token)
    control = ControlSettings.model_validate_json((secrets / "control/control.json").read_text())
    assert str(control.check_token_sha256_file) == "/private/mcp-check-token.sha256"
    holders = {
        path.parent.name
        for path in secrets.rglob("*")
        if path.is_file() and (path.read_bytes() == token.encode())
    }
    assert holders == {"workspace"}
    assert token not in (output / "secrets.sh").read_text()
    # The middleware reads listings and inspects the direct path's traffic, at its defaults.
    middleware = load_middleware(secrets / "middleware/middleware.toml")
    assert middleware.mcp_listings
    assert middleware.inspect == InspectSettings()
    assert InspectSettings().model_dump(exclude={"patterns"}) == INSPECT_DEFAULTS
    written = tomllib.loads((secrets / "middleware/middleware.toml").read_text())
    assert written["inspect"] == INSPECT_DEFAULTS
    # Without [mcp_direct], neither.
    (tmp_path / "plain").mkdir()
    plain = generate(tmp_path / "plain", direct=False) / "secrets"
    assert not (plain / "workspace/mcp-check-token").exists()
    assert not (plain / "control/mcp-check-token.sha256").exists()
    assert "inspect" not in tomllib.loads((plain / "middleware/middleware.toml").read_text())


def _control_json(output):
    return json.loads((output / "secrets/control/control.json").read_text())


def test_control_gets_the_canaries_that_accept_the_availability_check(tmp_path):
    """Defect C: without ``canaries``, control refuses the workspace's listing report, so
    "Check availability" returned unavailable and no scheduled listing ran."""
    output = generate(tmp_path, direct=True)
    document = _control_json(output)
    assert document["canaries"] == {
        "project": "crypto",
        "servers": ["crypto-research-mcp"],
        "interval": 900.0,
    }
    control = ControlSettings.model_validate_json(
        (output / "secrets/control/control.json").read_text()
    )
    assert control.canaries is not None
    assert control.canaries.project == "crypto"
    assert control.canaries.servers == ("crypto-research-mcp",)
    assert control.canaries.interval == 900
    # Without [mcp_direct], none.
    (tmp_path / "plain").mkdir()
    assert "canaries" not in _control_json(generate(tmp_path / "plain", direct=False))


def test_the_canaries_follow_the_sites_interval_and_can_be_turned_off(tmp_path):
    values = site_values(tmp_path, direct=True)
    bundle = tmp_path / "inputs/bundle.toml"
    document = tomllib.loads(bundle.read_text())
    document["mcp_direct"]["canaries"] = {"interval": 300}
    bundle.write_text(toml.dumps(document))
    output = tmp_path / "out"
    write(output, plan(*load(site_file(tmp_path, values))))
    assert _control_json(output)["canaries"]["interval"] == 300
    document["mcp_direct"]["canaries"] = {"enabled": False}
    bundle.write_text(toml.dumps(document))
    off = tmp_path / "off"
    write(off, plan(*load(site_file(tmp_path, values))))
    assert "canaries" not in _control_json(off)
    # An interval control would refuse is refused when the bundle loads.
    document["mcp_direct"]["canaries"] = {"interval": 30}
    bundle.write_text(toml.dumps(document))
    with pytest.raises(BundleError, match="invalid deployment configuration"):
        load_bundle(bundle)


def test_the_managers_worker_token_is_not_its_control_token(tmp_path):
    """Review of a2/direct-wiring (HIGH): control sees the manager's bearer token on every
    manager request, so the manager's worker token must be another value, and control's
    stored digest must not be the worker token's."""
    output = generate(tmp_path, direct=True)
    manager = output / "secrets/runtime-manager"
    control = (manager / "manager-control.token").read_text()
    worker = (manager / "manager-worker.token").read_text()
    assert control != worker
    stored = (output / "secrets/control/runtime-manager-token.sha256").read_text()
    assert stored == _digest(control)
    assert stored != _digest(worker)
    clients = load_worker(output / "secrets/worker/worker.toml").clients
    assert {client.token_sha256 for client in clients}.isdisjoint({_digest(control)})


def test_a_project_id_too_long_for_a_label_cannot_use_the_direct_path():
    from sandbox_science.launcher.kubernetes_config import McpDirect

    assert McpDirect.model_validate({**DIRECT, "project": "p" * 63}).project == "p" * 63
    with pytest.raises(ValueError, match=r"63 characters.*cannot use \[mcp_direct\]"):
        McpDirect.model_validate({**DIRECT, "project": "p" * 64})


def test_a_direct_path_for_another_project_is_refused(tmp_path):
    values = site_values(tmp_path, direct=True)
    bundle = tmp_path / "inputs/bundle.toml"
    document = tomllib.loads(bundle.read_text())
    document["mcp_direct"]["project"] = "elsewhere"
    bundle.write_text(toml.dumps(document))
    with pytest.raises(BundleError, match="not a site project"):
        plan(*load(site_file(tmp_path, values)))


def test_check_and_site_say_which_projects_get_no_connectors(tmp_path, capsys):
    config = site_file(tmp_path, direct=True)
    bundle = str(tmp_path / "inputs/bundle.toml")
    assert main(["check", "--config", bundle, "--site", str(config)]) == 0
    err = capsys.readouterr().err
    assert "notice: [mcp_direct] gives the MCP servers' tools to project crypto only" in err
    assert "the runs of notes have no connector tools" in err
    assert main(["site", "--config", str(config), "--output", str(tmp_path / "out")]) == 0
    assert "the runs of notes have no connector tools" in capsys.readouterr().err
    # Without --site, check reads the bundle only, which does not list the projects.
    assert main(["check", "--config", bundle]) == 0
    assert "notice:" not in capsys.readouterr().err


def test_no_connector_notice_for_one_project_or_none_on_the_direct_path(tmp_path, capsys):
    values = site_values(tmp_path, direct=True)
    values["projects"] = values["projects"][:1]
    bundle = str(tmp_path / "inputs/bundle.toml")
    assert main(["check", "--config", bundle, "--site", str(site_file(tmp_path, values))]) == 0
    assert "notice:" not in capsys.readouterr().err
    other = tmp_path / "plain"
    other.mkdir()
    plain = site_file(other)
    assert main(["check", "--config", str(other / "inputs/bundle.toml"), "--site", str(plain)]) == 0
    assert "notice:" not in capsys.readouterr().err


def test_check_refuses_a_site_of_another_bundle(tmp_path, capsys):
    config = site_file(tmp_path, direct=True)
    other = tmp_path / "other"
    other.mkdir()
    site_file(other)
    assert (
        main(["check", "--config", str(other / "inputs/bundle.toml"), "--site", str(config)]) == 1
    )
    assert "names another bundle" in capsys.readouterr().err


def test_secrets_hold_exactly_the_projected_keys_and_everything_is_private(tmp_path):
    output = generate(tmp_path, cache=True)
    bundle = load_bundle(tmp_path / "inputs/bundle.toml")
    for role in REQUIRED_FILES:
        secret = getattr(bundle.secrets, role.replace("-", "_"))
        keys = {path.name for path in (output / "secrets" / role).iterdir()}
        assert keys == {*projected_files(bundle, role), *secret.extra_files}, role
        assert set(REQUIRED_FILES[role]) <= keys, role
    for path in (output, *output.rglob("*")):
        mode = stat.S_IMODE(path.lstat().st_mode)
        assert mode == (0o700 if path.is_dir() else 0o600), path
    assert (output / "secrets/control/s3-credentials").read_text() == "test-secret-s3"
    tree = output / "pool/worker-config/openshell"
    assert (tree / "active_gateway").read_bytes() == GATEWAY.encode()
    metadata = json.loads((tree / f"gateways/{GATEWAY}/metadata.json").read_text())
    assert metadata == {
        "name": GATEWAY,
        "gateway_endpoint": "https://openshell.openshell.svc.cluster.local:8080",
        "is_remote": False,
        "gateway_port": 0,
        "auth_mode": "mtls",
    }
    manager = output / "secrets/runtime-manager"
    for name in ("ca.crt", "tls.crt", "tls.key"):
        worker = (tmp_path / "inputs/worker" / name).read_bytes()
        assert (tree / f"gateways/{GATEWAY}/mtls/{name}").read_bytes() == worker
        own = (tmp_path / "inputs/manager" / name).read_bytes()
        assert (manager / f"gateway-{name}").read_bytes() == own != worker
    assert (manager / "active-gateway").read_bytes() == GATEWAY.encode()
    assert (manager / "model.key").read_text() == "test-secret-model-key"


def test_the_middleware_and_the_cache_share_one_fresh_attribution_key(tmp_path):
    (tmp_path / "first").mkdir()
    (tmp_path / "second").mkdir()
    first = generate(tmp_path / "first", cache=True) / "secrets"
    middleware = (first / "middleware" / CACHE_ATTRIBUTION_KEY).read_bytes()
    assert (first / "cache" / CACHE_ATTRIBUTION_KEY).read_bytes() == middleware
    assert len(middleware) >= 32
    second = generate(tmp_path / "second", cache=True) / "secrets"
    assert (second / "cache" / CACHE_ATTRIBUTION_KEY).read_bytes() != middleware
    # secrets.sh makes both Secrets from these directories, so the key reaches both at once.
    script = (first.parent / "secrets.sh").read_text()
    for role in ("middleware", "cache"):
        assert f"--from-file={CACHE_ATTRIBUTION_KEY}=secrets/{role}/{CACHE_ATTRIBUTION_KEY}" in (
            script
        )


def test_tokens_are_fresh_and_their_digests_match(tmp_path):
    output = generate(tmp_path)
    secrets = output / "secrets"
    token = (secrets / "runtime-manager/manager-control.token").read_bytes()
    assert len(token) == 43
    assert not token.endswith(b"\n")
    digest = (secrets / "control/runtime-manager-token.sha256").read_text()
    assert digest == hashlib.sha256(token).hexdigest()
    worker = load_worker(secrets / "worker/worker.toml")
    clients = {client.name: client for client in worker.clients}
    harness = (secrets / "control/worker-token").read_text()
    workspace = (secrets / "workspace/worker-token").read_text()
    assert clients["harness"].token_sha256 == token_digest(harness)
    assert clients["harness"].recovery_control
    assert clients["harness"].artifact_retention
    assert clients["workspace"].token_sha256 == token_digest(workspace)
    assert clients["workspace"].operator
    assert not clients["workspace"].artifact_retention
    pool = (secrets / "worker/pool-token").read_text()
    assert len({harness, workspace, pool, token.decode()}) == 4
    assert worker.model_copy(update={"token_file": secrets / "worker/pool-token"}).token() == pool
    again = tmp_path / "again"
    again.mkdir()
    write(again / "out", plan(*load(tmp_path / "site.toml")))
    assert (again / "out/secrets/worker/pool-token").read_text() != pool


def test_certificates_chain_to_the_private_ca_and_name_their_services(tmp_path):
    output = generate(tmp_path)
    secrets = output / "secrets"
    ca_pem = (secrets / "control/worker-ca.crt").read_bytes()
    for copy in (
        "workspace/worker-ca.crt",
        "runtime-manager/control-ca.crt",
    ):
        assert (secrets / copy).read_bytes() == ca_pem
    assert (output / "gateway/middleware-ca.crt").read_bytes() == ca_pem
    ca = x509.load_pem_x509_certificate(ca_pem)
    assert ca.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    public = ca.public_key()
    assert isinstance(public, ec.EllipticCurvePublicKey)
    assert public.curve.name == "secp256r1"
    for role in ("control", "worker", "middleware"):
        certificate = x509.load_pem_x509_certificate((secrets / f"{role}/{role}.crt").read_bytes())
        certificate.verify_directly_issued_by(ca)
        names = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName)
        host = f"{NAME}-{role}.{NAMESPACE}.svc"
        assert names.value.get_values_for_type(x509.DNSName) == [host, host + ".cluster.local"]
        assert not certificate.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
        key = serialization.load_pem_private_key(
            (secrets / f"{role}/{role}.key").read_bytes(), password=None
        )
        assert key.public_key() == certificate.public_key()


def test_the_gateway_values_mount_the_ca_and_register_the_middleware(tmp_path):
    output = generate(tmp_path)
    assert not (output / "gateway/middleware-registration.toml").exists()
    values = yaml.safe_load((output / "gateway/openshell-values-middleware.yaml").read_text())
    volume = f"{NAME}-middleware-ca"
    directory = f"/etc/openshell-middleware/{NAME}"
    # Only the gateway's Pod mounts the CA: the gateway ships the PEM to the supervisors.
    assert values == {
        "server": {
            "extraVolumes": [{"name": volume, "configMap": {"name": volume}}],
            "extraVolumeMounts": [{"name": volume, "mountPath": directory, "readOnly": True}],
        },
        # The chart takes the literal dotted key; a nested map renders invalid TOML.
        "gatewayConfig": {
            "openshell.supervisor": {
                "middleware": [
                    {
                        "name": "sandbox-science-policy",
                        "grpc_endpoint": f"https://{NAME}-middleware.{NAMESPACE}.svc:50051",
                        "tls_ca_cert_path": f"{directory}/ca.crt",
                        "max_payload_bytes": 4194304,
                        "timeout": "500ms",
                    }
                ]
            }
        },
    }
    readme = (output / "README.md").read_text()
    assert "TODO-operator" not in readme + json.dumps(values)
    assert (
        f"kubectl -n openshell create configmap {volume} \\\n"
        "  --from-file=ca.crt=gateway/middleware-ca.crt"
    ) in readme
    assert "-f gateway/openshell-values-middleware.yaml" in readme
    assert "connects to\n   the middleware at startup" in readme
    # The chart moved and was renamed with OpenShell 0.1.10; the pinned release is its version.
    assert (
        "helm upgrade openshell oci://quay.io/ai-openshell/charts/openshell \\\n"
        f"  --version {OPENSHELL_VERSION} -n openshell"
    ) in readme
    assert "ghcr.io/nvidia" not in readme
    # The operator's own values hold the images' tag, which the chart's version does not
    # move. And on a gateway of an earlier release that command is its upgrade, which can
    # migrate the gateway's database. The README says both before the command.
    upgrade = readme.index("helm upgrade openshell")
    warning = readme.index(f"The command names OpenShell {OPENSHELL_VERSION}'s chart")
    assert warning < upgrade
    assert "`global.image.tag` in\n   `openshell-values.yaml`" in readme[warning:upgrade]
    assert "docs/KUBERNETES-PREP.md step 5" in readme[warning:upgrade]


def test_a_cluster_domain_qualifies_every_name_a_sandbox_resolves(tmp_path):
    values = site_values(tmp_path, cache=True, domain="test-cluster.internal")
    values["model"]["url"] = "http://litellm.litellm.svc.test-cluster.internal:4000/v1"
    values["openshell"]["endpoint"] = "https://openshell.openshell.svc:8080"
    output = tmp_path / "out"
    write(output, plan(*load(site_file(tmp_path, values))))
    secrets = output / "secrets"
    qualified = f"{NAME}-cache.{NAMESPACE}.svc.test-cluster.internal"
    worker = load_worker(secrets / "worker/worker.toml")
    assert worker.openshell is not None
    assert worker.openshell.package_cache == f"http://{qualified}:8090"
    assert load_cache(secrets / "cache/cache.toml").public_url == f"http://{qualified}:8090"
    # Trusted Pods keep the short name their search domains complete.
    control = ControlSettings.model_validate_json((secrets / "control/control.json").read_text())
    assert control.worker == f"https://{NAME}-worker.{NAMESPACE}.svc:8100"
    for role in ("control", "worker", "middleware"):
        certificate = x509.load_pem_x509_certificate((secrets / f"{role}/{role}.crt").read_bytes())
        names = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName)
        host = f"{NAME}-{role}.{NAMESPACE}.svc"
        assert names.value.get_values_for_type(x509.DNSName) == [
            host,
            f"{host}.test-cluster.internal",
        ]
    assert "cluster.local" not in (secrets / "worker/worker.toml").read_text()
    # The agent runtime runs in a sandbox: its control URL and policy hosts are qualified.
    manager = manager_settings.load(secrets / "runtime-manager/runtime-manager.json")
    control_host = f"{NAME}-control.{NAMESPACE}.svc.test-cluster.internal"
    assert manager.control_url == f"https://{control_host}:8443"
    assert manager.manager_url == f"https://{control_host}:8444"
    policy = manager.policy
    assert policy.state_service is not None
    assert policy.model_gateway is not None
    assert policy.state_service.host == control_host
    assert policy.worker_api.host == f"{NAME}-worker.{NAMESPACE}.svc.test-cluster.internal"
    assert policy.model_gateway.host == "litellm.litellm.svc.test-cluster.internal"
    assert "cluster.local" not in (secrets / "runtime-manager/runtime-manager.json").read_text()


def test_the_targets_file_must_name_the_cache_by_its_fully_qualified_name(tmp_path):
    values = site_values(tmp_path, cache=True)
    targets = tmp_path / "inputs/targets.yaml"
    qualified = f"{NAME}-cache.{NAMESPACE}.svc.cluster.local"
    targets.write_text(targets.read_text().replace(qualified, f"{NAME}-cache.{NAMESPACE}.svc"))
    _refused(tmp_path, values, f"package cache at http://{qualified}:8090")


@pytest.mark.parametrize("domain", ["Cluster.Local", "cluster..local", "-cluster.local", ""])
def test_a_malformed_cluster_domain_is_refused(tmp_path, domain):
    _refused(tmp_path, site_values(tmp_path, domain=domain), "cluster_domain")


@pytest.mark.parametrize(
    "url", ["http://litellm.litellm.svc:4000/v1", "https://litellm.litellm.svc:4000/v1"]
)
def test_an_in_cluster_model_gateway_must_be_fully_qualified(tmp_path, url):
    values = site_values(tmp_path, domain="test-cluster.internal")
    values["model"]["url"] = url
    _refused(tmp_path, values, r"fully qualified <service>\.<namespace>\.svc\.test-cluster")


def test_an_http_model_gateway_must_be_in_the_sites_cluster_domain(tmp_path):
    values = site_values(tmp_path, domain="test-cluster.internal")
    values["model"]["url"] = "http://litellm.litellm.svc.other.internal:4000/v1"
    _refused(tmp_path, values, r"model\.url")


@pytest.mark.parametrize("cache", [{}, {"max_size": "10Gi"}])
def test_a_cache_that_enables_no_ecosystem_is_refused(tmp_path, cache):
    values = site_values(tmp_path, cache=True)
    values["cache"] = cache
    with pytest.raises(BundleError, match="enables no ecosystem") as raised:
        plan(*load(site_file(tmp_path, values)))
    assert "pypi, conda, cargo, go, npm, opam, hackage" in str(raised.value)


def test_the_cache_ecosystems_are_the_package_caches():
    fields = CacheSettings.model_fields
    assert set(CACHE_ECOSYSTEMS) <= fields.keys()
    assert all(fields[name].default is None for name in CACHE_ECOSYSTEMS)


def test_the_script_names_files_only_and_the_bundle_holds_no_generated_value(tmp_path):
    output = generate(tmp_path)
    script = (output / "secrets.sh").read_text()
    rendered = json.dumps(render(load_bundle(tmp_path / "inputs/bundle.toml")))
    for path in (output / "secrets").rglob("*"):
        if path.is_file():
            role, key = path.parent.name, path.name
            if key == "active-gateway":
                continue  # the gateway's name, which the bundle names too
            assert f"--from-file={key}=secrets/{role}/{key}" in script
            content = path.read_text()
            assert content not in script, path
            assert content not in rendered, path
    for secret in ("test-control", "test-workspace", "test-worker", "test-runtime-manager"):
        assert f"-n {NAMESPACE} create secret generic {secret}" in script
    readme = (output / "README.md").read_text()
    assert "TODO(operator)" in readme
    assert "sandbox-science-harness project create" in readme


def test_each_pool_service_finds_its_state_on_its_own_mounts(tmp_path):
    output = generate(tmp_path, cache=True)
    secrets = output / "secrets"
    items = json.loads(json.dumps(render(load_bundle(tmp_path / "inputs/bundle.toml"))))["items"]
    pool = next(
        item
        for item in items
        if item["kind"] == "Deployment" and item["metadata"]["name"] == f"{NAME}-pool"
    )
    mounts = {
        container["name"]: {
            mount["mountPath"]: mount.get("readOnly", False)
            for mount in container["volumeMounts"]
            if mount["name"] == "data"
        }
        for container in pool["spec"]["template"]["spec"]["containers"]
    }

    def access(service: str, path: Path) -> str | None:
        """How ``service``'s container reaches ``path``: "rw", "ro" or not at all."""
        for mount, read_only in mounts[service].items():
            if path == Path(mount) or Path(mount) in path.parents:
                return "ro" if read_only else "rw"
        return None

    worker = load_worker(secrets / "worker/worker.toml")
    assert worker.openshell is not None
    assert worker.openshell.environments is not None
    assert access("worker", worker.state_dir) == "rw"
    assert access("worker", Path(worker.openshell.env["XDG_CONFIG_HOME"])) == "rw"
    assert access("worker", worker.openshell.environments.policy_store) == "rw"
    middleware = load_middleware(secrets / "middleware/middleware.toml")
    assert access("middleware", middleware.state_dir) == "rw"
    assert access("middleware", Path(worker.openshell.env["XDG_CONFIG_HOME"])) is None
    assert access("middleware", worker.state_dir) is None
    cache = load_cache(secrets / "cache/cache.toml")
    assert access("cache", cache.cache_dir) == "rw"
    assert cache.worker_state_dir is not None
    assert access("cache", cache.worker_state_dir) == "ro"
    assert access("cache", Path(worker.openshell.env["XDG_CONFIG_HOME"])) is None
    assert access("cache", middleware.state_dir) is None


def test_a_non_empty_output_directory_is_refused(tmp_path):
    files = plan(*load(site_file(tmp_path)))
    used = tmp_path / "used"
    used.mkdir()
    (used / "keep").write_text("kept")
    with pytest.raises(BundleError, match="nothing is overwritten"):
        write(used, files)
    assert [path.name for path in used.iterdir()] == ["keep"]
    empty = tmp_path / "empty"
    empty.mkdir(mode=0o755)
    write(empty, files)
    assert stat.S_IMODE(empty.stat().st_mode) == 0o700
    with pytest.raises(BundleError):
        write(tmp_path / "site.toml", files)


def test_cli_generates_and_prints_no_secret(tmp_path, capsys):
    config = site_file(tmp_path)
    output = tmp_path / "out"
    assert main(["site", "--config", str(config), "--output", str(output)]) == 0
    said = capsys.readouterr()
    token = (output / "secrets/runtime-manager/manager-control.token").read_text()
    assert token not in said.out + said.err
    assert "README.md" in said.out
    assert main(["site", "--config", str(config), "--output", str(output)]) == 1
    assert "nothing is overwritten" in capsys.readouterr().err


def _refused(tmp_path: Path, values: dict[str, Any], match: str) -> None:
    with pytest.raises(BundleError, match=match):
        plan(*load(site_file(tmp_path, values)))


def test_mismatched_identity_and_open_keys_are_refused(tmp_path):
    values = site_values(tmp_path)
    other = identity(tmp_path / "other", "other")
    values["openshell"]["worker"]["key"] = other["key"]
    _refused(tmp_path, values, "worker identity's key")
    values["openshell"]["worker"]["key"] = values["openshell"]["manager"]["key"]
    values["openshell"]["worker"]["ca"] = other["ca"]
    _refused(tmp_path, values, "do not belong together")
    (tmp_path / "second").mkdir()
    values = site_values(tmp_path / "second")
    Path(values["model"]["api_key_file"]).chmod(0o644)
    _refused(tmp_path / "second", values, "open to other users")


@pytest.mark.parametrize(
    ("change", "match"),
    [
        (lambda v: v["model"].update(url="http://gateway.example.org/v1"), r"model\.url"),
        (lambda v: v["model"].update(name="other"), "bundle's catalog"),
        (lambda v: v["model"]["api"].update({"test-main": "chat"}), "bundle's catalog"),
        (lambda v: v["profiles"]["minimal"].update(runtime_class_name="runc"), "profiles"),
        (
            lambda v: v["profiles"]["minimal"]["node_selector"].update(
                {"kubernetes.io/arch": "arm64"}
            ),
            "profiles",
        ),
        (lambda v: v["projects"][0].update(profile="unknown"), "profile is not one of"),
        (lambda v: v["projects"][0].update(id="p" * 64), "63 characters"),
        (lambda v: v.update(cache={"pypi": {}}), r"\[cache\] exactly"),
        (lambda v: v["extra_files"]["control"].pop("s3-credentials"), "s3-credentials"),
        (lambda v: v["extra_files"].update(workspace={"x": "inputs/s3"}), "extra_files"),
        (lambda v: v["openshell"].update(registration="other"), "middleware registration"),
    ],
)
def test_inconsistent_sites_are_refused(tmp_path, change, match):
    values = site_values(tmp_path)
    change(values)
    _refused(tmp_path, values, match)


def test_the_bundle_must_project_what_the_worker_and_middleware_need(tmp_path):
    values = site_values(tmp_path)
    bundle = bundle_values()
    bundle["secrets"]["worker"]["extra_files"] = ["ceiling.yaml", "targets.yaml"]
    (tmp_path / "inputs/bundle.toml").write_text(toml.dumps(bundle))
    _refused(tmp_path, values, "pool-token")
    bundle["secrets"]["worker"]["extra_files"].append("pool-token")
    bundle["secrets"]["control"]["extra_files"] = ["pool-token"]
    (tmp_path / "inputs/bundle.toml").write_text(toml.dumps(bundle))
    _refused(tmp_path, values, "only the worker")


@pytest.mark.parametrize("label", [True, False])
def test_the_sites_worker_section_sets_label_environments(tmp_path, label):
    values = site_values(tmp_path)
    values["worker"] = {"label_environments": label}
    path = site_file(tmp_path, values)
    output = tmp_path / "out"
    write(output, plan(*load(path)))
    worker = load_worker(output / "secrets/worker/worker.toml")
    assert worker.openshell is not None
    assert worker.openshell.environments is not None
    assert worker.openshell.environments.label_environments is label


def _generated_clients(tmp_path, worker_section, *, direct=False):
    values = site_values(tmp_path, direct=direct)
    values["worker"] = worker_section
    output = tmp_path / "out"
    write(output, plan(*load(site_file(tmp_path, values))))
    return {
        client.name: client for client in load_worker(output / "secrets/worker/worker.toml").clients
    }


def test_the_sites_worker_section_raises_the_session_environment_limit(tmp_path):
    """Control's and the workspace's clients get the site's ``max_environments``; the
    runtime manager's binding-only client makes no environment and keeps the default."""
    clients = _generated_clients(tmp_path, {"max_environments": 24}, direct=True)
    assert clients["harness"].max_environments == 24
    assert clients["workspace"].max_environments == 24
    assert clients["manager"].max_environments == 8


def test_the_session_environment_limit_is_the_workers_default_unless_the_site_sets_it(tmp_path):
    clients = _generated_clients(tmp_path, {})
    assert {client.max_environments for client in clients.values()} == {8}
    assert "max_environments" not in (tmp_path / "out/secrets/worker/worker.toml").read_text()


@pytest.mark.parametrize("limit", [0, -1, 1001, "many", 2.5, True])
def test_the_sites_session_environment_limit_is_a_bounded_count(tmp_path, limit):
    values = site_values(tmp_path)
    values["worker"] = {"max_environments": limit}
    with pytest.raises((BundleError, ValueError)):
        plan(*load(site_file(tmp_path, values)))


def test_the_sites_worker_section_renders_job_profiles(tmp_path):
    """Job sandbox sizes come from the site file, so a ``site`` run keeps them; the worker
    loads what is rendered with its own checks."""
    values = site_values(tmp_path)
    values["worker"] = {
        "max_job_sandboxes": 1,
        "job_retention": 86400,
        "job_profiles": {
            "medium": {
                "description": "6 cores, 16 GiB memory, up to 7 days",
                "node_selector": {"test.example/compute-tier": "high"},
                "requests": {
                    "cpu_millicores": 6000,
                    "memory_mib": 16384,
                    "ephemeral_storage_mib": 16384,
                },
                "limits": {
                    "cpu_millicores": 6000,
                    "memory_mib": 16384,
                    "ephemeral_storage_mib": 16384,
                },
                "schedule_timeout": 600,
            },
        },
    }
    path = site_file(tmp_path, values)
    output = tmp_path / "out"
    write(output, plan(*load(path)))
    worker = load_worker(output / "secrets/worker/worker.toml")
    assert worker.openshell is not None
    environments = worker.openshell.environments
    assert environments is not None
    medium = environments.job_profiles["medium"]
    assert medium.runtime_class_name == "kata"
    assert medium.node_selector == {
        "kubernetes.io/arch": "amd64",
        "test.example/compute-tier": "high",
    }
    assert medium.limits.memory_mib == 16384
    assert medium.description.startswith("6 cores")
    assert medium.schedule_timeout == 600
    assert medium.wall_time_max == 7 * 24 * 3600  # the worker's default
    assert (environments.max_job_sandboxes, environments.job_retention) == (1, 86400)
    assert environments.job_retention_per_project == 2  # the worker's default
    # Without the section, no size is offered.
    del values["worker"]
    write(tmp_path / "plain", plan(*load(site_file(tmp_path, values))))
    plain = load_worker(tmp_path / "plain/secrets/worker/worker.toml")
    assert plain.openshell is not None
    assert plain.openshell.environments is not None
    assert plain.openshell.environments.job_profiles == {}


def test_the_sites_worker_section_renders_child_profiles(tmp_path):
    """Child environment sizes come from the site file as job sizes do, with the tier
    their Kata placement gives; the worker loads what is rendered with its own checks."""
    values = site_values(tmp_path)
    size = {
        "description": "4 cores, 8 GiB memory",
        "node_selector": {"test.example/compute-tier": "high"},
        "requests": {"cpu_millicores": 4000, "memory_mib": 8192, "ephemeral_storage_mib": 8192},
        "limits": {"cpu_millicores": 4000, "memory_mib": 8192, "ephemeral_storage_mib": 8192},
        "schedule_timeout": 900,
    }
    values["worker"] = {
        "child_profiles": {"standard": size, "large": {**size, "isolation_tier": 2}},
        "default_child_profile": "standard",
        "max_child_environments": 3,
        "child_retention": 86400,
    }
    path = site_file(tmp_path, values)
    output = tmp_path / "out"
    write(output, plan(*load(path)))
    worker = load_worker(output / "secrets/worker/worker.toml")
    assert worker.openshell is not None
    environments = worker.openshell.environments
    assert environments is not None
    standard = environments.child_profiles["standard"]
    assert (standard.runtime_class_name, standard.isolation_tier) == ("kata", 3)
    assert standard.node_selector["kubernetes.io/arch"] == "amd64"
    assert standard.schedule_timeout == 900
    assert environments.child_profiles["large"].isolation_tier == 2
    assert environments.child_default == "standard"
    assert (environments.max_child_environments, environments.child_retention) == (3, 86400)
    assert environments.child_retention_per_project == 2  # the worker's default
    # A default that names no child profile is refused before anything is written.
    values["worker"] = {"child_profiles": {"standard": size}, "default_child_profile": "x"}
    _refused(tmp_path, values, "at: worker")


@pytest.mark.parametrize(
    "size",
    [
        {"runtime_class_name": "runc"},  # every job sandbox runs under Kata (D92)
        {"node_selector": {"kubernetes.io/arch": "arm64"}},
        {"description": ""},
        {"schedule_timeout": 0},
        {"memory": "16Gi"},  # not a key
    ],
)
def test_a_job_profile_the_worker_would_refuse_is_refused_by_site(tmp_path, size):
    values = site_values(tmp_path)
    base = {
        "description": "small",
        "requests": {"cpu_millicores": 1000, "memory_mib": 1024, "ephemeral_storage_mib": 1024},
        "limits": {"cpu_millicores": 1000, "memory_mib": 1024, "ephemeral_storage_mib": 1024},
    }
    values["worker"] = {"job_profiles": {"small": {**base, **size}}}
    _refused(tmp_path, values, "job_profiles")


def test_the_worker_section_refuses_unknown_options(tmp_path):
    values = site_values(tmp_path)
    values["worker"] = {"label_environment": True}
    _refused(tmp_path, values, "worker")


def test_the_example_site_file_loads_once_its_placeholders_are_filled(tmp_path):
    example = tomllib.loads((ROOT / "examples/kubernetes/site.toml").read_text())
    values = site_values(tmp_path)
    for key in ("bundle", "worker_policy", "targets", "ceiling", "extra_files"):
        example[key] = values[key]
    example["model"]["api_key_file"] = values["model"]["api_key_file"]
    example["openshell"].update(
        {key: values["openshell"][key] for key in ("jwt_public_key", "manager", "worker")}
    )
    example["runtime"].update(image=values["runtime"]["image"], revision=REVISION)
    for name, profile in example["profiles"].items():
        profile["image"] = _image(name)
    site, _ = load(site_file(tmp_path, example))
    assert site.runtime.profile().runtime_class_name == "kata"


def test_only_a_site_may_name_an_http_cluster_gateway():
    from pydantic import ValidationError

    from sandbox_science.launcher.config import ModelConfig

    model = {
        "url": "http://litellm.litellm.svc.cluster.local:4000/v1",
        "name": "test-main",
        "api_key_file": "model.key",
    }
    with pytest.raises(ValidationError, match="in the clear"):
        ModelConfig.model_validate(model)


def test_the_readme_names_what_login_through_authentik_needs(tmp_path):
    values = site_values(tmp_path)
    bundle = bundle_values()
    bundle["workspace"] = {**bundle.get("workspace", {}), "allow_remote": True}
    bundle["ingress"] = {
        "workspace_host": "workspace.research.test",
        "preview_host": "preview.research.test",
        "issuer": "test-issuer",
        "authentik_middleware": "test-authentik",
        "traefik": [
            {
                "namespace_labels": {"kubernetes.io/metadata.name": "traefik"},
                "pod_labels": {"app.kubernetes.io/name": "traefik"},
            }
        ],
        "forward_auth": {
            "algorithm": "RS256",
            "jwks_url": "http://authentik-server.authentik.svc/application/o/atlas/jwks/",
            "issuer": "https://auth.research.test/application/o/atlas/",
            "audience": "test-client-id",
            "user_group": "atlas-users",
            "admin_group": "atlas-admins",
            "authentik": {
                "namespace_labels": {"kubernetes.io/metadata.name": "authentik"},
                "pod_labels": {"app.kubernetes.io/component": "server"},
            },
        },
    }
    (tmp_path / "inputs/bundle.toml").write_text(toml.dumps(bundle))
    output = tmp_path / "out"
    files = plan(*load(site_file(tmp_path, values)))
    write(output, files)
    readme = (output / "README.md").read_text()
    for said in ("Signing Key", "test-client-id", "authResponseHeaders", "atlas-admins"):
        assert said in readme
    # No generated Secret holds anything of it: the keys are public, fetched.
    assert not any("forward" in name or "authentik" in name for name in files)
    # Without it, the README says nothing of it.
    (tmp_path / "plain").mkdir()
    assert "Signing Key" not in (generate(tmp_path / "plain") / "README.md").read_text()


CLIENT_SECRET = "test-secret-authentik-client-secret-0123456789abcdefghijklmnopqrstuv"


def _hs256_bundle(tmp_path: Path) -> None:
    bundle = bundle_values()
    bundle["workspace"] = {**bundle.get("workspace", {}), "allow_remote": True}
    bundle["ingress"] = {
        "workspace_host": "workspace.research.test",
        "preview_host": "preview.research.test",
        "issuer": "test-issuer",
        "authentik_middleware": "test-authentik",
        "traefik": [
            {
                "namespace_labels": {"kubernetes.io/metadata.name": "traefik"},
                "pod_labels": {"app.kubernetes.io/name": "traefik"},
            }
        ],
        "forward_auth": {
            "algorithm": "HS256",
            "issuer": "https://auth.research.test/application/o/atlas/",
            "audience": "test-client-id",
            "user_group": "atlas-users",
        },
    }
    (tmp_path / "inputs/bundle.toml").write_text(toml.dumps(bundle))


def _client_secret(tmp_path: Path, value: str = CLIENT_SECRET, mode: int = 0o600) -> Path:
    secure = tmp_path / "secure"
    secure.mkdir(exist_ok=True)
    path = secure / "authentik-forward-auth-client-secret"
    path.write_text(value)
    path.chmod(mode)
    return path


def test_hs256_puts_the_client_secret_in_the_workspaces_secret_only(tmp_path):
    values = site_values(tmp_path)
    _hs256_bundle(tmp_path)
    _client_secret(tmp_path)
    values["forward_auth_secret"] = "secure/authentik-forward-auth-client-secret"
    files = plan(*load(site_file(tmp_path, values)))
    assert files["secrets/workspace/authentik-client-secret"] == CLIENT_SECRET.encode()
    holding = [name for name, content in files.items() if CLIENT_SECRET.encode() in content]
    assert holding == ["secrets/workspace/authentik-client-secret"]
    write(tmp_path / "out", files)
    script = (tmp_path / "out" / "secrets.sh").read_text()
    assert "--from-file=authentik-client-secret=secrets/workspace/authentik-client-secret" in script
    readme = (tmp_path / "out" / "README.md").read_text()
    assert "can mint a login" in readme
    assert "Signing Key" not in readme


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        ("unset", "set forward_auth_secret"),
        ("missing", "is missing"),
        ("open", "open to other users"),
        ("short", "at least 32 bytes"),
    ],
)
def test_hs256_needs_a_private_client_secret_file(tmp_path, setup, message):
    values = site_values(tmp_path)
    _hs256_bundle(tmp_path)
    if setup != "unset":
        values["forward_auth_secret"] = "secure/authentik-forward-auth-client-secret"
    if setup == "open":
        _client_secret(tmp_path, mode=0o644)
    elif setup == "short":
        _client_secret(tmp_path, "short")
    with pytest.raises(BundleError, match=message) as refused:
        plan(*load(site_file(tmp_path, values)))
    assert CLIENT_SECRET not in str(refused.value)


def test_a_client_secret_without_hs256_is_refused(tmp_path):
    values = site_values(tmp_path)
    _client_secret(tmp_path)
    values["forward_auth_secret"] = "secure/authentik-forward-auth-client-secret"
    with pytest.raises(BundleError, match="HS256"):
        plan(*load(site_file(tmp_path, values)))


@pytest.mark.parametrize("mode", [None, "after", "hold"])
def test_the_sites_final_review_is_controls_default(tmp_path, mode: str | None) -> None:
    """``[model].final_review`` in the site file is the deployment's default for projects
    that set none of their own, as for the host launcher; without it, the run service's
    (``after``)."""
    values = site_values(tmp_path)
    if mode is not None:
        values["model"]["final_review"] = mode
    output = tmp_path / "out"
    write(output, plan(*load(site_file(tmp_path, values))))
    control = ControlSettings.model_validate_json(
        (output / "secrets/control/control.json").read_text()
    )
    assert control.settings.final_review == (mode or "after")
    assert ("final_review" in _control_json(output)["settings"]) == (mode is not None)


@pytest.mark.parametrize("volumes", [False, True])
def test_the_manager_looks_after_the_runtimes_volumes_only_when_the_bundle_says(
    tmp_path: Path, volumes: bool
):
    values = site_values(tmp_path)
    bundle = bundle_values()
    if volumes:
        bundle["sandboxes"] = {"namespace": "research-runtimes"}
        bundle["runtime_manager"]["volumes"] = {
            "keep": 2,
            "size": "20Gi",
            "openshell_workspace": "team-a",
            "kubernetes_api": [{"peer": {"cidr": "192.0.2.30/32"}, "ports": [6443]}],
        }
    (tmp_path / "inputs/bundle.toml").write_text(toml.dumps(bundle))
    output = tmp_path / "out"
    write(output, plan(*load(site_file(tmp_path, values))))
    manager = manager_settings.load(output / "secrets/runtime-manager/runtime-manager.json")
    if not volumes:
        assert manager.volumes is None
        return
    assert manager.volumes is not None
    assert manager.volumes.namespace == "research-runtimes"
    assert (manager.volumes.keep, manager.volumes.size) == (2, "20Gi")
    assert manager.volumes.openshell_workspace == "team-a"
    assert manager.volumes.longhorn_namespace == "longhorn-system"
    # The client reads the token and the CA where the bundle mounts them.
    pod = next(
        item["spec"]["template"]["spec"]
        for item in cast(list[Any], render(load_bundle(tmp_path / "inputs/bundle.toml"))["items"])
        if item["kind"] == "Deployment" and item["metadata"]["name"] == f"{NAME}-runtime-manager"
    )
    (mount,) = [
        mount for mount in pod["containers"][0]["volumeMounts"] if mount["name"] == "kubernetes-api"
    ]
    assert manager.volumes.token_file.parent == Path(mount["mountPath"])
    assert manager.volumes.ca_file.parent == Path(mount["mountPath"])


def _volumes_site(tmp_path: Path) -> tuple[manager_settings.ManagerVolumes, list[Any]]:
    """A site whose bundle has the manager look after the runtime's volumes: the manager's
    volume settings and the bundle's objects."""
    values = site_values(tmp_path)
    bundle = bundle_values()
    bundle["sandboxes"] = {"namespace": "research-runtimes"}
    bundle["runtime_manager"]["volumes"] = {
        "openshell_workspace": "team-a",
        "kubernetes_api": [{"peer": {"cidr": "192.0.2.30/32"}, "ports": [6443]}],
    }
    (tmp_path / "inputs/bundle.toml").write_text(toml.dumps(bundle))
    output = tmp_path / "out"
    write(output, plan(*load(site_file(tmp_path, values))))
    manager = manager_settings.load(output / "secrets/runtime-manager/runtime-manager.json")
    assert manager.volumes is not None
    rendered = render(load_bundle(tmp_path / "inputs/bundle.toml"))
    return manager.volumes, cast(list[Any], rendered["items"])


def test_the_manager_knows_its_admission_policy_by_the_bundles_name(tmp_path: Path) -> None:
    """The manager takes a refusal as the policy's only when it names this instance's policy
    and its binding (re-check F1): the names the bundle renders."""
    volumes, items = _volumes_site(tmp_path)
    (policy,) = [item for item in items if item["kind"] == "ValidatingAdmissionPolicy"]
    (binding,) = [item for item in items if item["kind"] == "ValidatingAdmissionPolicyBinding"]
    assert binding["spec"]["policyName"] == policy["metadata"]["name"]
    assert volumes.admission_policy == policy["metadata"]["name"] == binding["metadata"]["name"]


def test_the_manager_checks_the_policy_on_the_claim_the_bundle_gives_it(tmp_path: Path) -> None:
    """The policy is checked on the manager's own data volume (re-check F2 and F3): the
    claim the bundle renders and the manager's Pod mounts."""
    volumes, items = _volumes_site(tmp_path)
    (claim,) = [
        item
        for item in items
        if item["kind"] == "PersistentVolumeClaim"
        and item["metadata"]["name"] == volumes.manager_claim
    ]
    assert claim["metadata"]["namespace"] == volumes.manager_namespace
    pod = next(
        item["spec"]["template"]["spec"]
        for item in items
        if item["kind"] == "Deployment" and item["metadata"]["name"] == f"{NAME}-runtime-manager"
    )
    assert {"name": "data", "persistentVolumeClaim": {"claimName": volumes.manager_claim}} in pod[
        "volumes"
    ]


BEFORE_CONNECTORS: dict[str, dict[str, str]] = json.loads(
    (Path(__file__).with_name("fixtures") / "direct-path-before-connectors.json").read_text()
)
"""What ``site`` writes and the bundle renders for ``bundle_values(direct=...)`` with the
code at ``7a7b5a85``, the integration branch's last before connector sandboxes were
merged into it (``9cacf2fe``'s, with OpenShell 0.1.12), file by file as
``fresh_left_out`` reduces each. Only ``README.md`` is newer: it names OpenShell 0.1.14's
chart, and since then the images' tag that goes with it."""


def fresh_left_out(output: Path) -> dict[str, str]:
    """Each file ``site`` wrote, by the SHA-256 of its content with what is made fresh at
    each run left out: keys, certificates, tokens and their digests."""
    found: dict[str, str] = {}
    for path in sorted(item for item in output.rglob("*") if item.is_file()):
        data = path.read_bytes()
        if path.suffix in (".crt", ".key", ".pem", ".sha256") or "token" in path.name:
            data = b"fresh"
        elif path.name == "worker.toml":
            data = re.sub(rb'token_sha256 = "[0-9a-f]{64}"', b'token_sha256 = "fresh"', data)
        found[path.relative_to(output).as_posix()] = hashlib.sha256(data).hexdigest()
    return found


def without_the_start_budget(rendered: dict[str, Any]) -> dict[str, Any]:
    """The render without control's start budget, which every site has had since, connectors
    or not (``startupProbe`` on control, ``progressDeadlineSeconds`` on the application's
    Deployment): the one difference from the code before connector sandboxes."""
    copied = cast(dict[str, Any], json.loads(json.dumps(rendered)))
    for item in copied["items"]:
        if item["kind"] != "Deployment":
            continue
        item["spec"].pop("progressDeadlineSeconds", None)
        for container in item["spec"]["template"]["spec"]["containers"]:
            if container["name"] == "control":
                container.pop("startupProbe", None)
    return copied


@pytest.mark.parametrize("direct", [True, False], ids=["direct path", "no MCP"])
def test_without_connectors_the_render_and_the_secrets_are_as_before_connectors(tmp_path, direct):
    """Without ``[connectors]`` a site's render and Secrets are, file by file, what the code
    before connector sandboxes made of the same config, fresh keys and tokens aside: the
    registering init container updates the provider at each start of the manager's Pod and
    mounts none of its state, and no file names a key of the connectors, so that a manager
    of that code reads them all."""
    output = generate(tmp_path, direct=direct)
    found = fresh_left_out(output)
    rendered = without_the_start_budget(render(load_bundle(tmp_path / "inputs" / "bundle.toml")))
    found["render.json"] = hashlib.sha256(
        json.dumps(rendered, indent=1, sort_keys=True).encode()
    ).hexdigest()
    pinned = BEFORE_CONNECTORS["direct" if direct else "plain"]
    changed = sorted(
        name for name in set(found) | set(pinned) if found.get(name) != pinned.get(name)
    )
    assert changed == []


# Connector sandboxes (opt-in, docs/specs/connector-sandboxes.md, CS-21, CS-23, CS-26)


def test_connectors_give_control_each_projects_registration_and_the_manager_its_sandboxes(
    tmp_path,
):
    output = generate(tmp_path, connectors=CONNECTORS)
    secrets = output / "secrets"
    server = "crypto-research-mcp"
    control = ControlSettings.model_validate_json((secrets / "control/control.json").read_text())
    assert control.direct is None
    assert control.canaries is None
    connectors = control.connectors
    assert connectors is not None
    assert connectors.listen == "0.0.0.0:8445"
    # Control mints each project's token and keeps it, with its registration, in its memory
    # volume, beside the runtime's, by project; the servers and the connector projects are
    # the managed records', the site's file making the first (MC-26).
    assert str(connectors.directory) == "/run/sandbox-science/runtime-credentials/connectors"
    assert connectors.issued
    assert connectors.max == 8
    assert connectors.canaries is not None
    assert connectors.canaries.interval == 900
    managed = tomllib.loads((secrets / "control/managed.toml").read_text())
    assert managed["projects"] == {"crypto": {"servers": [server]}}
    assert control.approval_commands["policy"] == (
        f"kubectl -n {NAMESPACE} exec -i deploy/{NAME}-pool -c worker -- sandbox-science-worker "
        "policy add --settings /private/worker.toml --project {project} /dev/stdin < "
        "{project}.yaml"
    )
    # Re-check of M2, L-c: what attaches a provider is the site's own setting.
    assert set(control.approval_commands) == {"policy", "ceiling", "max", "provider"}
    assert "the site's [mcp_direct] provider" in control.approval_commands["provider"]
    # Every project of the site, any of which the records may make a connector project
    # without a render (MC-27), the site's connector projects first.
    projects = control.projects
    worker = load_worker(secrets / "worker/worker.toml")
    (client,) = [client for client in worker.clients if client.name == "manager"]
    assert client.binding_only
    assert set(client.projects) == set(projects)
    assert client.projects[0] == "crypto"
    manager = manager_settings.load(secrets / "runtime-manager/runtime-manager.json")
    assert manager.mcp is None  # the runtime's sandbox has no MCP egress
    assert manager.worker is not None
    assert manager.worker.project == "crypto"
    found = manager.connectors
    assert found is not None
    assert found.url == f"https://{NAME}-control.{NAMESPACE}.svc.cluster.local:8445"
    assert found.projects == client.projects
    assert found.providers == ("crypto-research-mcp",)
    assert found.anchor is not None
    # [connectors] max slots of two claims each, named by slot (MC-28).
    assert len(found.anchor.slots) == 8
    digest = hashlib.sha256(f"{NAMESPACE}\ndefault\n0".encode()).hexdigest()[:10]
    assert found.anchor.slots[0] == (f"{NAME}-anchor-{digest}-0-a", f"{NAME}-anchor-{digest}-0-b")
    assert found.anchor.mode == "pairs"
    # The runtime's Kata class and node labels, and the connectors' own sizes (CS-32).
    placement = found.placement
    assert placement.runtime_class_name == "kata"
    assert placement.node_selector == {
        "test.example/kata-capable": "true",
        "kubernetes.io/arch": "amd64",
    }
    assert placement.requests.model_dump() == {
        "cpu_millicores": 100,
        "memory_mib": 256,
        "ephemeral_storage_mib": 256,
    }
    assert placement.limits.model_dump() == {
        "cpu_millicores": 1000,
        "memory_mib": 768,
        "ephemeral_storage_mib": 512,
    }
    # The bundle the same file renders has the anchor claims the manager names.
    items = render(load_bundle(tmp_path / "inputs/bundle.toml"))["items"]
    claims = [
        item["metadata"]["name"]
        for item in cast(list[dict[str, Any]], items)
        if item["kind"] == "PersistentVolumeClaim"
    ]
    assert {claim for pair in found.anchor.slots for claim in pair} <= set(claims)


def test_with_connectors_research_sandboxes_may_not_name_control_and_the_check_token_is_made(
    tmp_path, capsys
):
    """With connectors, control's Service is on the research sandboxes' hard floor, beside
    the gateway's, for the worker's compile and the middleware alike, so that no policy
    names its connector listener; the workspace's check token, with which it reads control's
    status and asks its check (CS-20), is made as on the direct path, control keeping its
    digest; and ``site`` says what notices a connector sandbox's own workspace claim.
    Without them the floor is the gateway's alone, as before."""
    output = generate(tmp_path, connectors=CONNECTORS)
    secrets = output / "secrets"
    worker = load_worker(secrets / "worker/worker.toml").openshell
    assert worker is not None
    assert worker.environments is not None
    middleware = load_middleware(secrets / "middleware/middleware.toml")
    control = f"{NAME}-control.{NAMESPACE}.svc"
    for hosts in (worker.environments.admin_hosts, middleware.admin_hosts):
        assert f"{control}.cluster.local" in hosts
        assert control in hosts
        # Every spelling of its name, the shorter ones its Pods' search domains complete.
        assert f"{NAME}-control.{NAMESPACE}" in hosts
        assert f"{NAME}-control" in hosts
    token = (secrets / "workspace/mcp-check-token").read_text()
    assert len(token) >= 32
    assert (secrets / "control/mcp-check-token.sha256").read_text() == _digest(token)
    control_settings = ControlSettings.model_validate_json(
        (secrets / "control/control.json").read_text()
    )
    assert str(control_settings.check_token_sha256_file) == "/private/mcp-check-token.sha256"
    holders = {
        path.parent.name
        for path in secrets.rglob("*")
        if path.is_file() and (path.read_bytes() == token.encode())
    }
    assert holders == {"workspace"}
    (tmp_path / "plain").mkdir()
    plain = generate(tmp_path / "plain", direct=True)
    openshell = load_worker(plain / "secrets/worker/worker.toml").openshell
    assert openshell is not None
    assert openshell.environments is not None
    assert not any("-control." in host for host in openshell.environments.admin_hosts)
    assert (plain / "secrets/workspace/mcp-check-token").exists()
    readme = (output / "README.md").read_text()
    assert "replaces a runtime sandbox the direct path made" in " ".join(readme.split())
    assert "sandbox-science.io/connector-namespace=research-test" in readme


def test_connectors_without_the_volumes_section_are_noticed(tmp_path, capsys):
    site = site_file(tmp_path, connectors=CONNECTORS)
    assert (
        main(["check", "--config", str(tmp_path / "inputs/bundle.toml"), "--site", str(site)]) == 0
    )
    assert "[connectors] without [runtime_manager.volumes]" in capsys.readouterr().err


def test_connectors_take_their_own_placement_from_the_site(tmp_path):
    configured = CONNECTORS | {
        "runtime_class_name": "kata-qemu",
        "node_selector": {"test.example/connectors": "true"},
        "requests": {"cpu_millicores": 200, "memory_mib": 300, "ephemeral_storage_mib": 300},
        "limits": {"cpu_millicores": 500, "memory_mib": 600, "ephemeral_storage_mib": 600},
    }
    output = generate(tmp_path, connectors=configured)
    manager = manager_settings.load(output / "secrets/runtime-manager/runtime-manager.json")
    assert manager.connectors is not None
    placement = manager.connectors.placement
    assert placement.runtime_class_name == "kata-qemu"
    assert placement.node_selector == {
        "test.example/connectors": "true",
        "kubernetes.io/arch": "amd64",
    }
    assert placement.limits.memory_mib == 600


def test_a_one_project_site_moves_to_connectors_with_its_project_read_as_projects(tmp_path, capsys):
    """The cluster's site names ``[mcp_direct] project``; with ``[connectors]`` added it is
    read as ``projects = [project]``, said, and that project alone gets a connector sandbox."""
    values = site_values(tmp_path, connectors=CONNECTORS)
    values["projects"] = [
        {"id": "survey-2031", "profile": "crypto-base", "sessions": ["main"]},
        {"id": "notes", "profile": "minimal"},
    ]
    bundle = tmp_path / "inputs/bundle.toml"
    document = tomllib.loads(bundle.read_text())
    document["mcp_direct"]["project"] = "survey-2031"
    bundle.write_text(toml.dumps(document))
    site = site_file(tmp_path, values)
    assert main(["check", "--config", str(bundle), "--site", str(site)]) == 0
    err = capsys.readouterr().err
    assert (
        "notice: mcp_direct.project is read as projects = ['survey-2031']: write "
        "projects, the projects that get connector sandboxes"
    ) in err
    assert (
        "notice: [connectors] gives project survey-2031 a connector sandbox with "
        "crypto-research-mcp under the site's policy"
    ) in err
    assert "the runs of notes have no connector tools" in err
    output = tmp_path / "out"
    assert main(["site", "--config", str(site), "--output", str(output)]) == 0
    control = ControlSettings.model_validate_json(
        (output / "secrets/control/control.json").read_text()
    )
    assert control.connectors is not None
    managed = tomllib.loads((output / "secrets/control/managed.toml").read_text())
    assert set(managed["projects"]) == {"survey-2031"}
    # Without [connectors] the same section keeps its one project on the direct path.
    del document["connectors"]
    bundle.write_text(toml.dumps(document))
    direct = plan(*load(site))
    control = ControlSettings.model_validate_json(direct["secrets/control/control.json"])
    assert control.direct is not None
    assert control.direct.project == "survey-2031"
    assert control.connectors is None


def test_connectors_for_a_project_the_site_lacks_are_refused(tmp_path):
    values = site_values(tmp_path, connectors=CONNECTORS)
    bundle = tmp_path / "inputs/bundle.toml"
    document = tomllib.loads(bundle.read_text())
    del document["mcp_direct"]["project"]
    document["mcp_direct"]["projects"] = ["crypto", "elsewhere"]
    bundle.write_text(toml.dumps(document))
    with pytest.raises(BundleError, match="connector projects not of the site"):
        plan(*load(site_file(tmp_path, values)))


# Fetch sandboxes (opt-in, docs/specs/managed-connectors-and-skills.md, MC-35, MC-36)


def _fetching(
    tmp_path: Path, hosts: tuple[str, ...] = ("github.com",), image: str | None = None,
    **fetches: Any,
) -> Path:  # fmt: skip
    """A site with connectors, ``[fetches]`` in its bundle, and ``hosts`` as its
    ``[skills] source_hosts``; ``image``, the fetches' profile's image."""
    values = site_values(tmp_path, connectors=CONNECTORS)
    if image is not None:
        values["profiles"]["crypto-base"]["image"] = image
    bundle = {
        **bundle_values(connectors=CONNECTORS),
        "fetches": {"profile": "crypto-base", **fetches},
    }
    (tmp_path / "inputs" / "bundle.toml").write_text(toml.dumps(bundle))
    values["skills"] = {**values["skills"], "source_hosts": list(hosts), "pass_budget": 120000}
    return site_file(tmp_path, values)


def test_fetches_give_the_manager_its_fetch_sandboxes_and_the_helper_policy_to_store(tmp_path):
    """MC-35, MC-36: the manager gets the profile's image, its Kata class and node labels
    with the fetches' sizes, the fetches' claim the bundle renders, and the ceiling and
    targets; its worker client acts for the helper sandboxes' project too; and the site
    writes the first helper policy from ``source_hosts``, with the command that stores it."""
    output = tmp_path / "out"
    write(output, plan(*load(_fetching(tmp_path, ("github.com", "codeberg.org")))))
    secrets = output / "secrets"
    manager = manager_settings.load(secrets / "runtime-manager/runtime-manager.json")
    fetches = manager.fetches
    assert fetches is not None
    assert fetches.image == _image("crypto-base")
    assert fetches.python == "/opt/sandbox-science/bin/python"
    assert fetches.placement.runtime_class_name == "kata"
    assert fetches.placement.node_selector == {
        "test.example/compute-tier": "high",
        "kubernetes.io/arch": "amd64",
    }
    assert fetches.placement.requests.model_dump() == {
        "cpu_millicores": 100, "memory_mib": 256, "ephemeral_storage_mib": 256,
    }  # fmt: skip
    assert fetches.placement.limits.model_dump() == {
        "cpu_millicores": 1000, "memory_mib": 1024, "ephemeral_storage_mib": 512,
    }  # fmt: skip
    assert (str(fetches.ceiling_file), str(fetches.targets_file)) == (
        "/private/agent-mcp-ceiling.yaml",
        "/private/agent-mcp-targets.yaml",
    )
    assert {"agent-mcp-ceiling.yaml", "agent-mcp-targets.yaml", "manager-worker.token"} <= {
        path.name for path in (secrets / "runtime-manager").iterdir()
    }
    digest = hashlib.sha256(f"{NAMESPACE}\ndefault\n.fetches".encode()).hexdigest()[:10]
    assert fetches.claim == f"{NAME}-fetch-{digest}"
    # The pass's budget is the site's setting, in control's settings (MC-39).
    control = ControlSettings.model_validate_json((secrets / "control/control.json").read_text())
    assert control.fetch_pass_budget == 120000
    worker = load_worker(secrets / "worker/worker.toml")
    # The floor the worker compiles under is the manager's too (review L8).
    environments = worker.openshell.environments if worker.openshell else None
    assert environments is not None
    assert set(fetches.admin_hosts) == set(environments.admin_hosts)
    assert f"{NAME}-control.{NAMESPACE}.svc" in fetches.admin_hosts
    assert fetches.owner_addresses == tuple(environments.owner_addresses)
    (client,) = [client for client in worker.clients if client.name == "manager"]
    assert client.binding_only
    # Every site project, any of which the records may make a connector project (MC-27),
    # and the helper sandboxes' project.
    assert client.projects == ("crypto", "notes", "ss-helpers")
    # The bundle renders the one claim every fetch sandbox mounts, attachable for the
    # instance's OpenShell workspace, beside the anchor claims.
    items = cast(
        list[dict[str, Any]], render(load_bundle(tmp_path / "inputs/bundle.toml"))["items"]
    )
    (claim,) = [item for item in items if item["metadata"]["name"] == fetches.claim]
    assert claim["kind"] == "PersistentVolumeClaim"
    assert claim["metadata"]["namespace"] == "openshell-sandboxes"
    assert claim["metadata"]["labels"]["openshell.ai/sandbox-attachable"] == "true"
    assert claim["metadata"]["labels"]["openshell.ai/sandbox-attachable-workspace"] == "default"
    assert claim["spec"]["accessModes"] == ["ReadWriteOnce"]
    # The helper policy is one policy add --helpers takes, and the README stores it.
    text = (output / "bootstrap/helpers.yaml").read_bytes()
    found = helper_hosts(parse_policy(text, source="helpers.yaml"))
    assert (found.sources, found.auth) == (frozenset({"github.com", "codeberg.org"}), frozenset())
    readme = (output / "README.md").read_text()
    assert "--settings /private/worker.toml --helpers /dev/stdin < bootstrap/helpers.yaml" in readme
    assert "`bootstrap/helpers.yaml`: the helper policy" in readme


def test_a_site_with_fetches_and_no_source_host_says_every_fetch_waits(tmp_path):
    site, bundle = load(_fetching(tmp_path, ()))
    notices = site_notices(site, bundle)
    assert any("every managed skill source's fetch waits" in notice for notice in notices)
    output = tmp_path / "out"
    write(output, plan(site, bundle))
    found = helper_hosts(parse_policy((output / "bootstrap/helpers.yaml").read_bytes()))
    assert found.sources == frozenset()


def test_fetches_need_connectors_and_one_of_the_sites_profiles(tmp_path):
    """Without connectors the manager's worker client would bind the runtime's sandbox, so
    ``[fetches]`` needs them; its profile is one of the site's; and a site without
    ``[fetches]`` writes no helper policy and gives the manager no fetches."""
    bundle = {**bundle_values(direct=True), "fetches": {"profile": "crypto-base"}}
    path = tmp_path / "bundle.toml"
    path.write_text(toml.dumps(bundle))
    with pytest.raises(BundleError, match=r"\[fetches\] needs \[connectors\]"):
        load_bundle(path)
    for directory in ("unknown", "plain"):
        (tmp_path / directory).mkdir()
    with pytest.raises(BundleError, match="not one of the site's profiles"):
        plan(*load(_fetching(tmp_path / "unknown", profile="gpu")))
    output = generate(tmp_path / "plain", connectors=CONNECTORS)
    assert not (output / "bootstrap/helpers.yaml").exists()
    manager = json.loads((output / "secrets/runtime-manager/runtime-manager.json").read_text())
    assert "fetches" not in manager
    control = json.loads((output / "secrets/control/control.json").read_text())
    assert "fetch_pass_budget" not in control


def test_fetch_settings_the_manager_refuses_are_the_sites_refusal(tmp_path):
    """Re-review notes: a profile the site takes that the manager's fetch settings refuse,
    such as an image name past their bound, is a BundleError naming [fetches], never a
    model's error."""
    image = "ghcr.io/" + "a" * 420 + "@sha256:" + "1" * 64
    with pytest.raises(BundleError, match=r"\[fetches\] cannot make the manager's fetch"):
        plan(*load(_fetching(tmp_path, image=image)))


def test_the_helper_policy_is_checked_without_an_assert(tmp_path, monkeypatch):
    """Re-review notes: the site checks the helper policy it writes with an explicit check,
    which ``python -O`` keeps, not an assert."""
    site, bundle = load(_fetching(tmp_path))
    monkeypatch.setattr(
        kubernetes_site, "helper_hosts", lambda _: HelperHosts(frozenset(), frozenset())
    )
    with pytest.raises(BundleError, match="not the helper policy its hosts make"):
        plan(site, bundle)


def test_connectors_give_the_manager_the_registrars_key_and_control_its_public_half(tmp_path):
    """MC-19: with ``[connectors]`` the site makes the registrar's key pair at each render:
    its private half is a key of the manager's Secret and no other, its public half
    control's settings; another render makes another pair."""
    from sandbox_science.contracts import sealing
    from sandbox_science.launcher.runtime_manager.settings import RuntimeManagerSettings

    output = generate(tmp_path, connectors=CONNECTORS)
    secrets = output / "secrets"
    private = sealing.RegistrarKey.model_validate_json(
        (secrets / "runtime-manager/sealing-key.json").read_text()
    )
    control = ControlSettings.model_validate_json((secrets / "control/control.json").read_text())
    assert control.sealing is not None
    assert control.sealing == sealing.public(private)
    assert control.sealing.deployment == private.deployment
    manager = RuntimeManagerSettings.model_validate_json(
        (secrets / "runtime-manager/runtime-manager.json").read_text()
    )
    assert manager.connectors is not None
    assert str(manager.connectors.sealing_key_file) == "/private/sealing-key.json"
    holders = [
        path.relative_to(secrets).as_posix()
        for path in secrets.rglob("*")
        if path.is_file()
        and "PRIVATE KEY" in path.read_text(errors="replace")
        and "-----BEGIN PRIVATE KEY-----" in path.read_text(errors="replace")
        and private.private_key.splitlines()[1] in path.read_text(errors="replace")
    ]
    assert holders == ["runtime-manager/sealing-key.json"]
    (tmp_path / "again").mkdir()
    again = generate(tmp_path / "again", connectors=CONNECTORS) / "secrets/control/control.json"
    other = ControlSettings.model_validate_json(again.read_text())
    assert other.sealing is not None
    assert other.sealing.id != control.sealing.id


def test_a_sites_sealing_key_is_made_once_and_kept_across_renders(tmp_path):
    """MC-19: with ``sealing_key`` the first render makes the registrar's key pair in that
    file, mode 600, and later renders reuse it, so what is sealed to it stays good; without
    it the site says each render makes a new pair. A key open to other users, another
    deployment's, and the field without ``[connectors]`` are refused."""
    from sandbox_science.contracts import sealing

    key = tmp_path / "sealing-key.json"
    values = site_values(tmp_path, connectors=CONNECTORS)
    site = site_file(tmp_path, {**values, "sealing_key": str(key)})

    def rendered(output: Path) -> sealing.SealingKey:
        write(output, plan(*load(site)))
        control = output / "secrets/control/control.json"
        found = ControlSettings.model_validate_json(control.read_text()).sealing
        assert found is not None
        return found

    first = rendered(tmp_path / "first")
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    made = sealing.RegistrarKey.model_validate_json(key.read_text())
    assert first == sealing.public(made)
    assert rendered(tmp_path / "second") == first
    held = tmp_path / "second/secrets/runtime-manager/sealing-key.json"
    assert sealing.RegistrarKey.model_validate_json(held.read_text()) == made
    readme = " ".join((tmp_path / "second/README.md").read_text().split())
    assert "`secrets/runtime-manager/sealing-key.json` is the registrar's private key" in readme
    assert "delete it with the rest of this directory once the Secrets exist" in readme
    assert not [notice for notice in site_notices(*load(site)) if "sealing_key" in notice]
    unkept = tmp_path / "unkept.toml"
    unkept.write_text(toml.dumps(values))
    assert [notice for notice in site_notices(*load(unkept)) if "without sealing_key" in notice]

    key.chmod(0o640)
    with pytest.raises(BundleError, match="open to other users"):
        plan(*load(site))
    key.chmod(0o600)
    key.write_text(sealing.generate("elsewhere/other").model_dump_json())
    with pytest.raises(BundleError, match="the key of elsewhere/other, not of"):
        plan(*load(site))
    key.write_text('{"deployment": "test-not-a-key"}')
    with pytest.raises(BundleError, match="not the registrar's key"):
        plan(*load(site))
    (tmp_path / "plain").mkdir()
    plain = site_values(tmp_path / "plain")
    with pytest.raises(BundleError, match=r"for a bundle with \[connectors\] only"):
        plan(*load(site_file(tmp_path / "plain", {**plain, "sealing_key": str(key)})))


def test_auth_hosts_are_the_helper_policys_auth_rules_and_need_fetches(tmp_path):
    """MC-35, MC-52: ``[mcp_direct] auth_hosts`` writes the first helper policy's HTTPS
    ``GET`` and ``POST`` rules for the auth sandboxes beside the skill sources' git rules;
    a host is one kind's; and auth hosts need ``[fetches]``, whose helper sandboxes the auth
    jobs run in."""
    path = _fetching(tmp_path, ("github.com",))
    bundle = tomllib.loads((tmp_path / "inputs" / "bundle.toml").read_text())
    bundle["mcp_direct"] = {**bundle["mcp_direct"], "auth_hosts": ["auth.example.org"]}
    (tmp_path / "inputs" / "bundle.toml").write_text(toml.dumps(bundle))
    output = tmp_path / "out"
    write(output, plan(*load(path)))
    found = helper_hosts(parse_policy((output / "bootstrap/helpers.yaml").read_bytes()))
    assert (found.sources, found.auth) == (
        frozenset({"github.com"}), frozenset({"auth.example.org"}),
    )  # fmt: skip
    both = {**bundle["mcp_direct"], "auth_hosts": ["github.com"]}
    (tmp_path / "inputs" / "bundle.toml").write_text(toml.dumps({**bundle, "mcp_direct": both}))
    with pytest.raises(BundleError, match="skill source and an auth host"):
        plan(*load(path))
    alone = {**bundle_values(connectors=CONNECTORS)}
    alone["mcp_direct"] = {**alone["mcp_direct"], "auth_hosts": ["auth.example.org"]}
    single = tmp_path / "alone.toml"
    single.write_text(toml.dumps(alone))
    with pytest.raises(BundleError, match=r"auth_hosts needs \[fetches\]"):
        load_bundle(single)
