# SPDX-License-Identifier: MIT
"""Offline boundary tests: no credentials, cluster access, agent containers or publication."""

from __future__ import annotations

import hashlib
import json
import re
import runpy
import stat
import tomllib
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from sandbox_science.contracts import openshell_host_keys
from sandbox_science.launcher import toml, unit
from sandbox_science.launcher.kubernetes_bundle import (
    RUNTIME_CLAIM,
    SERVICE_ACCOUNT,
    anchor_claims,
    notices,
    render,
)
from sandbox_science.launcher.kubernetes_cli import main, write_bundle
from sandbox_science.launcher.kubernetes_config import (
    RUNTIME_VOLUME_POLICY_MESSAGE,
    BundleConfig,
    BundleError,
    load,
    projected_files,
    skipped_checks,
)
from sandbox_science.launcher.runtime_manager.records import PROVIDER_DIRECTORY, PROVIDER_REFRESH
from sandbox_science.launcher.runtime_manager.settings import (
    DEFAULT_STATE,
    ManagerOpenShell,
    ManagerVolumes,
)
from sandbox_science.launcher.runtime_manager.settings import (
    SERVICE_ACCOUNT as MANAGER_SERVICE_ACCOUNT,
)

from .cluster_support import POLICY_MESSAGE as FAKE_POLICY_MESSAGE


def values() -> dict:
    return {
        "name": "research",
        "namespace": "research-test",
        "models": {
            role: {"alias": f"research-{role}"} for role in ("main", "delegated", "reviewer")
        },
        "images": {
            role: f"ghcr.io/test/{role}@sha256:{hashlib.sha256(role.encode()).hexdigest()}"
            for role in ("app", "worker")
        },
        "app": {"architecture": "arm64", "storage_gib": 10},
        "pool": {"architecture": "amd64", "storage_gib": 20, "storage_class": "test-block"},
        "runtime_manager": {
            "architecture": "arm64",
            "storage_gib": 1,
            "storage_class": "test-block",
            "openshell_gateway": "test-gateway",
        },
        "secrets": {
            role: {"name": f"test-{role.replace('_', '-')}"}
            for role in ("control", "workspace", "worker", "middleware", "runtime_manager")
        },
        "network": {
            "dns": {
                "namespace_labels": {"kubernetes.io/metadata.name": "kube-system"},
                "pod_labels": {"k8s-app": "kube-dns"},
            },
            "runtimes": [
                {
                    "namespace_labels": {"kubernetes.io/metadata.name": "runtime"},
                    "pod_labels": {
                        "openshell.ai/component": "supervisor",
                        "openshell.ai/gateway-id": "test-gateway-id",
                    },
                }
            ],
            "supervisors": [{"cidr": "192.0.2.15/32"}],
            "gateway": {
                "peer": {
                    "namespace_labels": {"kubernetes.io/metadata.name": "openshell"},
                    "pod_labels": {"app.kubernetes.io/name": "openshell-gateway"},
                },
                "ports": [8080],
            },
            "app_egress": [{"peer": {"cidr": "192.0.2.20/32"}, "ports": [443]}],
        },
    }


def configured(data: dict | None = None) -> BundleConfig:
    return BundleConfig.model_validate_json(json.dumps(values() if data is None else data))


def objects(config: BundleConfig | None = None) -> list[dict]:
    return json.loads(json.dumps(render(config or configured())))["items"]


def test_only_trusted_singletons_and_retained_block_claims():
    items = objects()
    assert {item["kind"] for item in items} == {
        "ConfigMap",
        "Deployment",
        "PersistentVolumeClaim",
        "Service",
        "NetworkPolicy",
    }
    deployments = [item for item in items if item["kind"] == "Deployment"]
    assert len(deployments) == 3
    for deployment in deployments:
        assert deployment["spec"]["replicas"] == 1
        assert deployment["spec"]["strategy"] == {"type": "Recreate"}
        pod = deployment["spec"]["template"]["spec"]
        assert pod["automountServiceAccountToken"] is False
        assert pod["enableServiceLinks"] is False
        assert "serviceAccountName" not in pod
        assert pod["securityContext"]["fsGroup"] == 1000
        for container in pod["containers"] + pod["initContainers"]:
            security = container["securityContext"]
            assert security["readOnlyRootFilesystem"] is True
            assert security["allowPrivilegeEscalation"] is False
            assert security["capabilities"] == {"drop": ["ALL"]}
            assert security["runAsUser"] == 1000
            assert security["seccompProfile"] == {"type": "RuntimeDefault"}
            assert set(container["resources"]["limits"]) == {"cpu", "memory", "ephemeral-storage"}
            assert "agent" not in container["command"][0]
    assert deployments[0]["spec"]["template"]["spec"]["nodeSelector"] == {
        "kubernetes.io/arch": "arm64"
    }
    assert deployments[1]["spec"]["template"]["spec"]["nodeSelector"] == {
        "kubernetes.io/arch": "amd64"
    }
    assert deployments[2]["spec"]["template"]["spec"]["nodeSelector"] == {
        "kubernetes.io/arch": "arm64"
    }
    claims = [item for item in items if item["kind"] == "PersistentVolumeClaim"]
    assert len(claims) == 3
    assert all(item["spec"]["accessModes"] == ["ReadWriteOnce"] for item in claims[:2])
    assert all("ownerReferences" not in item["metadata"] for item in claims)
    assert "storageClassName" not in claims[0]["spec"]
    assert claims[1]["spec"]["storageClassName"] == "test-block"


def pool_containers(data: dict | None = None) -> dict[str, dict]:
    items = objects(configured(data))
    pool = next(
        item
        for item in items
        if item["kind"] == "Deployment" and item["metadata"]["name"] == "research-pool"
    )
    return {c["name"]: c for c in pool["spec"]["template"]["spec"]["containers"]}


def with_cache() -> dict:
    data = values()
    data["secrets"]["cache"] = {"name": "test-cache"}
    data["network"]["sandboxes"] = [
        {
            "namespace_labels": {"kubernetes.io/metadata.name": "workloads"},
            "pod_labels": {
                "openshell.ai/component": "supervisor",
                "openshell.ai/gateway-id": "test-gateway-id",
            },
        }
    ]
    return data


def test_pool_services_run_the_unit_entry_point_on_one_config_each_in_its_container():
    for data, services in (
        (None, ["worker", "middleware"]),
        (with_cache(), ["worker", "middleware", "cache"]),
    ):
        containers = pool_containers(data)
        assert list(containers) == services
        for name, container in containers.items():
            assert container["command"] == [
                "sandbox-science-unit",
                "serve",
                "--config",
                "/etc/sandbox-science/unit.toml",
                "--only",
                name,
            ]
            mount = next(m for m in container["volumeMounts"] if m["name"] == "unit-config")
            assert mount == {
                "name": "unit-config",
                "mountPath": "/etc/sandbox-science",
                "readOnly": True,
            }
            # The services' own commands and settings paths are the unit's to run.
            assert "--settings" not in container["command"]


def unit_toml(data: dict | None = None) -> dict:
    items = objects(configured(data))
    config_map = next(item for item in items if item["kind"] == "ConfigMap")
    assert config_map["metadata"]["name"] == "research-pool-unit"
    assert list(config_map["data"]) == ["unit.toml"]
    return tomllib.loads(config_map["data"]["unit.toml"])


def test_pool_unit_config_names_each_projected_settings_file_in_the_local_shape():
    assert unit_toml() == {
        "unit": {
            "pass_env": {
                "worker": ["AWS_EC2_METADATA_DISABLED", "HOME", "PYTHONDONTWRITEBYTECODE"],
                "middleware": ["AWS_EC2_METADATA_DISABLED", "HOME", "PYTHONDONTWRITEBYTECODE"],
            }
        },
        "worker": {"settings_file": "/private/worker.toml"},
        "middleware": {"settings_file": "/private/middleware.toml"},
    }
    cached = unit_toml(with_cache())
    assert cached["cache"] == {"settings_file": "/private/cache.toml"}
    assert set(cached["unit"]["pass_env"]) == {"worker", "middleware", "cache"}


def test_pool_unit_config_passes_a_service_the_variables_its_container_has():
    data = values()
    data["worker"] = {"environment": {"AWS_REGION": "us-east-1"}}
    passed = unit_toml(data)["unit"]["pass_env"]
    assert "AWS_REGION" in passed["worker"]
    assert "AWS_REGION" not in passed["middleware"]
    # The container still has its variables, which the unit would otherwise not hand on.
    worker = pool_containers(data)["worker"]
    assert {"name": "AWS_REGION", "value": "us-east-1"} in worker["env"]


def test_pool_unit_config_is_a_valid_unit_config_for_every_container(tmp_path: Path):
    """The renderer's file loads in the unit for each ``--only`` with only that service's
    settings present, as in the container, and as a whole when all three are."""
    data = with_cache()
    text = next(i for i in objects(configured(data)) if i["kind"] == "ConfigMap")["data"][
        "unit.toml"
    ]
    config = tmp_path / "unit.toml"
    config.write_text(text)
    settings = {
        "worker": 'listen = "0.0.0.0:8100"\n',
        "middleware": 'listen = "0.0.0.0:50051"\n',
        "cache": 'listen = "0.0.0.0:8090"\n',
    }
    # /private is the container's; the unit reads the file the config names.
    private = tmp_path / "private"
    private.mkdir()
    rewritten = text.replace("/private", str(private))
    config.write_text(rewritten)
    for name, body in settings.items():
        (private / f"{name}.toml").write_text(body)
        loaded = unit.load(config, only=[name])
        assert list(loaded.services) == [name]
        (private / f"{name}.toml").unlink()
    for name, body in settings.items():
        (private / f"{name}.toml").write_text(body)
    assert list(unit.load(config).services) == ["cache", "middleware", "worker"]


def test_credentials_projected_only_to_init_and_each_service_has_private_volume():
    for item in objects():
        if item["kind"] != "Deployment":
            continue
        pod = item["spec"]["template"]["spec"]
        source_names = {volume["name"] for volume in pod["volumes"] if "secret" in volume}
        for volume in pod["volumes"]:
            if "secret" in volume:
                assert volume["secret"]["defaultMode"] == 0o444
            if volume["name"] == "runtime-credentials":
                assert volume["emptyDir"] == {"medium": "Memory", "sizeLimit": "1Mi"}
            elif volume["name"].endswith("credentials"):
                assert volume["emptyDir"] == {"medium": "Memory", "sizeLimit": "4Mi"}
        private_names = []
        for container in pod["containers"]:
            assert not source_names.intersection(
                mount["name"] for mount in container["volumeMounts"]
            )
            private = next(
                mount for mount in container["volumeMounts"] if mount["mountPath"] == "/private"
            )
            assert private["readOnly"] is True
            private_names.append(private["name"])
        assert len(set(private_names)) == len(private_names)
        for init in pod["initContainers"]:
            if init["name"] == "initialize-state":
                assert init["command"] == [
                    "python3",
                    "-I",
                    "/usr/local/libexec/sandbox-science/initialize-state.py",
                ]
                assert init["volumeMounts"] == [
                    {"name": "data", "mountPath": "/var/lib/sandbox-science"}
                ]
                assert init["args"][:2] == ["--root", "/var/lib/sandbox-science"]
                continue
            assert init["command"] == [
                "python3",
                "-I",
                "/usr/local/libexec/sandbox-science/copy-credentials.py",
            ]
            pairs = json.loads(init["args"][-1])
            if init["name"] == "copy-runtime-manager":
                assert all(
                    source == destination or destination.startswith("xdg/openshell/")
                    for source, destination in pairs
                )
            else:
                assert all(source == destination for source, destination in pairs)
            assert len(pairs) <= 32


def test_workspace_loopback_only_and_health_does_not_require_runtime_token():
    items = objects()
    assert {item["spec"]["ports"][0]["port"] for item in items if item["kind"] == "Service"} == {
        8443,
        8100,
        50051,
    }
    app = next(
        item
        for item in items
        if item["kind"] == "Deployment" and item["metadata"]["name"] == "research-app"
    )
    control, workspace = app["spec"]["template"]["spec"]["containers"]
    assert control["readinessProbe"]["httpGet"] == {
        "path": "/ready",
        "port": 8443,
        "scheme": "HTTPS",
    }
    assert control["livenessProbe"]["httpGet"]["path"] == "/live"
    assert "httpHeaders" not in control["readinessProbe"]["httpGet"]
    assert "127.0.0.1:8200" in workspace["command"]
    assert "127.0.0.1:8201" in workspace["command"]
    assert "https://research-worker.research-test.svc:8100" in workspace["command"]
    assert "--allow-remote" not in workspace["command"]
    assert "--worker-ca-file" in workspace["command"]


def test_control_has_half_an_hour_to_start_before_liveness_is_checked():
    """Control listens once its store is at the new schema: a migration at an upgrade, which
    took the liveness probe's 30 seconds and more on atlas-test (2026-12-16), must not be
    ended and started again by it."""
    deployments = [item for item in objects() if item["kind"] == "Deployment"]
    (app,) = [item for item in deployments if item["metadata"]["name"] == "research-app"]
    control, workspace = app["spec"]["template"]["spec"]["containers"]
    live = {"path": "/live", "port": 8443, "scheme": "HTTPS"}
    start = control["startupProbe"]
    assert start["httpGet"] == live
    assert start["periodSeconds"] * start["failureThreshold"] == 1800
    assert control["livenessProbe"] == {
        "httpGet": live,
        "initialDelaySeconds": 10,
        "periodSeconds": 10,
    }
    assert control["readinessProbe"]["periodSeconds"] == 5
    assert not {"startupProbe", "livenessProbe", "readinessProbe"} & workspace.keys()
    # A rollout waits out that start, and the Pod's scheduling and pulls besides.
    assert app["spec"]["progressDeadlineSeconds"] >= 1800 + 600
    assert [d for d in deployments if "progressDeadlineSeconds" in d["spec"]] == [app]


def test_default_deny_explicit_peers_and_no_wildcard_egress():
    policies = [item for item in objects() if item["kind"] == "NetworkPolicy"]
    deny = policies[0]["spec"]
    assert deny["policyTypes"] == ["Ingress", "Egress"]
    assert deny["ingress"] == deny["egress"] == []
    app = policies[1]["spec"]
    pool = policies[2]["spec"]
    assert app["ingress"][0]["ports"] == [{"protocol": "TCP", "port": 8443}]
    assert pool["ingress"][1]["from"][0] == {"ipBlock": {"cidr": "192.0.2.15/32"}}
    assert app["egress"][1] == {
        "to": [{"ipBlock": {"cidr": "192.0.2.20/32"}}],
        "ports": [{"protocol": "TCP", "port": 443}],
    }
    assert not any(rule == {} for policy in policies for rule in policy["spec"]["egress"])
    assert "0.0.0.0/0" not in json.dumps(policies)
    assert "::/0" not in json.dumps(policies)


@pytest.mark.parametrize(
    "pod_labels",
    [
        {"role": "sandbox"},
        {"openshell.ai/component": "workload", "openshell.ai/gateway-id": "test-gateway-id"},
        {"openshell.ai/component": "supervisor"},
    ],
)
def test_cache_peers_select_supervisor_pods_of_one_gateway(pod_labels):
    # A research sandbox's traffic to the cache leaves through its supervisor Pod, so a
    # selector for anything else admits Pods that never carry it, or every gateway's.
    data = with_cache()
    data["network"]["sandboxes"] = [
        {"namespace_labels": {"kubernetes.io/metadata.name": "workloads"}, "pod_labels": pod_labels}
    ]
    with pytest.raises(ValidationError, match="sandbox peers select OpenShell supervisor Pods"):
        configured(data)
    data["network"]["sandboxes"] = [{"cidr": "192.0.2.16/32"}]
    assert configured(data).network.sandboxes[0].cidr == "192.0.2.16/32"


def test_optional_cache_requires_sandbox_scope_and_adds_only_cache_flow():
    data = values()
    data["secrets"]["cache"] = {"name": "test-cache"}
    with pytest.raises(ValidationError, match="package cache"):
        configured(data)
    data["network"]["sandboxes"] = [
        {
            "namespace_labels": {"kubernetes.io/metadata.name": "workloads"},
            "pod_labels": {
                "openshell.ai/component": "supervisor",
                "openshell.ai/gateway-id": "test-gateway-id",
            },
        }
    ]
    items = objects(configured(data))
    assert (
        next(item for item in items if item["metadata"]["name"] == "research-cache")["spec"][
            "ports"
        ][0]["port"]
        == 8090
    )
    pool = next(
        item
        for item in items
        if item["kind"] == "Deployment" and item["metadata"]["name"] == "research-pool"
    )
    assert {container["name"] for container in pool["spec"]["template"]["spec"]["containers"]} == {
        "worker",
        "middleware",
        "cache",
    }
    init = pool["spec"]["template"]["spec"]["initContainers"][0]
    assert init["name"] == "initialize-state"
    assert init["args"][-1] == "--package-cache"


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("images", "app"), "ghcr.io/test/app:latest"),
        (("images", "worker"), "ghcr.io/test/worker@sha256:" + "0" * 64),
        (("images", "app"), "registry.example/app@sha256:" + "f" * 64),
        (("namespace",), "Bad Namespace"),
        (("app", "architecture"), "aarch64"),
        (("pool", "storage_gib"), 0),
        (("pool", "storage_class"), "nfs/path"),
        (("control",), {"cpu_limit_millis": 1}),
        (("worker",), {"scratch_mib": 2048}),
        (("workspace",), {"memory_limit_mib": "1024"}),
        (("network", "dns"), {}),
        (("network", "dns"), {"cidr": "0.0.0.0/0"}),
        (("network", "dns"), {"cidr": "::/0"}),
        (("network", "dns"), {"cidr": "192.0.2.5/24"}),
        (("network", "dns"), {"cidr": "192.0.2.5/32", "pod_labels": {"role": "dns"}}),
        (("network", "dns"), {"namespace_labels": {"bad key": "value"}}),
        (("network", "app_egress"), [{"peer": {"cidr": "192.0.2.1/32"}, "ports": [0]}]),
        (("network", "runtimes"), []),
        (("secrets", "control", "extra_files"), ["../key"]),
        (("secrets", "control", "extra_files"), ["key", "key"]),
        (("secrets", "control", "extra_files"), ["x" + str(index) for index in range(25)]),
        (("unexpected",), "test-secret-should-not-be-accepted"),
    ],
)
def test_rejects_unsafe_or_ambiguous_configuration(path, value):
    data = values()
    target = data
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises(ValidationError):
        configured(data)


def test_template_requires_real_image_pins_and_loading_is_bounded(tmp_path):
    example = Path(__file__).resolve().parents[3] / "examples/kubernetes-bundle.toml"
    with pytest.raises(BundleError, match="required fields"):
        load(example)
    config = tmp_path / "oversize.toml"
    config.write_bytes(b"x" * 65537)
    with pytest.raises(BundleError, match="64 KiB"):
        load(config)


def test_cli_deterministic_private_output_no_overwrite_or_secret_access(tmp_path, capsys):
    example = Path(__file__).resolve().parents[3] / "examples/kubernetes-bundle.toml"
    text = example.read_text()
    for role in ("app", "worker"):
        digest = hashlib.sha256(role.encode()).hexdigest()
        line = f'{role} = "ghcr.io/test/{role}@sha256:{digest}"'
        text = text.replace(
            f'# {role} = "YOUR_REGISTRY/trusted-{role}@sha256:YOUR_VERIFIED_DIGEST"', line
        )
    config = tmp_path / "private.toml"
    config.write_text(text)
    output = tmp_path / "bundle.json"
    assert main(["check", "--config", str(config)]) == 0
    assert main(["render", "--config", str(config), "--output", str(output)]) == 0
    original = output.read_bytes()
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    other = tmp_path / "other.json"
    assert main(["render", "--config", str(config), "--output", str(other)]) == 0
    assert other.read_bytes() == original
    assert main(["render", "--config", str(config), "--output", str(output)]) == 1
    assert output.read_bytes() == original
    assert not list(tmp_path.glob(".kubernetes-*"))
    assert "no overwrite" in capsys.readouterr().err


def test_invalid_config_does_not_echo_sensitive_input_or_create_output(tmp_path, capsys):
    config = tmp_path / "bad.toml"
    config.write_text('name = "test-secret-input-must-not-leak"\nunknown = "test-secret-value"')
    output = tmp_path / "bundle.json"
    assert main(["render", "--config", str(config), "--output", str(output)]) == 1
    assert "test-secret" not in capsys.readouterr().err
    assert not output.exists()


CLUSTER = {
    "pod_cidrs": ["10.42.0.0/16", "fd00:42::/56"],
    "service_cidrs": ["10.43.0.0/16"],
    "api_server": "192.0.2.50",
}
"""A dual-stack cluster's own ranges, made up for the tests."""


def with_network(**changes: object) -> dict:
    data = values()
    data["network"].update(changes)
    return data


def test_owner_addresses_take_their_canonical_form():
    config = configured(with_network(owner_addresses=["2001:DB8:5::/48", "198.51.100.7"]))
    assert config.network.owner_addresses == ("2001:db8:5::/48", "198.51.100.7/32")
    assert configured().network.owner_addresses == ()


@pytest.mark.parametrize(
    "address", ["owner.example.org", "198.51.100.7/24", "0.0.0.0/0", "fe80::1%eth0"]
)
def test_an_owner_address_is_an_address_or_a_canonical_cidr_and_its_error_names_no_value(
    tmp_path, address
):
    config = tmp_path / "deployment.toml"
    config.write_text(toml.dumps(with_network(owner_addresses=["198.51.100.8", address])))
    with pytest.raises(BundleError, match=r"network\.owner_addresses\.1: use an IP address") as e:
        load(config)
    assert address not in str(e.value)


@pytest.mark.parametrize(
    ("key", "cidr", "where"),
    [
        ("app_egress", "10.42.7.0/24", "network.cluster.pod_cidrs[0]"),
        ("app_egress", "10.0.0.0/8", "network.cluster.pod_cidrs[0]"),
        ("pool_egress", "fd00:42:0:1::/64", "network.cluster.pod_cidrs[1]"),
        ("pool_egress", "10.43.0.1/32", "network.cluster.service_cidrs[0]"),
        ("app_egress", "192.0.2.50/32", "network.cluster.api_server"),
    ],
)
def test_an_egress_cidr_overlapping_the_clusters_own_ranges_is_refused(tmp_path, key, cidr, where):
    entry = {"peer": {"cidr": cidr}, "ports": [443]}
    data = with_network(cluster=CLUSTER, **{key: [entry]})
    with pytest.raises(ValidationError, match="overlaps"):
        configured(data)
    config = tmp_path / "deployment.toml"
    config.write_text(toml.dumps(data))
    with pytest.raises(BundleError) as refused:
        load(config)
    assert f"network.{key}[0].peer.cidr overlaps {where}" in str(refused.value)
    assert cidr not in str(refused.value)


def test_egress_outside_the_clusters_ranges_passes_and_nothing_is_skipped():
    data = with_network(
        cluster=CLUSTER,
        pool_egress=[
            {"peer": {"cidr": "192.0.2.51/32"}, "ports": [443]},
            {"peer": {"cidr": "2001:db8:7::/48"}, "ports": [443]},
            {"peer": {"namespace_labels": {"kubernetes.io/metadata.name": "garage"}}, "ports": [1]},
        ],
    )
    assert skipped_checks(configured(data)) == ()


def test_without_the_clusters_ranges_the_overlap_check_is_skipped_and_said(tmp_path, capsys):
    data = with_network(app_egress=[{"peer": {"cidr": "10.42.7.0/24"}, "ports": [443]}])
    assert skipped_checks(configured(data))
    config = tmp_path / "deployment.toml"
    config.write_text(toml.dumps(data))
    assert main(["check", "--config", str(config)]) == 0
    assert "skipped: egress CIDRs not checked" in capsys.readouterr().out
    config.write_text(toml.dumps(with_network(cluster=CLUSTER)))
    assert main(["check", "--config", str(config)]) == 0
    assert "skipped" not in capsys.readouterr().out


def test_output_symlink_is_never_followed(tmp_path):
    real = tmp_path / "real"
    real.write_bytes(b"preserve")
    linked = tmp_path / "linked"
    linked.symlink_to(real)
    with pytest.raises(FileExistsError):
        write_bundle(linked, b"replace")
    assert real.read_bytes() == b"preserve"


def test_standard_sdk_paths_are_role_scoped_and_rendered_without_credential_contents():
    data = values()
    for role, profile in (("control", "artifact-writer"), ("workspace", "artifact-reader")):
        data["secrets"][role]["extra_files"] = ["s3-credentials", "s3-config", "s3-ca.crt"]
        data[role] = {
            "environment": {
                "AWS_SHARED_CREDENTIALS_FILE": "/private/s3-credentials",
                "AWS_CONFIG_FILE": "/private/s3-config",
                "AWS_CA_BUNDLE": "/private/s3-ca.crt",
                "AWS_REGION": "us-east-1",
                "AWS_PROFILE": profile,
            }
        }
    data["worker"] = {
        "environment": {
            "HOME": "/var/lib/sandbox-science/worker-home",
            "XDG_CONFIG_HOME": "/var/lib/sandbox-science/worker-config",
        }
    }
    deployments = [item for item in objects(configured(data)) if item["kind"] == "Deployment"]
    for deployment in deployments:
        for container in deployment["spec"]["template"]["spec"]["containers"]:
            environment = {item["name"]: item["value"] for item in container["env"]}
            assert environment["AWS_EC2_METADATA_DISABLED"] == "true"
            role = container["name"]
            if role in ("control", "workspace"):
                assert environment["AWS_SHARED_CREDENTIALS_FILE"] == "/private/s3-credentials"
                expected = "artifact-writer" if role == "control" else "artifact-reader"
                assert environment["AWS_PROFILE"] == expected
            elif role == "worker":
                assert environment["HOME"] == "/var/lib/sandbox-science/worker-home"
                assert environment["XDG_CONFIG_HOME"] == "/var/lib/sandbox-science/worker-config"
                assert "AWS_SHARED_CREDENTIALS_FILE" not in environment
            else:
                assert "AWS_PROFILE" not in environment
    assert "test-secret" not in json.dumps(deployments)


@pytest.mark.parametrize(
    ("role", "environment"),
    [
        ("control", {"AWS_SHARED_CREDENTIALS_FILE": "/private/not-projected"}),
        ("workspace", {"AWS_CONFIG_FILE": "/private/control.json"}),
        ("control", {"AWS_CA_BUNDLE": "/etc/ssl/private/ca.crt"}),
        ("control", {"AWS_SHARED_CREDENTIALS_FILE": "/private/../worker-token"}),
        ("worker", {"AWS_ACCESS_KEY_ID": "test-secret-key"}),
        ("worker", {"AWS_SECRET_ACCESS_KEY": "test-secret-value"}),
        ("worker", {"AWS_SESSION_TOKEN": "test-secret-token"}),
        ("worker", {"AWS_EC2_METADATA_DISABLED": "false"}),
        ("worker", {"AWS_PROFILE": "test\nprofile"}),
        ("worker", {"AWS_REGION": "x" * 65}),
        ("worker", {"HOME": "/var/lib/sandbox-science/control-home"}),
        ("worker", {"HOME": "/root"}),
        ("worker", {"XDG_CONFIG_HOME": "/private"}),
        ("worker", {"PYTHONPATH": "/private/code"}),
        ("worker", {"LD_PRELOAD": "/private/test.so"}),
        ("worker", {"HTTPS_PROXY": "https://192.0.2.1"}),
        ("worker", {"NODE_TLS_REJECT_UNAUTHORIZED": "0"}),
        ("cache", {"AWS_REGION": "us-east-1"}),
    ],
)
def test_rejects_secret_environment_bypass_or_unprojected_files(role, environment):
    data = values()
    data[role] = {"environment": environment}
    with pytest.raises(ValidationError):
        configured(data)


def test_standard_shared_credential_provider_can_read_an_explicit_private_file(tmp_path):
    session_module = pytest.importorskip("botocore.session")
    credentials = tmp_path / "s3-credentials"
    credentials.write_text(
        "[artifact-reader]\naws_access_key_id=test-secret-access\n"
        "aws_secret_access_key=test-secret-value\n"
    )
    session = session_module.Session(profile="artifact-reader")
    session.set_config_variable("credentials_file", str(credentials))
    session.set_config_variable("config_file", str(tmp_path / "absent-config"))
    provider = session.get_component("credential_provider").get_provider("shared-credentials-file")
    loaded = provider.load()
    assert loaded.method == "shared-credentials-file"
    assert loaded.access_key == "test-secret-access"


def test_workspace_role_catalog_defaults_and_explicit_efforts_reach_cli():
    data = values()
    data["models"]["delegated"]["effort"] = "high"
    items = objects(configured(data))
    app = next(
        item
        for item in items
        if item["kind"] == "Deployment" and item["metadata"]["name"] == "research-app"
    )
    workspace = next(
        item
        for item in app["spec"]["template"]["spec"]["containers"]
        if item["name"] == "workspace"
    )
    command = workspace["command"]
    # The catalog names no API: the run service chooses each from the gateway (CM-41).
    assert command.count("--agent-model") == 3
    assert command.count("--agent-api") == 0
    assert "main=research-main" in command
    assert "delegated=research-delegated" in command
    assert "reviewer=research-reviewer" in command
    assert "main=max" in command
    # Its API is the run service's choice: on Messages the research role takes high.
    on_messages = [
        command[i + 1] for i, flag in enumerate(command) if flag == "--agent-messages-effort"
    ]
    assert on_messages == ["main=high"]  # delegated set its own; the reviewer's is the same
    assert "delegated=high" in command
    assert "reviewer=medium" in command
    assert "--api-key-file" not in command
    assert "--model-url" not in command


def test_shared_alias_has_one_adapter_and_messages_take_the_same_efforts():
    data = values()
    data["models"] = {
        "main": {"alias": "research-shared", "api": "messages"},
        "delegated": {"alias": "research-shared", "api": "messages", "effort": "high"},
    }
    arguments = configured(data).models.workspace_arguments()
    assert arguments.count("--agent-api") == 1
    assert "research-shared=messages" in arguments
    # A research role on Messages defaults to high, not max; an explicit effort wins.
    assert "main=high" in arguments
    assert "delegated=high" in arguments
    assert "--agent-messages-effort" not in arguments
    assert not any(argument.startswith("reviewer=") for argument in arguments)


@pytest.mark.parametrize(
    "alias", ["research=main", "-research-main", "research\0main", "research\nmain"]
)
def test_catalog_alias_must_roundtrip_through_workspace_cli_arguments(alias):
    data = values()
    data["models"]["main"]["alias"] = alias
    with pytest.raises(ValidationError, match="CLI delimiters"):
        configured(data)


@pytest.mark.parametrize(
    "models",
    [
        None,
        {},
        {"main": {"alias": "research-main"}},
        {"main": {"alias": ""}, "delegated": {"alias": "research-delegated"}},
        {
            "main": {"alias": "research-main", "api": "unknown"},
            "delegated": {"alias": "research-delegated"},
        },
        {
            "main": {"alias": "research-shared", "api": "messages"},
            "delegated": {"alias": "research-shared"},
        },
        {
            "main": {"alias": "research-shared", "api": "chat"},
            "delegated": {"alias": "research-shared", "api": "responses"},
        },
        {
            "main": {"alias": "research-main", "effort": "MAX"},
            "delegated": {"alias": "research-delegated"},
        },
        {
            "main": {"alias": "research-main"},
            "delegated": {"alias": "research-delegated"},
            "endpoint": "https://192.0.2.1",
        },
    ],
)
def test_role_catalog_rejects_missing_roles_incompatible_adapters_and_untyped_fields(models):
    data = values()
    data["models"] = models
    with pytest.raises(ValidationError):
        configured(data)


def named(items: list[dict], kind: str, name: str) -> dict:
    return next(item for item in items if item["kind"] == kind and item["metadata"]["name"] == name)


def pod(items: list[dict], component: str) -> dict:
    return named(items, "Deployment", f"research-{component}")["spec"]["template"]["spec"]


GATEWAY_KEYS = {
    "active-gateway",
    "gateway-metadata.json",
    "gateway-ca.crt",
    "gateway-tls.crt",
    "gateway-tls.key",
}


def test_runtime_manager_is_a_confined_singleton_without_listener_or_probes():
    items = objects()
    deployment = named(items, "Deployment", "research-runtime-manager")
    assert deployment["spec"]["replicas"] == 1
    assert deployment["spec"]["strategy"] == {"type": "Recreate"}
    spec = pod(items, "runtime-manager")
    assert spec["automountServiceAccountToken"] is False
    assert spec["nodeSelector"] == {"kubernetes.io/arch": "arm64"}
    (manager,) = spec["containers"]
    assert manager["image"] == values()["images"]["app"]
    assert manager["command"] == ["sandbox-science-runtime-manager", "serve"]
    assert not {"ports", "readinessProbe", "livenessProbe", "startupProbe"} & manager.keys()
    environment = {item["name"]: item["value"] for item in manager["env"]}
    assert environment["SANDBOX_SCIENCE_RUNTIME_MANAGER_SETTINGS"] == (
        "/private/runtime-manager.json"
    )
    assert manager["securityContext"]["readOnlyRootFilesystem"] is True
    assert manager["securityContext"]["runAsUser"] == 1000
    assert manager["resources"]["limits"] == {
        "cpu": "1000m",
        "memory": "1024Mi",
        "ephemeral-storage": "1024Mi",
    }
    mounts = {mount["mountPath"]: mount for mount in manager["volumeMounts"]}
    assert mounts["/var/lib/sandbox-science"]["name"] == "data"
    assert mounts["/private"]["readOnly"] is True
    volumes = {volume["name"]: volume for volume in spec["volumes"]}
    # The runtime token passes through /tmp before upload: never node disk.
    assert volumes[mounts["/tmp"]["name"]]["emptyDir"] == {"medium": "Memory", "sizeLimit": "128Mi"}
    assert volumes["data"]["persistentVolumeClaim"]["claimName"] == "research-runtime-manager-data"
    initialize = spec["initContainers"][0]
    assert initialize["args"] == [
        "--root",
        "/var/lib/sandbox-science",
        "--component",
        "runtime-manager",
    ]
    assert not any(
        item["kind"] == "Service" and "manager" in item["metadata"]["name"] for item in items
    )
    claim = named(items, "PersistentVolumeClaim", "research-runtime-manager-data")
    # A second manager Pod, even on the same node, can never mount the state directory.
    assert claim["spec"]["accessModes"] == ["ReadWriteOncePod"]
    assert claim["spec"]["storageClassName"] == "test-block"
    assert claim["spec"]["resources"]["requests"]["storage"] == "1Gi"


def test_runtime_manager_architecture_and_capacity_are_configurable():
    data = values()
    data["runtime_manager"] |= {"architecture": "amd64", "memory_limit_mib": 512, "scratch_mib": 64}
    data["runtime_manager"].pop("storage_class")
    items = objects(configured(data))
    spec = pod(items, "runtime-manager")
    assert spec["nodeSelector"] == {"kubernetes.io/arch": "amd64"}
    assert spec["containers"][0]["resources"]["limits"]["memory"] == "512Mi"
    claim = named(items, "PersistentVolumeClaim", "research-runtime-manager-data")
    assert "storageClassName" not in claim["spec"]


def test_only_the_manager_projects_the_gateway_profile_into_its_cli_tree():
    items = objects()
    projected: dict[str, set[str]] = {}
    for component in ("app", "pool", "runtime-manager"):
        for volume in pod(items, component)["volumes"]:
            if "secret" in volume:
                keys = {item["key"] for item in volume["secret"]["items"]}
                projected[volume["secret"]["secretName"]] = keys
                if component != "runtime-manager":
                    assert not keys & (GATEWAY_KEYS | {"manager-control.token", "model.key"})
    assert projected["test-runtime-manager"] == GATEWAY_KEYS | {
        "runtime-manager.json",
        "control-models.json",
        "manager-control.token",
        "model.key",
        "control-ca.crt",
    }
    assert "test-runtime-manager" not in json.dumps(
        [pod(items, component) for component in ("app", "pool")]
    )
    copy = next(
        init
        for init in pod(items, "runtime-manager")["initContainers"]
        if init["name"] == "copy-runtime-manager"
    )
    pairs = dict(json.loads(copy["args"][-1]))
    profile = "xdg/openshell/gateways/test-gateway"
    assert pairs == {
        "active-gateway": "xdg/openshell/active_gateway",
        "gateway-metadata.json": f"{profile}/metadata.json",
        "gateway-ca.crt": f"{profile}/mtls/ca.crt",
        "gateway-tls.crt": f"{profile}/mtls/tls.crt",
        "gateway-tls.key": f"{profile}/mtls/tls.key",
        "runtime-manager.json": "runtime-manager.json",
        "control-models.json": "control-models.json",
        "manager-control.token": "manager-control.token",
        "model.key": "model.key",
        "control-ca.crt": "control-ca.crt",
    }


def test_the_manager_may_write_its_clis_host_key_pins_and_nothing_else_under_private():
    """OpenShell's CLI pins a sandbox's SSH host key beside its profile at every ``sandbox
    upload`` (0.1.11), which is how the manager installs the runtime's settings and
    credentials, and fails the upload when it cannot write the pin."""
    items = objects()
    spec = pod(items, "runtime-manager")
    pins = "/private/xdg/openshell/known_hosts"
    assert f"/private/xdg/{openshell_host_keys.PINS}" == pins
    # The manager's CLI looks there: its XDG_CONFIG_HOME is /private/xdg unless given.
    assert ManagerOpenShell().env == {"XDG_CONFIG_HOME": "/private/xdg"}
    volumes = {volume["name"]: volume for volume in spec["volumes"]}
    assert volumes["runtime-manager-host-keys"] == {
        "name": "runtime-manager-host-keys",
        "emptyDir": {"medium": "Memory", "sizeLimit": "4Mi"},
    }
    (manager,) = spec["containers"]
    mounts = {mount["mountPath"]: mount for mount in manager["volumeMounts"]}
    assert mounts["/private"]["readOnly"] is True
    assert mounts[pins] == {"name": "runtime-manager-host-keys", "mountPath": pins}
    assert {path for path in mounts if f"{path}/".startswith("/private/")} == {"/private", pins}
    # A runtime makes no mount point in a read-only mount: the copy init makes it, in the
    # credentials' volume, and mounts nothing there itself.
    copy = next(init for init in spec["initContainers"] if init["name"] == "copy-runtime-manager")
    assert copy["args"][:6] == [
        "--source-root",
        "/source",
        "--destination-root",
        "/private",
        "--directories",
        '["xdg/openshell/known_hosts"]',
    ]
    assert copy["args"][6] == "--files"
    for init in spec["initContainers"]:
        assert "runtime-manager-host-keys" not in {m["name"] for m in init["volumeMounts"]}
    # No other service runs the CLI from a read-only tree: the worker's is on its PVC.
    for component in ("app", "pool"):
        other = pod(items, component)
        assert "host-keys" not in json.dumps(other)
        for init in other["initContainers"]:
            assert "--directories" not in init["args"]


def test_control_no_longer_needs_a_static_runtime_token():
    items = objects()
    assert "control-token" not in json.dumps(items)
    spec = pod(items, "app")
    keys = next(
        {item["key"] for item in volume["secret"]["items"]}
        for volume in spec["volumes"]
        if volume.get("secret", {}).get("secretName") == "test-control"
    )
    assert "runtime-manager-token.sha256" in keys
    control, workspace = spec["containers"]
    volumes = {volume["name"]: volume for volume in spec["volumes"]}
    assert volumes["runtime-credentials"]["emptyDir"] == {"medium": "Memory", "sizeLimit": "1Mi"}
    assert {
        "name": "runtime-credentials",
        "mountPath": "/run/sandbox-science/runtime-credentials",
    } in control["volumeMounts"]
    for container in (workspace, *spec["initContainers"]):
        assert "runtime-credentials" not in {mount["name"] for mount in container["volumeMounts"]}
    assert [port["containerPort"] for port in control["ports"]] == [8443, 8444]
    service = named(items, "Service", "research-control")
    assert [(port["name"], port["port"]) for port in service["spec"]["ports"]] == [
        ("control", 8443),
        ("manager", 8444),
    ]


def test_app_containers_mount_only_their_own_state_directories():
    data = values()
    data["control"] = {"environment": {"HOME": "/var/lib/sandbox-science/control-home"}}
    spec = pod(objects(configured(data)), "app")
    mounts = {
        container["name"]: [
            (mount["mountPath"], mount.get("subPath"))
            for mount in container["volumeMounts"]
            if mount["name"] == "data"
        ]
        for container in spec["containers"]
    }
    assert mounts == {
        "control": [
            ("/var/lib/sandbox-science/control", "control"),
            ("/var/lib/sandbox-science/control-home", "control-home"),
        ],
        # The workspace reads the harness's records in control's state directory (D80).
        "workspace": [("/var/lib/sandbox-science/control", "control")],
    }
    initialize = spec["initContainers"][0]
    assert initialize["volumeMounts"] == [{"name": "data", "mountPath": "/var/lib/sandbox-science"}]


def data_mounts(container: dict) -> list[tuple[str, str | None, bool]]:
    return [
        (mount["mountPath"], mount.get("subPath"), mount.get("readOnly", False))
        for mount in container["volumeMounts"]
        if mount["name"] == "data"
    ]


def test_pool_containers_mount_only_their_own_state_directories():
    data = with_cache()
    data["worker"] = {
        "environment": {
            "HOME": "/var/lib/sandbox-science/worker-home",
            "XDG_CONFIG_HOME": "/var/lib/sandbox-science/worker-config",
        }
    }
    data["middleware"] = {"environment": {"HOME": "/var/lib/sandbox-science/middleware-home"}}
    containers = pool_containers(data)
    root = "/var/lib/sandbox-science"
    assert {name: data_mounts(container) for name, container in containers.items()} == {
        # Its state, its OpenShell CLI tree (the gateway client's key) and the policy store
        # it writes for the middleware; the selected home once, the CLI tree once.
        "worker": [
            (f"{root}/worker", "worker", False),
            (f"{root}/worker-config", "worker-config", False),
            (f"{root}/middleware", "middleware", False),
            (f"{root}/worker-home", "worker-home", False),
        ],
        "middleware": [
            (f"{root}/middleware", "middleware", False),
            (f"{root}/middleware-home", "middleware-home", False),
        ],
        # Sandboxes reach the cache: it reads the worker's records, never writes them, and
        # sees neither the CLI tree nor the middleware's stores.
        "cache": [
            (f"{root}/package-cache", "package-cache", False),
            (f"{root}/worker", "worker", True),
        ],
    }
    assert [data_mounts(container) for container in pool_containers().values()] == [
        [
            (f"{root}/worker", "worker", False),
            (f"{root}/worker-config", "worker-config", False),
            (f"{root}/middleware", "middleware", False),
        ],
        [(f"{root}/middleware", "middleware", False)],
    ]
    spec = pod(objects(configured(data)), "pool")
    initialize = spec["initContainers"][0]
    assert initialize["volumeMounts"] == [{"name": "data", "mountPath": root}]
    assert initialize["args"][-1] == "--package-cache"


def test_manager_port_is_reachable_only_from_the_manager_and_it_only_reaches_out():
    policies = {
        item["metadata"]["name"]: item["spec"]
        for item in objects()
        if item["kind"] == "NetworkPolicy"
    }
    app = policies["research-app"]
    manager_labels = {
        "app.kubernetes.io/part-of": "research",
        "app.kubernetes.io/component": "runtime-manager",
    }
    assert app["ingress"][1] == {
        "from": [{"podSelector": {"matchLabels": manager_labels}}],
        "ports": [{"protocol": "TCP", "port": 8444}],
    }
    inbound = [
        rule
        for policy in policies.values()
        for rule in policy["ingress"]
        if {"protocol": "TCP", "port": 8444} in rule["ports"]
    ]
    assert inbound == [app["ingress"][1]]
    assert app["ingress"][0]["ports"] == [{"protocol": "TCP", "port": 8443}]
    assert app["ingress"][0]["from"][0]["podSelector"]["matchLabels"] == {
        "openshell.ai/component": "supervisor",
        "openshell.ai/gateway-id": "test-gateway-id",
    }
    manager = policies["research-runtime-manager"]
    assert manager["podSelector"] == {"matchLabels": manager_labels}
    assert manager["policyTypes"] == ["Ingress", "Egress"]
    assert manager["ingress"] == []
    gateway = {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "openshell"}},
        "podSelector": {"matchLabels": {"app.kubernetes.io/name": "openshell-gateway"}},
    }
    assert manager["egress"] == [
        {
            "to": [
                {
                    "namespaceSelector": {
                        "matchLabels": {"kubernetes.io/metadata.name": "kube-system"}
                    },
                    "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}},
                }
            ],
            "ports": [{"protocol": "TCP", "port": 53}, {"protocol": "UDP", "port": 53}],
        },
        {
            "to": [
                {
                    "podSelector": {
                        "matchLabels": {
                            "app.kubernetes.io/part-of": "research",
                            "app.kubernetes.io/component": "app",
                        }
                    }
                }
            ],
            "ports": [{"protocol": "TCP", "port": 8444}],
        },
        {"to": [gateway], "ports": [{"protocol": "TCP", "port": 8080}]},
    ]
    assert gateway not in [
        peer for rule in policies["research-app"]["egress"] for peer in rule["to"]
    ]


GATEWAY_PODS = {
    "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "openshell"}},
    "podSelector": {"matchLabels": {"app.kubernetes.io/name": "openshell-gateway"}},
}


def _policy(name: str, config: BundleConfig | None = None) -> dict:
    return next(
        item["spec"]
        for item in objects(config)
        if item["kind"] == "NetworkPolicy" and item["metadata"]["name"] == name
    )


def test_the_worker_reaches_the_gateway_it_creates_research_sandboxes_through():
    data = values()
    data["network"]["gateway"]["ports"] = [8080, 8443]
    pool = _policy("research-pool", configured(data))
    assert {
        "to": [GATEWAY_PODS],
        "ports": [{"protocol": "TCP", "port": 8080}, {"protocol": "TCP", "port": 8443}],
    } in pool["egress"]
    # Only the gateway's own ports, and nothing else is added for the gateway's Pods.
    assert [rule for rule in pool["egress"] if GATEWAY_PODS in rule["to"]] == [pool["egress"][-1]]


def test_the_gateway_reaches_the_middleware_beside_the_supervisors_and_nothing_else():
    pool = _policy("research-pool")
    middleware = {"protocol": "TCP", "port": 50051}
    rules = [rule for rule in pool["ingress"] if middleware in rule["ports"]]
    assert rules == [
        {"from": [{"ipBlock": {"cidr": "192.0.2.15/32"}}, GATEWAY_PODS], "ports": [middleware]}
    ]
    for rule in pool["ingress"]:
        if GATEWAY_PODS in rule["from"]:
            assert rule["ports"] == [middleware]
    for name in ("research-app", "research-runtime-manager"):
        assert GATEWAY_PODS not in [
            peer for rule in _policy(name)["ingress"] for peer in rule["from"]
        ]


def test_render_is_deterministic():
    assert json.dumps(render(configured()), sort_keys=True) == json.dumps(
        render(configured()), sort_keys=True
    )
    assert json.dumps(render(configured())) == json.dumps(render(configured()))


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("network", "runtimes"), [{"namespace_labels": {"kubernetes.io/metadata.name": "r"}}]),
        (
            ("network", "runtimes"),
            [
                {
                    "namespace_labels": {"kubernetes.io/metadata.name": "r"},
                    "pod_labels": {"openshell.ai/component": "workload"},
                }
            ],
        ),
        (
            ("network", "runtimes"),
            [
                {
                    "namespace_labels": {"kubernetes.io/metadata.name": "r"},
                    "pod_labels": {"openshell.ai/component": "supervisor"},
                }
            ],
        ),
        (("network", "gateway"), None),
        (("network", "gateway"), {"peer": {"cidr": "0.0.0.0/0"}, "ports": [8080]}),
        (("network", "gateway"), {"peer": {"cidr": "192.0.2.9/32"}, "ports": []}),
        (("runtime_manager",), None),
        (("runtime_manager", "architecture"), "riscv64"),
        (("runtime_manager", "openshell_gateway"), "../gateway"),
        (("runtime_manager", "storage_gib"), 0),
        (
            ("runtime_manager",),
            {
                "architecture": "arm64",
                "storage_gib": 1,
                "openshell_gateway": "test-gateway",
                "memory_request_mib": 128,
                "memory_limit_mib": 256,
                "scratch_mib": 512,
            },
        ),
        (("runtime_manager", "environment"), {"HOME": "/var/lib/sandbox-science/x"}),
        (("secrets", "runtime_manager"), None),
        (("secrets", "runtime_manager", "name"), "test-control"),
        (("secrets", "runtime_manager", "extra_files"), ["extra"]),
        (("secrets", "control", "extra_files"), ["gateway-tls.key"]),
        (("secrets", "workspace", "extra_files"), ["manager-control.token"]),
        (("secrets", "worker", "extra_files"), ["model.key"]),
    ],
)
def test_rejects_unsafe_runtime_manager_configuration(path, value):
    data = values()
    target = data
    for key in path[:-1]:
        target = target[key]
    if value is None:
        del target[path[-1]]
    else:
        target[path[-1]] = value
    with pytest.raises(ValidationError):
        configured(data)


def test_every_pod_carries_the_labels_the_log_collector_selects_by():
    items = objects()
    for component in ("app", "pool", "runtime-manager"):
        labels = named(items, "Deployment", f"research-{component}")["spec"]["template"][
            "metadata"
        ]["labels"]
        assert labels == {
            "app.kubernetes.io/name": "sandbox-science",
            "app.kubernetes.io/instance": "research",
            "app.kubernetes.io/part-of": "research",
            "app.kubernetes.io/component": component,
        }
    # Selectors and network policies match the component labels only: the log labels
    # never decide who may talk to whom, and a Deployment's selector is immutable.
    for item in items:
        if item["kind"] == "Deployment":
            assert "app.kubernetes.io/name" not in item["spec"]["selector"]["matchLabels"]
        if item["kind"] == "NetworkPolicy":
            assert '"sandbox-science"' not in json.dumps(item["spec"])
    for item in items:
        assert item["metadata"]["labels"]["app.kubernetes.io/instance"] == "research"


def test_every_container_logs_json_lines():
    items = objects()
    for component in ("app", "pool", "runtime-manager"):
        for container in pod(items, component)["containers"]:
            assert {"name": "SS_LOG_FORMAT", "value": "json"} in container["env"], container["name"]


def with_ingress(data: dict | None = None) -> dict:
    data = values() if data is None else data
    data["workspace"] = {"allow_remote": True}
    data["ingress"] = {
        "workspace_host": "workspace.research.test",
        "preview_host": "preview.research.test",
        "issuer": "test-issuer",
        "authentik_middleware": "test-authentik",
        "traefik": [
            {
                "namespace_labels": {"kubernetes.io/metadata.name": "traefik-public"},
                "pod_labels": {"app.kubernetes.io/name": "traefik"},
            }
        ],
    }
    return data


def workspace_command(items: list[dict]) -> list[str]:
    return next(c for c in pod(items, "app")["containers"] if c["name"] == "workspace")["command"]


def test_without_ingress_nothing_is_exposed_and_the_workspace_stays_on_loopback():
    items = objects()
    kinds = {item["kind"] for item in items}
    assert not kinds & {"IngressRoute", "Certificate"}
    assert {item["metadata"]["name"] for item in items if item["kind"] == "Service"} == {
        "research-control",
        "research-worker",
        "research-middleware",
    }
    workspace = next(c for c in pod(items, "app")["containers"] if c["name"] == "workspace")
    assert "ports" not in workspace
    assert not any(a.startswith("--allow-remote") for a in workspace["command"])
    for flag in ("--preview-name", "--public-origin", "--preview-public-origin"):
        assert flag not in workspace["command"]
    assert not any(a.startswith("--trust-proxy") for a in workspace["command"])


def test_ingress_moves_the_workspace_to_the_pod_network_with_its_public_origins():
    command = workspace_command(objects(configured(with_ingress())))
    assert command[command.index("--listen") + 1] == "0.0.0.0:8200"
    assert command[command.index("--preview-listen") + 1] == "0.0.0.0:8201"
    assert "--allow-remote" in command
    assert command[command.index("--public-origin") + 1] == "https://workspace.research.test"
    assert command[command.index("--preview-public-origin") + 1] == "https://preview.research.test"
    # The public origin names the viewer; Traefik passes Host, so no header is trusted.
    assert "--preview-name" not in command
    assert not any(a.startswith("--trust-proxy") for a in command)
    # Nothing else about the command changes.
    plain = workspace_command(objects())
    drop = {
        "--allow-remote",
        "--public-origin",
        "https://workspace.research.test",
        "--preview-public-origin",
        "https://preview.research.test",
    }
    assert [a for a in command if a not in drop and not a.endswith((":8200", ":8201"))] == [
        a for a in plain if not a.endswith((":8200", ":8201"))
    ]


def test_ingress_renders_a_service_certificate_and_authenticated_route_per_host():
    items = objects(configured(with_ingress()))
    for suffix, host, port in (
        ("workspace", "workspace.research.test", 8200),
        ("preview", "preview.research.test", 8201),
    ):
        service = named(items, "Service", f"research-{suffix}")
        assert service["spec"]["type"] == "ClusterIP"
        assert service["spec"]["selector"] == {
            "app.kubernetes.io/part-of": "research",
            "app.kubernetes.io/component": "app",
        }
        assert [p["port"] for p in service["spec"]["ports"]] == [port]
        certificate = named(items, "Certificate", f"research-{suffix}")
        assert certificate["apiVersion"] == "cert-manager.io/v1"
        assert certificate["spec"]["dnsNames"] == [host]
        assert certificate["spec"]["issuerRef"] == {
            "name": "test-issuer",
            "kind": "ClusterIssuer",
            "group": "cert-manager.io",
        }
        route = named(items, "IngressRoute", f"research-{suffix}")
        assert route["apiVersion"] == "traefik.io/v1alpha1"
        assert route["spec"]["entryPoints"] == ["websecure"]
        assert route["spec"]["tls"] == {"secretName": certificate["spec"]["secretName"]}
        (rule,) = route["spec"]["routes"]
        assert rule["match"] == f"Host(`{host}`)"
        assert rule["middlewares"] == [{"name": "test-authentik"}]
        assert rule["services"] == [{"name": f"research-{suffix}", "port": port, "scheme": "http"}]
        assert "annotations" not in route["metadata"]
    # Control's ports are never behind a route.
    exposed = {
        service["port"]
        for route in items
        if route["kind"] == "IngressRoute"
        for rule in route["spec"]["routes"]
        for service in rule["services"]
    }
    assert exposed == {8200, 8201}


def test_ingress_class_and_issuer_kind_are_passed_through():
    data = with_ingress()
    data["ingress"] |= {"ingress_class": "traefik-public", "issuer_kind": "Issuer"}
    items = objects(configured(data))
    route = named(items, "IngressRoute", "research-workspace")
    assert route["metadata"]["annotations"] == {"kubernetes.io/ingress.class": "traefik-public"}
    assert named(items, "Certificate", "research-preview")["spec"]["issuerRef"]["kind"] == "Issuer"


def test_ingress_network_policy_admits_only_the_controller_pods_to_the_two_ports():
    items = objects(configured(with_ingress()))
    policy = named(items, "NetworkPolicy", "research-ingress")["spec"]
    assert policy["policyTypes"] == ["Ingress"]
    assert policy["podSelector"] == {
        "matchLabels": {
            "app.kubernetes.io/part-of": "research",
            "app.kubernetes.io/component": "app",
        }
    }
    (rule,) = policy["ingress"]
    assert rule["from"] == [
        {
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "traefik-public"}},
            "podSelector": {"matchLabels": {"app.kubernetes.io/name": "traefik"}},
        }
    ]
    assert rule["ports"] == [{"protocol": "TCP", "port": 8200}, {"protocol": "TCP", "port": 8201}]
    # No other policy admits anything to those ports, and none opens an egress.
    for item in items:
        if item["kind"] != "NetworkPolicy" or item["metadata"]["name"] == "research-ingress":
            continue
        for ingress_rule in item["spec"]["ingress"]:
            assert {p["port"] for p in ingress_rule["ports"]}.isdisjoint({8200, 8201})
    assert "egress" not in policy
    # Without ingress the policy does not exist.
    assert not [i for i in objects() if i["metadata"]["name"] == "research-ingress"]


FORWARD_AUTH = {
    "algorithm": "RS256",
    "jwks_url": "http://authentik-server.authentik.svc/application/o/atlas/jwks/",
    "issuer": "https://auth.research.test/application/o/atlas/",
    "audience": "test-client-id",
    "user_group": "atlas-users",
    "admin_group": "atlas-admins",
    "authentik": {
        "namespace_labels": {"kubernetes.io/metadata.name": "authentik"},
        "pod_labels": {
            "app.kubernetes.io/name": "authentik",
            "app.kubernetes.io/component": "server",
        },
    },
}


HS256_AUTH = {
    key: value
    for key, value in FORWARD_AUTH.items()
    if key not in ("jwks_url", "authentik", "algorithm")
} | {"algorithm": "HS256"}


def with_forward_auth(**change: object) -> dict:
    data = with_ingress()
    data["ingress"]["forward_auth"] = {**FORWARD_AUTH, **change}
    return data


def with_hs256(**change: object) -> dict:
    data = with_ingress()
    data["ingress"]["forward_auth"] = {**HS256_AUTH, **change}
    return data


def test_forward_auth_reaches_the_workspace_command():
    command = workspace_command(objects(configured(with_forward_auth())))
    expected = {
        "--forward-auth-algorithm": "RS256",
        "--forward-auth-jwks-url": FORWARD_AUTH["jwks_url"],
        "--forward-auth-issuer": FORWARD_AUTH["issuer"],
        "--forward-auth-audience": "test-client-id",
        "--forward-auth-user-group": "atlas-users",
        "--forward-auth-admin-group": "atlas-admins",
        "--forward-auth-header": "X-authentik-jwt",
        "--login-url-file": "/run/sandbox-science/workspace-login/login-url",
    }
    for flag, value in expected.items():
        assert command[command.index(flag) + 1] == value
    # Only those: the command is otherwise the ingress's.
    plain = workspace_command(objects(configured(with_ingress())))
    assert [a for a in command if a not in {*expected, *expected.values()}] == plain
    # No admin group: the option is left out, and every user may take the admin actions.
    data = with_forward_auth()
    del data["ingress"]["forward_auth"]["admin_group"]
    assert "--forward-auth-admin-group" not in workspace_command(objects(configured(data)))
    # Turned off, or absent: nothing of it is rendered.
    for off in (with_forward_auth(enabled=False), with_ingress()):
        items = objects(configured(off))
        assert not any(a.startswith("--forward-auth") for a in workspace_command(items))
        assert "--login-url-file" not in workspace_command(items)
        assert "egress" not in named(items, "NetworkPolicy", "research-ingress")["spec"]


def test_the_login_url_is_written_to_the_workspaces_memory_volume_not_the_pvc():
    """With forward auth the workspace writes the operator's login URL, an admin's login,
    to a file: on a memory volume of its own, not in the state directory on the backed-up
    app PVC, where control could read it too."""
    spec = pod(objects(configured(with_forward_auth())), "app")
    volumes = {volume["name"]: volume for volume in spec["volumes"]}
    assert volumes["workspace-login"] == {
        "name": "workspace-login",
        "emptyDir": {"medium": "Memory", "sizeLimit": "1Mi"},
    }
    mounting = {
        container["name"]: mount
        for container in spec["containers"] + spec["initContainers"]
        for mount in container["volumeMounts"]
        if mount["name"] == "workspace-login"
    }
    assert mounting == {
        "workspace": {
            "name": "workspace-login",
            "mountPath": "/run/sandbox-science/workspace-login",
        }
    }
    command = workspace_command(objects(configured(with_forward_auth())))
    written = command[command.index("--login-url-file") + 1]
    assert written.startswith(mounting["workspace"]["mountPath"] + "/")
    assert not written.startswith(command[command.index("--state-dir") + 1])
    for off in (with_forward_auth(enabled=False), with_ingress(), values()):
        spec = pod(objects(configured(off)), "app")
        assert "workspace-login" not in {volume["name"] for volume in spec["volumes"]}


def test_forward_auth_adds_only_the_egress_to_authentiks_server_pods():
    items = objects(configured(with_forward_auth()))
    policy = named(items, "NetworkPolicy", "research-ingress")["spec"]
    assert policy["policyTypes"] == ["Ingress", "Egress"]
    assert policy["egress"] == [
        {
            "to": [
                {
                    "namespaceSelector": {
                        "matchLabels": {"kubernetes.io/metadata.name": "authentik"}
                    },
                    "podSelector": {
                        "matchLabels": {
                            "app.kubernetes.io/name": "authentik",
                            "app.kubernetes.io/component": "server",
                        }
                    },
                }
            ],
            "ports": [{"protocol": "TCP", "port": 9000}],
        }
    ]
    # Every other policy is as without it, and no Secret names anything of it.
    plain = objects(configured(with_ingress()))
    for item in items:
        if item["kind"] in ("NetworkPolicy", "Secret") and item["metadata"]["name"] != (
            "research-ingress"
        ):
            assert item in plain, item["metadata"]["name"]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"jwks_url": "http://auth.research.test/application/o/atlas/jwks/"}, "in-cluster"),
        ({"jwks_url": "ftp://authentik.svc/jwks/"}, "in-cluster"),
        ({"jwks_url": "https://user:pw@auth.research.test/jwks/"}, "credentials"),
        ({"issuer": "auth.research.test"}, "issuer"),
        ({"audience": ""}, "audience"),
        ({"user_group": ""}, "user_group"),
        ({"admin_group": "bad\ngroup"}, "admin_group"),
        ({"header": "X-Bad Header"}, "header"),
        ({"authentik": {"namespace_labels": {"kubernetes.io/metadata.name": "authentik"}}}, "Pod"),
        ({"authentik_ports": []}, "authentik_ports"),
        ({"client_secret": "x"}, "client_secret"),
    ],
)
def test_forward_auth_validation_failures(change, message):
    with pytest.raises(ValidationError, match=message):
        configured(with_forward_auth(**change))


def test_ingress_exposes_no_other_pod():
    items = objects(configured(with_ingress()))
    routed = {
        service["name"]
        for item in items
        if item["kind"] == "IngressRoute"
        for rule in item["spec"]["routes"]
        for service in rule["services"]
    }
    assert routed == {"research-workspace", "research-preview"}
    for name in routed:
        selector = named(items, "Service", name)["spec"]["selector"]
        assert selector["app.kubernetes.io/component"] == "app"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"workspace_host": "Workspace.research.test"}, "lowercase"),
        ({"workspace_host": "workspace"}, "lowercase"),
        ({"workspace_host": "*.research.test"}, "lowercase"),
        ({"workspace_host": "10.0.0.1"}, "lowercase"),
        ({"workspace_host": "w.research.test`) || Host(`x.test"}, "lowercase"),
        ({"workspace_host": "workspace.research.test."}, "lowercase"),
        ({"preview_host": "workspace.research.test"}, "separate origin"),
        ({"issuer": "Bad Issuer"}, "issuer"),
        ({"issuer": ""}, "issuer"),
        ({"issuer_kind": "Other"}, "issuer_kind"),
        ({"authentik_middleware": "x/y"}, "authentik_middleware"),
        ({"entry_point": "web"}, "TLS is required"),
        ({"entry_point": "http"}, "TLS is required"),
        ({"traefik": []}, "traefik"),
        ({"traefik": [{"cidr": "192.0.2.9/32"}]}, "Pods by namespace"),
        (
            {"traefik": [{"namespace_labels": {"kubernetes.io/metadata.name": "traefik"}}]},
            "Pods by namespace",
        ),
        ({"unexpected": "x"}, "unexpected"),
    ],
)
def test_ingress_validation_failures(change, message):
    data = with_ingress()
    data["ingress"] |= change
    with pytest.raises(ValidationError, match=message):
        configured(data)


@pytest.mark.parametrize("missing", ["workspace_host", "preview_host", "issuer", "traefik"])
def test_ingress_requires_hosts_issuer_and_authentication(missing):
    data = with_ingress()
    del data["ingress"][missing]
    with pytest.raises(ValidationError):
        configured(data)
    data = with_ingress()
    del data["ingress"]["authentik_middleware"]
    with pytest.raises(ValidationError, match="authentik_middleware"):
        configured(data)


def test_allow_remote_requires_ingress_and_ingress_requires_allow_remote():
    data = values()
    data["workspace"] = {"allow_remote": True}
    with pytest.raises(ValidationError, match="requires an \\[ingress\\] section"):
        configured(data)
    data = with_ingress()
    del data["workspace"]
    with pytest.raises(ValidationError, match="allow_remote = true"):
        configured(data)
    data["workspace"] = {"allow_remote": False}
    with pytest.raises(ValidationError, match="allow_remote = true"):
        configured(data)


def instance(name: str, namespace: str, *, ingress: bool = False) -> list[dict]:
    data = with_ingress() if ingress else values()
    data["name"] = name
    data["namespace"] = namespace
    data["secrets"] = {
        role: {"name": f"{name}-{role.replace('_', '-')}"}
        for role in ("control", "workspace", "worker", "middleware", "runtime_manager")
    }
    if ingress:
        data["ingress"]["workspace_host"] = f"workspace.{name}.{namespace}.test"
        data["ingress"]["preview_host"] = f"preview.{name}.{namespace}.test"
    # Both instances look after their runtime's volumes in one shared sandbox namespace.
    data["sandboxes"] = {"namespace": "research-runtimes"}
    data["runtime_manager"]["volumes"] = {"kubernetes_api": [API_SERVER]}
    return objects(configured(data))


def identity(item: dict) -> tuple[str, str, str]:
    """An object's kind, namespace (none for a cluster-wide one) and name."""
    metadata = item["metadata"]
    return item["kind"], metadata.get("namespace", ""), metadata["name"]


def secret_names(deployment: dict) -> set[str]:
    volumes = deployment["spec"]["template"]["spec"]["volumes"]
    return {v["secret"]["secretName"] for v in volumes if "secret" in v}


def selected(policy_spec_or_selector: dict) -> dict[str, str]:
    return policy_spec_or_selector["matchLabels"]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (("research", "shared"), ("research-b", "shared")),
        (("research", "shared"), ("research", "other")),
        (("research", "shared"), ("research-pool", "shared")),
        (("research", "shared"), ("research-runtime", "shared")),
        (("research-app", "shared"), ("research", "shared")),
        # Joined by "-", namespace and name would make one name of these two.
        (("research-b", "shared"), ("b", "shared-research")),
    ],
)
@pytest.mark.parametrize("ingress", [False, True])
def test_two_instances_coexist_without_collisions(first, second, ingress):
    one = instance(*first, ingress=ingress)
    two = instance(*second, ingress=ingress)
    # No object of one is an object of the other.
    assert not {identity(i) for i in one} & {identity(i) for i in two}
    assert len({identity(i) for i in one}) == len(one)
    shared_namespace = first[1] == second[1]
    # Every selector and policy of an instance is bound to its own part-of label, so
    # that two instances in one namespace never select each other's Pods.
    for items, name in ((one, first[0]), (two, second[0])):
        for item in items:
            assert item["metadata"]["labels"]["app.kubernetes.io/part-of"] == name
            assert item["metadata"]["labels"]["app.kubernetes.io/instance"] == name
            if item["kind"] == "Deployment":
                assert selected(item["spec"]["selector"])["app.kubernetes.io/part-of"] == name
                template = item["spec"]["template"]["metadata"]["labels"]
                assert template["app.kubernetes.io/part-of"] == name
            if item["kind"] == "Service":
                assert item["spec"]["selector"]["app.kubernetes.io/part-of"] == name
            if item["kind"] == "NetworkPolicy":
                spec = item["spec"]
                assert selected(spec["podSelector"])["app.kubernetes.io/part-of"] == name
                # A peer inside the namespace (a podSelector with no namespace) is the
                # instance's own Pods.
                for rule in (*spec.get("ingress", []), *spec.get("egress", [])):
                    for peer in (*rule.get("from", []), *rule.get("to", [])):
                        if "podSelector" in peer and "namespaceSelector" not in peer:
                            part = selected(peer["podSelector"])["app.kubernetes.io/part-of"]
                            assert part == name
    # Pods of one never match a selector of the other.
    for items, other, other_name in ((one, two, second[0]), (two, one, first[0])):
        if not shared_namespace:
            continue
        for item in items:
            if item["kind"] == "Deployment":
                labels = item["spec"]["template"]["metadata"]["labels"]
                for policy in other:
                    if policy["kind"] == "NetworkPolicy":
                        wanted = selected(policy["spec"]["podSelector"])
                        assert not all(labels.get(k) == v for k, v in wanted.items()), other_name
    # Claims and Secrets are distinct objects (qualified by namespace) and each Pod mounts
    # only its own instance's claims and Secrets.
    for items, others in ((one, two), (two, one)):
        namespace = items[0]["metadata"]["namespace"]
        own_claims = {i["metadata"]["name"] for i in items if i["kind"] == "PersistentVolumeClaim"}
        other_claims = {identity(i)[1:] for i in others if i["kind"] == "PersistentVolumeClaim"}
        assert all((namespace, claim) not in other_claims for claim in own_claims)
        other_secrets = {
            (i["metadata"]["namespace"], name)
            for i in others
            if i["kind"] == "Deployment"
            for name in secret_names(i)
        }
        for deployment in (i for i in items if i["kind"] == "Deployment"):
            volumes = deployment["spec"]["template"]["spec"]["volumes"]
            claims = {
                v["persistentVolumeClaim"]["claimName"]
                for v in volumes
                if "persistentVolumeClaim" in v
            }
            assert claims <= own_claims
            assert {(namespace, name) for name in secret_names(deployment)}.isdisjoint(
                other_secrets
            )
    if ingress:
        hosts = [
            {i["spec"]["routes"][0]["match"] for i in x if i["kind"] == "IngressRoute"}
            for x in (one, two)
        ]
        assert not hosts[0] & hosts[1]
        tls = [
            {
                (i["metadata"]["namespace"], i["spec"]["secretName"])
                for i in x
                if i["kind"] == "Certificate"
            }
            for x in (one, two)
        ]
        assert not tls[0] & tls[1]
        assert len(tls[0] | tls[1]) == 4
        for items in (one, two):
            services = {i["metadata"]["name"] for i in items if i["kind"] == "Service"}
            for route in (i for i in items if i["kind"] == "IngressRoute"):
                assert {
                    s["name"] for r in route["spec"]["routes"] for s in r["services"]
                } <= services


def with_sandboxes(**sandboxes: object) -> list[dict]:
    data = values()
    data["sandboxes"] = {"namespace": "research-runtimes", **sandboxes}
    return objects(configured(data))


def test_no_sandboxes_section_renders_nothing_outside_the_bundle_namespace():
    items = objects()
    assert "PodDisruptionBudget" not in {item["kind"] for item in items}
    assert {item["metadata"]["namespace"] for item in items} == {"research-test"}


def test_no_budget_is_rendered_for_job_sandboxes_whose_pods_carry_no_label_of_ours():
    """OpenShell 0.1.12 puts no label the worker chooses on a job sandbox's Pods, so a
    PodDisruptionBudget would select nothing; the key stays loadable when false."""
    for items in (with_sandboxes(), with_sandboxes(job_budget=False)):
        assert "PodDisruptionBudget" not in {item["kind"] for item in items}
    data = values()
    data["sandboxes"] = {"namespace": "research-runtimes", "job_budget": True}
    with pytest.raises(ValidationError, match="job_budget"):
        configured(data)


@pytest.mark.parametrize("namespace", ["Not_A_Name", "", "a" * 64])
def test_the_sandbox_namespace_must_be_a_namespace_name(namespace):
    data = values()
    data["sandboxes"] = {"namespace": namespace}
    with pytest.raises(ValidationError):
        configured(data)


def test_unknown_sandboxes_keys_are_refused():
    data = values()
    data["sandboxes"] = {"namespace": "research-runtimes", "selector": {"a": "b"}}
    with pytest.raises(ValidationError):
        configured(data)


def with_maintenance(data: dict | None = None, **maintenance: object) -> dict:
    data = values() if data is None else data
    data["maintenance"] = maintenance
    return data


def maintenance_pod(items: list[dict]) -> dict:
    cron = named(items, "CronJob", "research-maintenance")
    return cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]


def test_without_maintenance_nothing_is_scheduled():
    items = objects()
    assert "CronJob" not in {item["kind"] for item in items}
    assert "Job" not in {item["kind"] for item in items}
    assert not any("maintenance" in item["metadata"]["name"] for item in items)


def test_maintenance_schedules_one_bounded_pass_at_a_time_in_the_app_namespace():
    items = objects(configured(with_maintenance()))
    cron = named(items, "CronJob", "research-maintenance")
    assert cron["apiVersion"] == "batch/v1"
    assert cron["metadata"]["namespace"] == "research-test"
    spec = cron["spec"]
    assert spec["schedule"] == "@daily"
    assert spec["concurrencyPolicy"] == "Forbid"
    job = spec["jobTemplate"]["spec"]
    assert job["activeDeadlineSeconds"] == 3600
    assert job["backoffLimit"] == 0
    assert job["template"]["metadata"]["labels"]["app.kubernetes.io/component"] == "maintenance"
    pod_spec = maintenance_pod(items)
    assert pod_spec["restartPolicy"] == "Never"
    assert pod_spec["automountServiceAccountToken"] is False
    assert "serviceAccountName" not in pod_spec
    assert pod_spec["nodeSelector"] == {"kubernetes.io/arch": "arm64"}
    # The app PVC is ReadWriteOnce: the pass runs on the app Pod's node.
    (term,) = pod_spec["affinity"]["podAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]
    assert term["topologyKey"] == "kubernetes.io/hostname"
    assert term["labelSelector"]["matchLabels"]["app.kubernetes.io/component"] == "app"
    (container,) = pod_spec["containers"]
    assert (
        container["image"]
        == named(items, "Deployment", "research-app")["spec"]["template"]["spec"]["containers"][0][
            "image"
        ]
    )
    command = container["command"]
    assert command[:2] == ["sandbox-science-artifacts", "maintain"]
    assert command[command.index("--database") + 1] == (
        "/var/lib/sandbox-science/control/control.sqlite3"
    )
    assert "--apply" in command
    cursor = command[command.index("--cursor-file") + 1]
    assert cursor.startswith("/var/lib/sandbox-science/control/maintenance-apply-")
    assert command[command.index("--at-use-percent") + 1] == "70"
    assert {"name": "SS_LOG_FORMAT", "value": "json"} in container["env"]
    assert container["securityContext"]["readOnlyRootFilesystem"] is True
    data = next(m for m in container["volumeMounts"] if m["name"] == "data")
    assert data == {
        "name": "data",
        "mountPath": "/var/lib/sandbox-science/control",
        "subPath": "control",
    }
    volumes = {volume["name"]: volume for volume in pod_spec["volumes"]}
    assert volumes["data"]["persistentVolumeClaim"]["claimName"] == "research-app-data"
    assert volumes["policy"]["configMap"]["name"] == "research-maintenance-policy"
    # No SDK files configured for control: nothing is copied from its Secret.
    assert pod_spec["initContainers"] == []
    assert "storage-source" not in volumes


def test_maintenance_values_reach_the_policy_the_command_and_the_schedule(tmp_path):
    from sandbox_science.orchestrator.artifact_maintenance import load_policy

    settings = {
        "schedule": "15 */6 * * *",
        "at_use_percent": 80,
        "max_references": 50,
        "max_bytes": 2 * 1024**3,
        "min_age_seconds": 3600,
        "deadline_seconds": 7200,
    }
    items = objects(configured(with_maintenance(**settings)))
    cron = named(items, "CronJob", "research-maintenance")
    assert cron["spec"]["schedule"] == "15 */6 * * *"
    assert cron["spec"]["jobTemplate"]["spec"]["activeDeadlineSeconds"] == 7200
    command = maintenance_pod(items)["containers"][0]["command"]
    assert command[command.index("--at-use-percent") + 1] == "80"
    content = named(items, "ConfigMap", "research-maintenance-policy")["data"][
        "artifact-retention.toml"
    ]
    path = tmp_path / "artifact-retention.toml"
    path.write_text(content)
    policy = load_policy(path)
    assert (policy.max_references, policy.max_bytes, policy.min_age_seconds) == (50, 2**31, 3600)
    assert policy.archive_before_evict is False
    # The cursor is bound to its policy, so a changed policy gets a new progress file.
    default = maintenance_pod(objects(configured(with_maintenance())))["containers"][0]["command"]
    assert (
        command[command.index("--cursor-file") + 1] != (default[default.index("--cursor-file") + 1])
    )


def test_the_default_maintenance_policy_is_the_example_policy(tmp_path):
    from sandbox_science.orchestrator.artifact_maintenance import load_policy

    items = objects(configured(with_maintenance()))
    content = named(items, "ConfigMap", "research-maintenance-policy")["data"][
        "artifact-retention.toml"
    ]
    rendered = tmp_path / "rendered.toml"
    rendered.write_text(content)
    example = Path(__file__).parents[3] / "examples/kubernetes/artifact-retention.toml"
    assert load_policy(rendered) == load_policy(example)


def test_the_rendered_maintain_command_parses():
    from sandbox_science.orchestrator.cli_artifacts import main as artifacts

    command = maintenance_pod(objects(configured(with_maintenance())))["containers"][0]["command"]
    # The paths do not exist here, so the pass fails after parsing, never with a usage error.
    assert artifacts(command[1:]) == 1


def control_with_storage(data: dict | None = None) -> dict:
    data = values() if data is None else data
    data["secrets"]["control"]["extra_files"] = [
        "s3-credentials",
        "s3-config",
        "s3-ca.crt",
        "s3-reader-credentials",
    ]
    data["control"] = {
        "environment": {
            "AWS_SHARED_CREDENTIALS_FILE": "/private/s3-credentials",
            "AWS_CONFIG_FILE": "/private/s3-config",
            "AWS_CA_BUNDLE": "/private/s3-ca.crt",
            "AWS_PROFILE": "artifact-writer",
            "AWS_REGION": "garage",
            "HOME": "/var/lib/sandbox-science/control-home",
        }
    }
    return data


def test_maintenance_verifies_with_a_read_only_key_never_controls_own():
    data = with_maintenance(
        control_with_storage(),
        storage_credentials="s3-reader-credentials",
        storage_profile="artifact-reader",
    )
    pod_spec = maintenance_pod(objects(configured(data)))
    (init,) = pod_spec["initContainers"]
    assert init["name"] == "copy-storage"
    volumes = {volume["name"]: volume for volume in pod_spec["volumes"]}
    secret = volumes["storage-source"]["secret"]
    assert secret["secretName"] == "test-control"
    # Control's store settings and CA, and the reader's key: never control's credentials.
    assert [item["key"] for item in secret["items"]] == [
        "s3-ca.crt",
        "s3-config",
        "s3-reader-credentials",
    ]
    assert volumes["storage-credentials"]["emptyDir"]["medium"] == "Memory"
    (container,) = pod_spec["containers"]
    environment = {item["name"]: item["value"] for item in container["env"]}
    assert environment["AWS_PROFILE"] == "artifact-reader"
    assert environment["AWS_SHARED_CREDENTIALS_FILE"] == "/private/s3-reader-credentials"
    assert environment["AWS_CONFIG_FILE"] == "/private/s3-config"
    assert environment["AWS_REGION"] == "garage"
    assert environment["AWS_EC2_METADATA_DISABLED"] == "true"
    assert environment["HOME"] == "/tmp"
    private = next(m for m in container["volumeMounts"] if m["mountPath"] == "/private")
    assert private["readOnly"] is True
    rendered = json.dumps(pod_spec)
    assert "control.key" not in rendered
    assert '"s3-credentials"' not in rendered
    assert "artifact-writer" not in rendered


def test_maintenance_without_a_profile_passes_no_aws_profile():
    data = with_maintenance(control_with_storage(), storage_credentials="s3-reader-credentials")
    (container,) = maintenance_pod(objects(configured(data)))["containers"]
    assert "AWS_PROFILE" not in {item["name"] for item in container["env"]}


def test_maintenance_without_a_read_only_key_leaves_out_only_the_trim_job(tmp_path, capsys):
    config = configured(with_maintenance(control_with_storage()))
    items = objects(config)
    assert not any("maintenance" in item["metadata"]["name"] for item in items)
    # Everything else renders as without the section.
    assert items == objects(configured(control_with_storage()))
    (notice,) = notices(config)
    assert "cache-trim job was left out" in notice
    assert "storage_credentials" in notice
    assert "writer key" in notice
    path = tmp_path / "bundle.toml"
    path.write_text(toml.dumps(with_maintenance(control_with_storage())))
    output = tmp_path / "bundle.json"
    assert main(["render", "--config", str(path), "--output", str(output)]) == 0
    assert f"warning: {notice}" in capsys.readouterr().err
    assert "CronJob" not in output.read_text()
    # With the key, no notice and the job is there.
    fixed = with_maintenance(control_with_storage(), storage_credentials="s3-reader-credentials")
    assert notices(configured(fixed)) == ()


@pytest.mark.parametrize(
    ("maintenance", "message"),
    [
        ({"storage_credentials": "s3-missing"}, "not one of secrets.control.extra_files"),
        ({"storage_credentials": "s3-credentials"}, "one of control's own SDK files"),
        ({"storage_credentials": "s3-config"}, "one of control's own SDK files"),
    ],
)
def test_maintenance_refuses_to_fall_back_to_controls_writer_key(
    maintenance: dict, message: str
) -> None:
    config = configured(with_maintenance(control_with_storage(), **maintenance))
    with pytest.raises(BundleError, match=message):
        render(config)


def test_maintenance_pods_reach_only_dns_and_the_apps_external_flows():
    items = objects(configured(with_maintenance()))
    policy = named(items, "NetworkPolicy", "research-maintenance")
    assert policy["spec"]["podSelector"]["matchLabels"]["app.kubernetes.io/component"] == (
        "maintenance"
    )
    assert policy["spec"]["ingress"] == []
    app = named(items, "NetworkPolicy", "research-app")
    # The app's rules less its in-namespace flow to the pool: DNS and the external flows.
    outside = [rule for rule in app["spec"]["egress"] if set(rule["to"][0]) != {"podSelector"}]
    assert len(outside) == 2
    assert policy["spec"]["egress"] == outside
    cron = named(items, "CronJob", "research-maintenance")
    labels = cron["spec"]["jobTemplate"]["spec"]["template"]["metadata"]["labels"]
    for item in items:
        if item["kind"] == "Service":
            assert not set(item["spec"]["selector"].items()) <= set(labels.items())


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("schedule", "TZ=UTC 0 3 * * *"),
        ("schedule", "every day"),
        ("schedule", "0 3 * *"),
        ("schedule", "0 3 * * MON"),
        ("at_use_percent", 0),
        ("at_use_percent", 101),
        ("at_use_percent", "70"),
        ("max_references", 101),
        ("max_bytes", 0),
        ("max_bytes", 64 * 1024**3 + 1),
        ("min_age_seconds", -1),
        ("deadline_seconds", 30),
        ("archive_before_evict", True),
    ],
)
def test_maintenance_rejects_out_of_bounds_or_unknown_values(key, value):
    with pytest.raises(ValidationError):
        configured(with_maintenance(**{key: value}))


def release(config: BundleConfig | None = None, **options) -> dict:
    from sandbox_science.launcher.kubernetes_bundle import release_job

    return json.loads(json.dumps(release_job(config or configured(), **options)))


def test_release_job_is_never_part_of_the_applied_bundle():
    items = objects(configured(with_maintenance()))
    assert not any(item["kind"] == "Job" for item in items)
    assert not any("worker-release" in json.dumps(item) for item in items)


def test_release_job_runs_one_offline_page_against_the_pool_volume():
    job = release()
    assert (job["apiVersion"], job["kind"]) == ("batch/v1", "Job")
    # generateName: `kubectl create -f` makes a new Job each time; `kubectl apply` refuses.
    assert "name" not in job["metadata"]
    assert job["metadata"]["generateName"] == "research-worker-release-"
    assert job["metadata"]["namespace"] == "research-test"
    spec = job["spec"]
    assert spec["backoffLimit"] == 0
    assert spec["activeDeadlineSeconds"] == 3600
    pod_spec = spec["template"]["spec"]
    assert pod_spec["restartPolicy"] == "Never"
    assert pod_spec["automountServiceAccountToken"] is False
    assert pod_spec["nodeSelector"] == {"kubernetes.io/arch": "amd64"}
    (container,) = pod_spec["containers"]
    assert container["command"] == [
        "sandbox-science-worker",
        "artifact-retention",
        "--settings",
        "/private/worker.toml",
        "--limit",
        "100",
        "--apply",
    ]
    volumes = {volume["name"]: volume for volume in pod_spec["volumes"]}
    assert volumes["data"]["persistentVolumeClaim"]["claimName"] == "research-pool-data"
    assert volumes["worker-source"]["secret"]["secretName"] == "test-worker"
    assert [init["name"] for init in pod_spec["initContainers"]] == ["copy-worker"]
    assert {"name": "SS_LOG_FORMAT", "value": "json"} in container["env"]


def test_release_job_preview_and_next_page():
    command = release(apply=False, after="a" * 64)["spec"]["template"]["spec"]["containers"][0][
        "command"
    ]
    assert "--apply" not in command
    assert command[-2:] == ["--after", "a" * 64]
    with pytest.raises(ValueError, match="SHA-256"):
        release(after="../../etc")


def test_the_rendered_release_command_parses():
    from sandbox_science.worker.cli import main as worker

    command = release(after="b" * 64)["spec"]["template"]["spec"]["containers"][0]["command"]
    # The settings file does not exist here: the command fails reading it, not parsing.
    assert worker(command[1:]) == 1


def test_release_job_has_no_network_and_no_service_selects_it():
    items = objects()
    labels = release()["spec"]["template"]["metadata"]["labels"]
    assert labels["app.kubernetes.io/component"] == "worker-release"
    for item in items:
        if item["kind"] == "NetworkPolicy":
            selector = item["spec"]["podSelector"]["matchLabels"]
            if set(selector.items()) <= set(labels.items()):
                assert item["metadata"]["name"] == "research-deny"
        if item["kind"] == "Service":
            assert not set(item["spec"]["selector"].items()) <= set(labels.items())


def test_cli_writes_the_release_job_without_overwriting(tmp_path, capsys):
    config = tmp_path / "deployment.toml"
    config.write_text(toml.dumps(values()))
    output = tmp_path / "release.json"
    assert main(["release-job", "--config", str(config), "--output", str(output)]) == 0
    assert json.loads(output.read_text())["kind"] == "Job"
    assert "kubectl create -f" in capsys.readouterr().out
    assert main(["release-job", "--config", str(config), "--output", str(output)]) == 1
    preview = tmp_path / "preview.json"
    arguments = ["release-job", "--config", str(config), "--output", str(preview), "--preview"]
    assert main(arguments) == 0
    assert "--apply" not in preview.read_text()
    bad = tmp_path / "bad.json"
    arguments = ["release-job", "--config", str(config), "--output", str(bad), "--after", "x"]
    assert main(arguments) == 1
    assert not bad.exists()


def operation(words, config: BundleConfig | None = None) -> dict:
    from sandbox_science.launcher.kubernetes_bundle import worker_operation_job

    return json.loads(json.dumps(worker_operation_job(config or configured(), words)))


def pod_of(job: dict) -> dict:
    return job["spec"]["template"]["spec"]


def selects(policy: dict, labels: dict) -> bool:
    return set(policy["spec"]["podSelector"]["matchLabels"].items()) <= set(labels.items())


def test_worker_operation_job_runs_the_command_on_the_pool_volume_like_the_release_job():
    job = operation(["child-environments", "release", "--superseded", "p1-child-0123456789ab"])
    assert (job["apiVersion"], job["kind"]) == ("batch/v1", "Job")
    assert "name" not in job["metadata"]
    assert job["metadata"]["generateName"] == "research-worker-operation-"
    assert job["metadata"]["namespace"] == "research-test"
    spec = job["spec"]
    assert (spec["backoffLimit"], spec["activeDeadlineSeconds"]) == (0, 3600)
    pod_spec = pod_of(job)
    assert pod_spec["restartPolicy"] == "Never"
    assert pod_spec["automountServiceAccountToken"] is False
    (container,) = pod_spec["containers"]
    assert container["command"] == [
        "sandbox-science-worker",
        "child-environments",
        "release",
        "--settings",
        "/private/worker.toml",
        "--superseded",
        "p1-child-0123456789ab",
    ]
    volumes = {volume["name"]: volume for volume in pod_spec["volumes"]}
    assert volumes["data"]["persistentVolumeClaim"]["claimName"] == "research-pool-data"
    assert volumes["worker-source"]["secret"]["secretName"] == "test-worker"
    assert [init["name"] for init in pod_spec["initContainers"]] == ["copy-worker"]
    assert {"name": "SS_LOG_FORMAT", "value": "json"} in container["env"]


def test_offline_worker_jobs_mount_the_pool_workers_directories_only():
    data = values()
    data["worker"] = {"environment": {"HOME": "/var/lib/sandbox-science/worker-home"}}
    config = configured(data)
    worker = pool_containers(data)["worker"]
    for job in (release(config), operation(["child-environments", "list"], config)):
        (container,) = pod_of(job)["containers"]
        assert data_mounts(container) == data_mounts(worker)
        assert "/var/lib/sandbox-science" not in {m["mountPath"] for m in container["volumeMounts"]}


def test_worker_operation_job_has_the_release_jobs_hardening_and_the_workers_environment():
    released = pod_of(release())["containers"][0]
    (container,) = pod_of(operation(["environments", "reconcile", "p1-env"]))["containers"]
    for key in ("securityContext", "resources", "env", "volumeMounts", "imagePullPolicy", "image"):
        assert container[key] == released[key]
    assert pod_of(operation(["environments", "reconcile", "p1-env"])) == {
        **pod_of(release()),
        "containers": [{**released, "name": "worker-operation", "command": container["command"]}],
    }
    assert container["securityContext"]["readOnlyRootFilesystem"] is True


def test_worker_operation_pod_gets_the_pools_network_and_no_service_account_token():
    job = operation(["child-environments", "list"])
    labels = job["spec"]["template"]["metadata"]["labels"]
    assert labels["app.kubernetes.io/component"] == "pool"
    assert labels["sandbox-science.io/offline-job"] == "worker-operation"
    # The Job itself is not labelled as the pool, so a selector for the pool never lists it.
    assert job["metadata"]["labels"]["app.kubernetes.io/component"] == "worker-operation"
    selecting = {
        item["metadata"]["name"]: item
        for item in objects()
        if item["kind"] == "NetworkPolicy" and selects(item, labels)
    }
    assert set(selecting) == {"research-deny", "research-pool"}
    # The pool's egress is what admits the gateway.
    assert any(GATEWAY_PODS in rule["to"] for rule in selecting["research-pool"]["spec"]["egress"])
    # The default-deny policy alone selects a release Job, which has no network.
    plain = release()["spec"]["template"]["metadata"]["labels"]
    assert {
        item["metadata"]["name"]
        for item in objects()
        if item["kind"] == "NetworkPolicy" and selects(item, plain)
    } == {"research-deny"}


def test_worker_operation_job_is_never_part_of_the_applied_bundle():
    assert not any("worker-operation" in json.dumps(item) for item in objects())


@pytest.mark.parametrize(
    ("words", "tail"),
    [
        (["child-environments", "list"], []),
        (["child-environments", "list", "--phase", "retained"], ["--phase", "retained"]),
        (["child-environments", "release", "p1-child-1"], ["p1-child-1"]),
        (["environments", "reconcile", "--no-wait", "p1-env.2"], ["--no-wait", "p1-env.2"]),
    ],
)
def test_rendered_worker_operation_commands_parse_as_the_workers_own(words, tail):
    from sandbox_science.worker.cli import main as worker

    command = pod_of(operation(words))["containers"][0]["command"]
    head = ["sandbox-science-worker", *words[:2], "--settings", "/private/worker.toml"]
    assert command == [*head, *tail]
    # The settings file does not exist here: the command fails reading it, not parsing.
    assert worker(command[1:]) == 1


@pytest.mark.parametrize(
    "words",
    [
        [],
        ["child-environments"],
        ["environments", "list"],
        ["policy", "add", "p1"],
        ["artifact-retention"],
        ["serve", "--settings", "/private/worker.toml"],
        ["child-environments", "release"],
        ["child-environments", "release", "a", "b"],
        ["child-environments", "release", "--settings", "x", "a"],
        ["child-environments", "release", "--superseded", "--superseded", "a"],
        ["child-environments", "release", "-x", "a"],
        ["child-environments", "release", "../escape"],
        ["child-environments", "release", "a b"],
        ["child-environments", "release", "-rf"],
        ["child-environments", "release", "a;rm"],
        ["child-environments", "release", "x" * 129],
        ["child-environments", "list", "--phase", "weird"],
        ["child-environments", "list", "--phase"],
        ["child-environments", "list", "extra"],
        ["environments", "reconcile", "--superseded", "p1-env"],
        ["environments", "reconcile", "p1-env", "--no-wait"],
    ],
)
def test_worker_operation_job_refuses_anything_but_the_documented_commands(words):
    with pytest.raises(ValueError, match=r"offline Job runs|takes"):
        operation(words)


def test_cli_writes_the_worker_operation_job_without_overwriting(tmp_path, capsys):
    config = tmp_path / "deployment.toml"
    config.write_text(toml.dumps(values()))
    output = tmp_path / "operation.json"
    base = ["worker-job", "--config", str(config), "--output", str(output)]
    arguments = [*base, "child-environments", "release", "--superseded", "p1-child-1"]
    assert main(arguments) == 0
    command = json.loads(output.read_text())["spec"]["template"]["spec"]["containers"][0]["command"]
    assert command[-2:] == ["--superseded", "p1-child-1"]
    assert "kubectl create -f" in capsys.readouterr().out
    assert main(arguments) == 1  # no overwrite
    other = tmp_path / "other.json"
    base = ["worker-job", "--config", str(config), "--output", str(other)]
    assert main([*base, "environments", "reconcile", "--no-wait", "p1-env"]) == 0
    assert json.loads(other.read_text())["spec"]["template"]["spec"]["containers"][0]["command"][
        1:3
    ] == ["environments", "reconcile"]
    bad = tmp_path / "bad.json"
    base = ["worker-job", "--config", str(config), "--output", str(bad)]
    assert main([*base, "environments", "reconcile", "../x"]) == 1
    assert not bad.exists()
    assert "environment ID" in capsys.readouterr().err


DIRECT = {
    "project": "crypto",
    "servers": {
        "crypto-research-mcp": {"credentials": {"CF-Access-Client-Id": "CF_ACCESS_CLIENT_ID"}}
    },
    "provider_secret": "research-mcp-provider",
}


def test_the_direct_path_links_the_manager_to_the_worker_and_registers_its_provider():
    data = values() | {"mcp_direct": DIRECT}
    config = configured(data)
    items = objects(config)
    manager_labels = {
        "app.kubernetes.io/part-of": "research",
        "app.kubernetes.io/component": "runtime-manager",
    }
    pool_labels = {"app.kubernetes.io/part-of": "research", "app.kubernetes.io/component": "pool"}
    worker = {"protocol": "TCP", "port": 8100}
    # The manager reaches the worker, which binds the runtime's sandbox, and nothing else new.
    manager = _policy("research-runtime-manager", config)
    assert manager["egress"][-1] == {
        "to": [{"podSelector": {"matchLabels": pool_labels}}],
        "ports": [worker],
    }
    assert manager["egress"][:-1] == _policy("research-runtime-manager")["egress"]
    assert manager["ingress"] == []
    pool = _policy("research-pool", config)
    assert {"from": [{"podSelector": {"matchLabels": manager_labels}}], "ports": [worker]} in (
        pool["ingress"]
    )
    spec = pod(items, "runtime-manager")
    # Its Secret projects the worker token and the direct path's site files beside its keys.
    copy = next(init for init in spec["initContainers"] if init["name"] == "copy-runtime-manager")
    projected = {pair[0] for pair in json.loads(copy["args"][-1])}
    assert {
        "manager-worker.token",
        "agent-mcp-project-policy.yaml",
        "agent-mcp-ceiling.yaml",
        "agent-mcp-targets.yaml",
    } <= projected
    # The provider's Secret reaches one init container, as its environment, after the copy.
    names = [init["name"] for init in spec["initContainers"]]
    assert names[-1] == "register-mcp-provider"
    assert names.index("copy-runtime-manager") < names.index("register-mcp-provider")
    register = spec["initContainers"][-1]
    # Only the provider's two keys, by name: never every key of the Secret.
    assert "envFrom" not in register
    secret_keys = [
        (item["name"], item["valueFrom"]["secretKeyRef"])
        for item in register["env"]
        if "valueFrom" in item
    ]
    assert secret_keys == [
        (key, {"name": "research-mcp-provider", "key": key})
        for key in ("CF_ACCESS_CLIENT_ID", "CF_ACCESS_CLIENT_SECRET")
    ]
    assert register["command"] == [
        "python3",
        "-I",
        "-m",
        "sandbox_science.launcher.access_provider",
    ]
    # On the direct path it creates or updates the provider at each start of the Pod, and
    # mounts none of the manager's state.
    assert register["args"] == [
        "--from-environment",
        "--openshell",
        "/usr/local/bin/openshell",
        "--provider",
        "crypto-research-mcp",
    ]
    environment = {item["name"]: item["value"] for item in register["env"] if "value" in item}
    assert environment["XDG_CONFIG_HOME"] == "/private/xdg"
    assert {mount["mountPath"]: mount.get("readOnly") for mount in register["volumeMounts"]} == {
        "/private": True,
        "/tmp": None,
    }
    referenced = [
        (container["name"], variable["valueFrom"]["secretKeyRef"]["name"])
        for item in items
        if item["kind"] == "Deployment"
        for container in [
            *item["spec"]["template"]["spec"]["containers"],
            *item["spec"]["template"]["spec"]["initContainers"],
        ]
        for variable in container.get("env", [])
        if "valueFrom" in variable
    ]
    assert referenced == [("register-mcp-provider", "research-mcp-provider")] * 2
    assert not any(
        "envFrom" in container
        for item in items
        if item["kind"] == "Deployment"
        for container in [
            *item["spec"]["template"]["spec"]["containers"],
            *item["spec"]["template"]["spec"]["initContainers"],
        ]
    )
    # Without it, nothing of the direct path is rendered.
    plain = pod(objects(), "runtime-manager")
    assert "register-mcp-provider" not in [init["name"] for init in plain["initContainers"]]


def test_the_direct_path_is_bounded_and_names_its_servers():
    for change, message in (
        ({"servers": {}}, "servers"),
        ({"about": {"other": "x"}}, "mcp_direct.about and index"),
        ({"provider_secret": "Not_A_Name"}, "provider_secret"),
        ({"provider": "ss-mcp-crypto-research-mcp"}, "registrar's own"),
    ):
        with pytest.raises(Exception, match=message):
            configured(values() | {"mcp_direct": DIRECT | change})


def test_the_direct_path_wires_the_workspaces_mcp_view_and_check_through_control():
    # As `sandbox-science up` does (D98): the workspace shows the project's servers and asks
    # control, with a token of its own, for the user's "Check availability".
    data = values() | {"mcp_direct": DIRECT | {"about": {"crypto-research-mcp": "Papers"}}}
    config = configured(data)
    items = objects(config)
    command = workspace_command(items)
    tail = command[command.index("--mcp-project") :]
    assert tail == [
        "--mcp-project", "crypto",
        "--mcp-service", "crypto-research-mcp=Papers",
        "--mcp-check", "https://research-control.research-test.svc:8443",
        "--mcp-check-token-file", "/private/mcp-check-token",
        "--mcp-check-ca-file", "/private/worker-ca.crt",
    ]  # fmt: skip
    # The token reaches only the workspace's projection; control gets its digest.
    spec = pod(items, "app")
    projected = {
        init["name"]: {pair[0] for pair in json.loads(init["args"][-1])}
        for init in spec["initContainers"]
        if init["name"].startswith("copy-")
    }
    assert "mcp-check-token" in projected["copy-workspace"]
    assert "mcp-check-token" not in projected["copy-control"]
    assert "mcp-check-token.sha256" in projected["copy-control"]
    for component in ("pool", "runtime-manager"):
        for init in pod(items, component)["initContainers"]:
            if init["name"].startswith("copy-"):
                assert "mcp-check-token" not in init["args"][-1]
    # The workspace reaches control's port in its own Pod, and nothing else new.
    app_labels = {"app.kubernetes.io/part-of": "research", "app.kubernetes.io/component": "app"}
    own = {"podSelector": {"matchLabels": app_labels}}
    control_port = [{"protocol": "TCP", "port": 8443}]
    app = _policy("research-app", config)
    plain = _policy("research-app")
    assert app["ingress"] == [*plain["ingress"], {"from": [own], "ports": control_port}]
    assert app["egress"] == [*plain["egress"], {"to": [own], "ports": control_port}]
    # Without [mcp_direct], the workspace has no MCP view and no check.
    assert not any(flag.startswith("--mcp") for flag in workspace_command(objects()))
    # No other Secret may project the workspace's token.
    for role in ("control", "worker", "middleware"):
        changed = values() | {"mcp_direct": DIRECT}
        changed["secrets"][role]["extra_files"] = ["mcp-check-token"]
        with pytest.raises(ValidationError, match="availability-check token"):
            configured(changed)


@pytest.mark.parametrize("direct", [False, True])
def test_the_rendered_bundle_has_no_mcp_proxy_part_or_image(direct: bool):
    # The MCP proxy retired (D98, 2026-10-26): nothing of it is rendered.
    data = with_maintenance(values() | ({"mcp_direct": DIRECT} if direct else {}))
    rendered = json.dumps(render(configured(data)))
    for name in ("mcp-proxy", "mcp_proxy", "McpProxy", "sandbox-science-mcp-proxy"):
        assert name not in rendered


def test_every_rendered_pod_names_the_registry_pull_secret():
    # The images are private: each Pod names the namespace's pull Secret itself rather than
    # relying on the default ServiceAccount carrying it (docs/KUBERNETES-PREP.md, step 1).
    def pod_specs(data: dict) -> list[dict]:
        config = configured(data)
        items = objects(config)
        specs = [pod(items, component) for component in ("app", "pool", "runtime-manager")]
        specs.append(maintenance_pod(items))
        specs.append(release(config)["spec"]["template"]["spec"])
        return specs

    data = with_maintenance(values() | {"mcp_direct": DIRECT})
    for spec in pod_specs(data):
        assert spec["imagePullSecrets"] == [{"name": "ghcr-pull"}]
    data["image_pull_secret"] = "site-registry"
    for spec in pod_specs(data):
        assert spec["imagePullSecrets"] == [{"name": "site-registry"}]
    for bad in ("", "Bad_Name", "x" * 64):
        with pytest.raises(ValidationError):
            configured(values() | {"image_pull_secret": bad})


def test_hs256_forward_auth_reads_the_secret_and_reaches_nothing():
    """D104 amended: Authentik 2026.8's proxy providers sign with the client secret. The
    workspace reads it from its own Secret; no egress to Authentik is rendered."""
    items = objects(configured(with_hs256()))
    command = workspace_command(items)
    assert command[command.index("--forward-auth-algorithm") + 1] == "HS256"
    assert command[command.index("--forward-auth-secret-file") + 1] == (
        "/private/authentik-client-secret"
    )
    assert "--forward-auth-jwks-url" not in command
    assert command[command.index("--forward-auth-admin-group") + 1] == "atlas-admins"
    policy = named(items, "NetworkPolicy", "research-ingress")["spec"]
    assert policy["policyTypes"] == ["Ingress"]
    assert "egress" not in policy
    # Only the workspace's Secret projects the client secret.
    config = configured(with_hs256())
    assert "authentik-client-secret" in projected_files(config, "workspace")
    for role in ("control", "worker", "middleware", "runtime-manager"):
        assert "authentik-client-secret" not in projected_files(config, role)
    assert "authentik-client-secret" not in projected_files(
        configured(with_forward_auth()), "workspace"
    )
    rendered = json.dumps(items)
    assert "authentik-client-secret" in rendered  # the projected key's name only


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (lambda: with_hs256(jwks_url=FORWARD_AUTH["jwks_url"]), "HS256 takes the client secret"),
        (lambda: with_hs256(authentik=FORWARD_AUTH["authentik"]), "HS256 takes the client secret"),
        (lambda: with_forward_auth(jwks_url=None), "RS256 needs jwks_url"),
        (lambda: with_forward_auth(authentik=None), "RS256 needs jwks_url"),
        (lambda: with_forward_auth(algorithm="none"), "algorithm"),
        (lambda: with_forward_auth(algorithm="HS384"), "algorithm"),
    ],
)
def test_the_algorithm_is_pinned_with_its_key(data, message):
    with pytest.raises(ValidationError, match=message):
        configured(data())
    missing = with_forward_auth()
    del missing["ingress"]["forward_auth"]["algorithm"]
    with pytest.raises(ValidationError, match="algorithm"):
        configured(missing)


def test_no_extra_files_names_the_client_secret():
    data = with_hs256()
    data["secrets"]["control"]["extra_files"] = ["authentik-client-secret"]
    with pytest.raises(ValidationError, match="no extra_files names Authentik's client secret"):
        configured(data)


@pytest.mark.parametrize("cache", [False, True])
def test_with_a_cache_the_middleware_and_the_cache_get_the_attribution_key(cache: bool):
    spec = pod(objects(configured(with_cache() if cache else values())), "pool")
    sources = {
        volume["name"]: [item["key"] for item in volume["secret"]["items"]]
        for volume in spec["volumes"]
        if "secret" in volume
    }
    assert ("cache-attribution.key" in sources["middleware-source"]) == cache
    if cache:
        assert "cache-attribution.key" in sources["cache-source"]
    assert "cache-attribution.key" not in sources["worker-source"]


# The runtime's workspace volumes: the manager's one, opt-in, Kubernetes authority

API_SERVER = {"peer": {"cidr": "192.0.2.30/32"}, "ports": [6443]}


def with_volumes(**changes: object) -> dict:
    data = values()
    data["sandboxes"] = {"namespace": "research-runtimes"}
    data["runtime_manager"]["volumes"] = {"kubernetes_api": [API_SERVER], **changes}
    return data


def kinds(items: list[dict], kind: str) -> list[dict]:
    return [item for item in items if item["kind"] == kind]


def test_runtime_volumes_give_the_manager_alone_a_narrow_kubernetes_authority():
    items = objects(configured(with_volumes()))
    (account,) = kinds(items, "ServiceAccount")
    assert account["metadata"] == {
        "name": "research-runtime-manager",
        "namespace": "research-test",
        "labels": account["metadata"]["labels"],
    }
    assert account["automountServiceAccountToken"] is False
    roles = {item["metadata"]["namespace"]: item["rules"] for item in kinds(items, "Role")}
    read = ["get", "list"]
    # No Pod or Job: neither decides a volume, and their specs carry literal values.
    assert roles == {
        "research-runtimes": [
            {"apiGroups": [""], "resources": ["persistentvolumeclaims"], "verbs": read},
            {"apiGroups": ["agents.x-k8s.io"], "resources": ["sandboxes"], "verbs": read},
        ],
        "longhorn-system": [
            {"apiGroups": ["longhorn.io"], "resources": ["nodes"], "verbs": read},
            {
                "apiGroups": ["longhorn.io"],
                "resources": ["settings"],
                "resourceNames": [
                    "storage-over-provisioning-percentage",
                    "storage-minimal-available-percentage",
                ],
                "verbs": ["get"],
            },
        ],
    }
    assert {item["metadata"]["name"] for item in kinds(items, "Role")} == {
        "research-test.research.runtime-volumes"
    }
    (cluster_role,) = kinds(items, "ClusterRole")
    assert cluster_role["metadata"]["name"] == "research-test.research.runtime-volumes"
    assert "namespace" not in cluster_role["metadata"]
    assert cluster_role["rules"] == [
        {"apiGroups": [""], "resources": ["persistentvolumes"], "verbs": [*read, "patch"]},
        {"apiGroups": [""], "resources": ["nodes"], "verbs": read},
        {"apiGroups": ["node.k8s.io"], "resources": ["runtimeclasses"], "verbs": ["get"]},
    ]
    subject = {
        "kind": "ServiceAccount",
        "name": "research-runtime-manager",
        "namespace": "research-test",
    }
    bindings = [*kinds(items, "RoleBinding"), *kinds(items, "ClusterRoleBinding")]
    assert len(bindings) == 3
    assert all(binding["subjects"] == [subject] for binding in bindings)
    assert {binding["roleRef"]["name"] for binding in bindings} == {
        "research-test.research.runtime-volumes"
    }
    assert {binding["metadata"]["name"] for binding in bindings} == {
        "research-test.research.runtime-volumes"
    }
    # The one write verb anywhere is the PV patch.
    writes = {
        verb
        for role in [*kinds(items, "Role"), cluster_role]
        for rule in role["rules"]
        for verb in rule["verbs"]
    } - {"get", "list"}
    assert writes == {"patch"}
    assert {item["apiVersion"] for item in [*kinds(items, "Role"), *bindings, cluster_role]} == {
        "rbac.authorization.k8s.io/v1"
    }
    # Applied before the Deployment that names it.
    assert items.index(account) < items.index(
        named(items, "Deployment", "research-runtime-manager")
    )
    manager = pod(items, "runtime-manager")
    assert manager["serviceAccountName"] == "research-runtime-manager"
    assert manager["automountServiceAccountToken"] is False
    (volume,) = [volume for volume in manager["volumes"] if volume["name"] == "kubernetes-api"]
    sources = volume["projected"]["sources"]
    assert sources[0] == {"serviceAccountToken": {"path": "token", "expirationSeconds": 3600}}
    assert sources[1]["configMap"]["name"] == "kube-root-ca.crt"
    (container,) = manager["containers"]
    assert {
        "name": "kubernetes-api",
        "mountPath": str(SERVICE_ACCOUNT),
        "readOnly": True,
    } in container["volumeMounts"]
    for component in ("app", "pool"):
        spec = pod(items, component)
        assert "serviceAccountName" not in spec
        assert all(volume["name"] != "kubernetes-api" for volume in spec["volumes"])
    egress = _policy("research-runtime-manager", configured(with_volumes()))["egress"]
    assert {
        "to": [{"ipBlock": {"cidr": "192.0.2.30/32"}}],
        "ports": [{"protocol": "TCP", "port": 6443}],
    } in egress


def test_the_admission_policy_binds_the_managers_account_and_denies():
    """Its rule is checked whole below (``test_the_admission_policy_is_exactly_its_rule``)."""
    items = objects(configured(with_volumes()))
    (policy,) = kinds(items, "ValidatingAdmissionPolicy")
    (binding,) = kinds(items, "ValidatingAdmissionPolicyBinding")
    assert policy["apiVersion"] == binding["apiVersion"] == "admissionregistration.k8s.io/v1"
    spec = policy["spec"]
    assert spec["failurePolicy"] == "Fail"
    assert spec["matchConditions"] == [
        {
            "name": "runtime-manager",
            "expression": "request.userInfo.username == "
            '"system:serviceaccount:research-test:research-runtime-manager"',
        }
    ]
    assert binding["spec"] == {
        "policyName": policy["metadata"]["name"],
        "validationActions": ["Deny"],
    }
    assert re.fullmatch(RUNTIME_CLAIM, "workspace-default--ss-orch-0123456789")
    assert not re.fullmatch(RUNTIME_CLAIM, "workspace-default--ss-0123456789abcdef")
    assert not re.fullmatch(RUNTIME_CLAIM, "workspace-a/b--ss-orch-0123456789")


def test_without_runtime_volumes_no_pod_has_kubernetes_authority():
    items = objects()
    assert not [
        item
        for item in items
        if item["kind"]
        in (
            "ServiceAccount",
            "Role",
            "RoleBinding",
            "ClusterRole",
            "ClusterRoleBinding",
            "ValidatingAdmissionPolicy",
            "ValidatingAdmissionPolicyBinding",
        )
    ]
    for component in ("app", "pool", "runtime-manager"):
        spec = pod(items, component)
        assert "serviceAccountName" not in spec
        assert spec["automountServiceAccountToken"] is False
        assert all("projected" not in volume for volume in spec["volumes"])
        for container in spec["containers"]:
            assert all(mount["name"] != "kubernetes-api" for mount in container["volumeMounts"])
    egress = _policy("research-runtime-manager")["egress"]
    assert all("ipBlock" not in peer for rule in egress for peer in rule["to"])


def test_without_longhorn_no_longhorn_role_is_rendered():
    items = objects(configured(with_volumes(longhorn_namespace=None)))
    assert [role["metadata"]["namespace"] for role in kinds(items, "Role")] == ["research-runtimes"]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"sandboxes": None}, "requires \\[sandboxes\\]"),
        (
            {"kubernetes_api": [{"peer": {"cidr": "192.0.2.0/24"}, "ports": [6443]}]},
            "single addresses",
        ),
        (
            {
                "kubernetes_api": [
                    {
                        "peer": {"namespace_labels": {"kubernetes.io/metadata.name": "default"}},
                        "ports": [443],
                    }
                ]
            },
            "single addresses",
        ),
        ({"kubernetes_api": []}, "at least 1"),
        ({"keep": 17}, "less than or equal to 16"),
        ({"size": "twenty"}, "pattern"),
    ],
)
def test_unsafe_runtime_volume_sections_are_refused(change: dict, message: str):
    data = with_volumes()
    if "sandboxes" in change:
        del data["sandboxes"]
    else:
        data["runtime_manager"]["volumes"] |= change
    with pytest.raises(ValidationError, match=message):
        configured(data)


def test_the_manager_reads_its_token_where_the_bundle_mounts_it():
    settings = ManagerVolumes(
        namespace="research-runtimes",
        admission_policy="research.research.runtime-volumes",
        manager_namespace="research",
        manager_claim="research-runtime-manager-data",
    )
    assert str(settings.token_file).startswith(SERVICE_ACCOUNT)
    assert Path(SERVICE_ACCOUNT) == MANAGER_SERVICE_ACCOUNT


def test_the_policy_is_applied_before_the_rights_it_narrows():
    items = objects(configured(with_volumes()))
    kinds_in_order = [item["kind"] for item in items]
    first_right = min(
        kinds_in_order.index(kind)
        for kind in ("ServiceAccount", "Role", "RoleBinding", "ClusterRole", "ClusterRoleBinding")
    )
    assert kinds_in_order.index("ValidatingAdmissionPolicy") < first_right
    assert kinds_in_order.index("ValidatingAdmissionPolicyBinding") < first_right


def test_the_manager_looks_for_the_refusal_the_policy_gives():
    """The dry run passes only on the policy's own message, which the fake cluster gives too."""
    (policy,) = kinds(objects(configured(with_volumes())), "ValidatingAdmissionPolicy")
    (validation,) = policy["spec"]["validations"]
    assert validation["message"] == RUNTIME_VOLUME_POLICY_MESSAGE == FAKE_POLICY_MESSAGE


# The admission policy's rule, whole (review S1, N2)

UNCHANGED_FIELDS = (
    "metadata.labels",
    "metadata.annotations",
    "metadata.finalizers",
    "metadata.ownerReferences",
    "spec.accessModes",
    "spec.storageClassName",
    "spec.mountOptions",
    "spec.nodeAffinity",
    "spec.csi",
    "spec.volumeAttributesClassName",
    "spec.claimRef",
    "spec.capacity",
)
RULE = (
    'request.operation == "UPDATE"',
    '!has(request.subResource) || request.subResource == ""',
    'oldObject.status.phase == "Released"',
    "has(oldObject.spec.claimRef) && has(object.spec.claimRef)",
    'oldObject.spec.claimRef.namespace == "research-runtimes"',
    "oldObject.spec.claimRef.name.matches("
    '"^workspace-[a-z0-9]([-a-z0-9]*[a-z0-9])?--ss-orch-[0-9a-f]{10}$")',
    'oldObject.spec.persistentVolumeReclaimPolicy == "Retain"',
    'object.spec.persistentVolumeReclaimPolicy == "Delete"',
    "!has(oldObject.metadata.annotations)"
    ' || !("sandbox-science.io/keep" in oldObject.metadata.annotations)',
    *(
        "has(dyn(object.spec).capacity) == has(dyn(oldObject.spec).capacity)"
        " && (!has(dyn(object.spec).capacity)"
        " || dyn(object.spec).capacity == dyn(oldObject.spec).capacity)"
        if field == "spec.capacity"
        else f"has(object.{field}) == has(oldObject.{field})"
        f" && (!has(object.{field}) || object.{field} == oldObject.{field})"
        for field in UNCHANGED_FIELDS
    ),
)
"""The rule as the bundle without ``openshell_workspace`` renders it, clause by clause."""


def policy_rule(items: list[dict]) -> str:
    (policy,) = kinds(items, "ValidatingAdmissionPolicy")
    (validation,) = policy["spec"]["validations"]
    return validation["expression"]


def test_the_admission_policy_is_exactly_its_rule():
    assert policy_rule(objects(configured(with_volumes()))) == " && ".join(
        f"({clause})" for clause in RULE
    )


@pytest.mark.parametrize("dropped", range(len(RULE)))
def test_a_weakened_rule_fails_the_exact_check(monkeypatch: pytest.MonkeyPatch, dropped: int):
    """Each clause is the exact check's: a rule without any one of them is not the rule."""
    from sandbox_science.launcher import kubernetes_bundle

    whole = kubernetes_bundle.volume_policy_rule

    def weakened(*arguments: Any) -> tuple[str, ...]:
        rule = whole(*arguments)
        return rule[:dropped] + rule[dropped + 1 :]

    monkeypatch.setattr(kubernetes_bundle, "volume_policy_rule", weakened)
    assert policy_rule(objects(configured(with_volumes()))) != " && ".join(
        f"({clause})" for clause in RULE
    )


def test_the_capacity_clause_reads_through_dyn_and_no_other_field_does():
    """The server's schema leaves ``capacity`` unresolved for CEL's type checker, so its clause
    reads through ``dyn``; the checker can no longer catch a misspelt name there, so the clause
    is pinned whole. Every other field is read typed."""
    clauses = tuple(f"({clause})" for clause in RULE)
    capacity = [clause for clause in clauses if "capacity" in clause]
    assert capacity == [
        "(has(dyn(object.spec).capacity) == has(dyn(oldObject.spec).capacity)"
        " && (!has(dyn(object.spec).capacity)"
        " || dyn(object.spec).capacity == dyn(oldObject.spec).capacity))"
    ]
    assert capacity[0] in policy_rule(objects(configured(with_volumes())))
    assert [clause for clause in RULE if "dyn(" in clause] == [capacity[0][1:-1]]


def test_the_fakes_admission_keeps_the_same_fields_as_the_policy():
    """The fake cluster's mirror of the rule, which the manager's tests run against, keeps the
    fields the rendered rule keeps."""
    from .cluster_support import UNCHANGED

    assert tuple(f"{part}.{field}" for part, field in UNCHANGED) == UNCHANGED_FIELDS


def test_the_admission_policy_also_matches_status_updates_and_deletions():
    (policy,) = kinds(objects(configured(with_volumes())), "ValidatingAdmissionPolicy")
    assert policy["spec"]["matchConstraints"]["resourceRules"] == [
        {
            "apiGroups": [""],
            "apiVersions": ["v1"],
            "operations": ["UPDATE", "DELETE"],
            "resources": ["persistentvolumes", "persistentvolumes/status"],
        }
    ]


# The instance's OpenShell workspace (review S2)


def test_the_policy_pins_the_instances_openshell_workspace():
    rule = policy_rule(objects(configured(with_volumes(openshell_workspace="team-a"))))
    pinned = 'oldObject.spec.claimRef.name.matches("^workspace-team-a--ss-orch-[0-9a-f]{10}$")'
    assert rule == " && ".join(
        f"({pinned if 'claimRef.name.matches' in clause else clause})" for clause in RULE
    )


@pytest.mark.parametrize("workspace", ["Team", "a--b", "-a", "a_b", "a" * 64])
def test_an_openshell_workspace_that_is_no_dns_label_is_refused(workspace: str):
    with pytest.raises(ValidationError):
        configured(with_volumes(openshell_workspace=workspace))


def test_the_runtime_volumes_section_is_noticed_with_what_it_grants():
    (notice,) = [n for n in notices(configured(with_volumes())) if "runtime_manager.volumes" in n]
    for said in ("cluster-wide", "patch", "PersistentVolumes", "admission policy", "1.30"):
        assert said in notice
    assert not [n for n in notices(configured()) if "runtime_manager.volumes" in n]


# Connector sandboxes (opt-in, docs/specs/connector-sandboxes.md): off by default, the
# one-project direct path unchanged; with [connectors], control's connector listener and
# the two anchor claims of each connector project, which its connector sandboxes mount in
# turn.

SANDBOXES = {"namespace": "openshell-sandboxes"}
ANCHOR = {"openshell_workspace": "default"}


def with_connectors(**changes: object) -> dict:
    """Two projects with connector sandboxes, the server narrowed to one of them."""
    direct = {key: value for key, value in DIRECT.items() if key != "project"}
    servers = {
        "crypto-research-mcp": DIRECT["servers"]["crypto-research-mcp"],
        "papers": {"projects": ["lattice"]},
    }
    return values() | {
        "sandboxes": SANDBOXES,
        "mcp_direct": direct | {"projects": ["crypto", "lattice"], "servers": servers},
        "connectors": {"anchor": ANCHOR} | changes,
    }


def test_without_connectors_the_bundle_renders_the_direct_path_alone():
    for data in (
        values() | {"mcp_direct": DIRECT},
        values() | {"mcp_direct": DIRECT, "sandboxes": SANDBOXES},
    ):
        items = objects(configured(data))
        assert not any(
            item["kind"] == "PersistentVolumeClaim" and "anchor" in item["metadata"]["name"]
            for item in items
        )
        control = named(items, "Service", "research-control")
        assert [port["port"] for port in control["spec"]["ports"]] == [8443, 8444]
        app = _policy("research-app", configured(data))
        assert not any(port["port"] == 8445 for rule in app["ingress"] for port in rule["ports"])
        workspace = next(c for c in pod(items, "app")["containers"] if c["name"] == "workspace")
        assert "--source-schemes" not in workspace["command"]


def test_with_connectors_the_workspace_names_hosts_by_https_alone():
    """Review of M6: beside [connectors], [fetches] runs the managed skill sources' fetch
    sandboxes, which reach https origins alone (MC-35): the workspace is told so, and names
    a source's host, and asks the operator to list it, only for those."""
    items = objects(configured(with_connectors()))
    workspace = next(c for c in pod(items, "app")["containers"] if c["name"] == "workspace")
    schemes = workspace["command"].index("--source-schemes")
    assert workspace["command"][schemes + 1] == "https"
    assert "ssh" not in workspace["command"]


def test_connectors_need_the_anchor_claim_and_name_their_projects(tmp_path: Path):
    configured(with_connectors())
    for data, said in (
        (with_connectors() | {"connectors": {}}, "needs \\[connectors.anchor\\]"),
        (with_connectors(anchor=ANCHOR | {"mode": "shared"}), "Input should be 'pairs'"),
        (with_connectors(max=1), "more connector projects than connectors.max"),
        ({**with_connectors(), "sandboxes": None}, "needs \\[sandboxes\\]"),
        ({**with_connectors(), "mcp_direct": None}, "needs \\[mcp_direct\\]"),
        (values() | {"mcp_direct": with_connectors()["mcp_direct"]}, "need \\[connectors\\]"),
        (
            with_connectors(
                requests={"cpu_millicores": 2000, "memory_mib": 256, "ephemeral_storage_mib": 256}
            ),
            "exceeds its limit",
        ),
    ):
        with pytest.raises(ValidationError, match=said):
            configured(data)
    # load() reports these rules in their own words.
    message = bundle_error(tmp_path, with_connectors() | {"connectors": {}})
    assert "[connectors] needs [connectors.anchor]" in message


def bundle_error(tmp_path: Path, data: dict) -> str:
    """What ``load`` says of a bundle file holding ``data``."""
    path = tmp_path / "bundle.toml"
    path.write_text(toml.dumps(data))
    with pytest.raises(BundleError) as refused:
        load(path)
    return str(refused.value)


def test_connectors_render_each_projects_two_anchor_claims_and_the_connector_listener():
    """CS-39 as MC-28 amends it: two small read-write-once claims for each of ``[connectors]
    max`` slots in the sandbox namespace, labelled attachable for the instance's OpenShell
    workspace and with their slot, never a project, in the cluster's default class unless
    one is named, as the manager's settings name them; and control's connector listener."""
    for anchor, spec in (
        (ANCHOR, {}),
        (
            ANCHOR | {"storage_class": "replicated", "size": "128Mi"},
            {"storageClassName": "replicated"},
        ),
    ):
        config = configured(with_connectors(anchor=anchor))
        claims = [
            item
            for item in objects(config)
            if item["kind"] == "PersistentVolumeClaim" and "-anchor-" in item["metadata"]["name"]
        ]
        pairs = anchor_claims(config)
        assert len(pairs) == 8  # [connectors] max, by default
        assert sorted(item["metadata"]["name"] for item in claims) == sorted(
            claim for pair in pairs for claim in pair
        )
        for slot, (first, second) in enumerate(pairs):
            source = f"research-test\ndefault\n{slot}".encode()
            digest = hashlib.sha256(source).hexdigest()[:10]
            assert (first, second) == (
                f"research-anchor-{digest}-{slot}-a",
                f"research-anchor-{digest}-{slot}-b",
            )
        for claim in claims:
            assert claim["metadata"]["namespace"] == "openshell-sandboxes"
            labels = claim["metadata"]["labels"]
            assert labels["openshell.ai/sandbox-attachable"] == "true"
            assert labels["openshell.ai/sandbox-attachable-workspace"] == "default"
            assert "sandbox-science.io/connector-project" not in labels
            slot = int(labels["sandbox-science.io/connector-slot"])
            assert labels["sandbox-science.io/connector-namespace"] == "research-test"
            assert claim["metadata"]["name"] in pairs[slot]
            assert claim["spec"] == {
                "accessModes": ["ReadWriteOnce"],
                "volumeMode": "Filesystem",
                "resources": {"requests": {"storage": anchor.get("size", "64Mi")}},
                **spec,
            }
    items = objects(configured(with_connectors()))
    control = named(items, "Service", "research-control")
    assert {port["name"]: port["port"] for port in control["spec"]["ports"]} == {
        "control": 8443,
        "manager": 8444,
        "connector": 8445,
    }
    container = next(c for c in pod(items, "app")["containers"] if c["name"] == "control")
    assert {"name": "connector", "containerPort": 8445, "protocol": "TCP"} in container["ports"]


def test_two_instances_sharing_the_sandbox_namespace_get_distinct_anchor_claims():
    """Two instances may share one gateway's sandbox namespace: their claims' names hash
    their own namespace, their OpenShell workspace and the project together."""
    claims = [
        {
            (item["metadata"]["namespace"], item["metadata"]["name"])
            for item in objects(configured(data))
            if item["kind"] == "PersistentVolumeClaim" and "-anchor-" in item["metadata"]["name"]
        }
        for data in (with_connectors(), with_connectors() | {"namespace": "research-other"})
    ]
    assert claims[0]
    assert not claims[0] & claims[1]


def test_anchor_claims_are_small_named_apart_and_of_the_one_workspace():
    """The claims hold nothing: from 16Mi to 1Gi. Their names are a slot's, whatever the
    projects are called, and an anchor of another OpenShell workspace than the one the
    runtime's volumes name is refused."""
    for size in ("16Mi", "1Gi", "128Mi"):
        configured(with_connectors(anchor=ANCHOR | {"size": size}))
    for size in ("0Mi", "8Mi", "2Gi", "9999Gi"):
        with pytest.raises(ValidationError, match="from 16Mi to 1Gi"):
            configured(with_connectors(anchor=ANCHOR | {"size": size}))
    data = with_connectors()
    data["mcp_direct"] = data["mcp_direct"] | {
        "projects": ["p1195754", "p1501752"],
        "servers": {"crypto-research-mcp": DIRECT["servers"]["crypto-research-mcp"]},
    }
    names = [claim for pair in anchor_claims(configured(data)) for claim in pair]
    assert len(set(names)) == len(names) == 16
    for workspace, refused in (("default", False), ("another", True)):
        volumes = with_volumes(openshell_workspace=workspace)
        both = volumes | {
            "sandboxes": SANDBOXES,
            "mcp_direct": with_connectors()["mcp_direct"],
            "connectors": {"anchor": ANCHOR},
        }
        if refused:
            with pytest.raises(ValidationError, match="one OpenShell workspace"):
                configured(both)
        else:
            configured(both)


def test_with_connectors_the_init_container_mounts_the_marker_directory_alone():
    """With connectors the provider is updated only on request refresh-provider: the
    registering init container finds its marker in a directory of the manager's PVC that
    is all of the PVC it mounts, never the whole state directory."""
    spec = pod(objects(configured(with_connectors())), "runtime-manager")
    register = next(
        init for init in spec["initContainers"] if init["name"] == "register-mcp-provider"
    )
    assert register["args"][-2:] == [
        "--refresh-marker",
        str(DEFAULT_STATE / PROVIDER_DIRECTORY / PROVIDER_REFRESH),
    ]
    (state,) = [mount for mount in register["volumeMounts"] if mount["name"] == "data"]
    assert state == {
        "name": "data",
        "mountPath": str(DEFAULT_STATE / PROVIDER_DIRECTORY),
        "subPath": "runtime/provider",
    }


def test_the_marker_directory_is_made_before_the_init_container_mounts_it(tmp_path):
    """Kubelet makes a missing ``subPath`` as root when the container mounting it starts, and
    the manager refuses a marker directory not its own: the state helper, the first init
    container, makes it as the service's own before the registering one mounts it."""
    spec = pod(objects(configured(with_connectors())), "runtime-manager")
    names = [init["name"] for init in spec["initContainers"]]
    mounting = [
        init["name"]
        for init in spec["initContainers"]
        if any(mount.get("subPath") == "runtime/provider" for mount in init["volumeMounts"])
    ]
    assert names[0] == "initialize-state"
    assert spec["initContainers"][0]["args"][-2:] == ["--component", "runtime-manager"]
    assert mounting == ["register-mcp-provider"]
    helper = Path(__file__).resolve().parents[3] / "images/services/initialize_state.py"
    runpy.run_path(str(helper))["initialize"](tmp_path, "runtime-manager")
    assert (tmp_path / "runtime" / "provider").is_dir()


def test_port_8445_is_admitted_from_the_runtimes_supervisors_alone():
    """CS-9: the connector listener's one ingress is from ``network.runtimes``, the peers
    that select one gateway's supervisor Pods, whose sandboxes' traffic it is; no other
    policy or peer opens it. The app Pod reaches its own 8443 as on the direct path, for the
    workspace's reads of control's status and its checks (CS-20), and never 8445."""
    config = configured(with_connectors())
    items = objects(config)
    runtimes = [
        {
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "runtime"}},
            "podSelector": {
                "matchLabels": {
                    "openshell.ai/component": "supervisor",
                    "openshell.ai/gateway-id": "test-gateway-id",
                }
            },
        }
    ]
    opening = [
        (item["metadata"]["name"], rule)
        for item in items
        if item["kind"] == "NetworkPolicy"
        for rule in item["spec"].get("ingress", [])
        if any(port["port"] == 8445 for port in rule["ports"])
    ]
    assert opening == [
        ("research-app", {"from": runtimes, "ports": [{"protocol": "TCP", "port": 8445}]})
    ]
    app = _policy("research-app", config)
    plain = _policy("research-app", configured(values() | {"mcp_direct": DIRECT}))
    own = {
        "podSelector": {
            "matchLabels": {
                "app.kubernetes.io/part-of": "research",
                "app.kubernetes.io/component": "app",
            }
        }
    }
    for policy in (plain, app):
        assert {"from": [own], "ports": [{"protocol": "TCP", "port": 8443}]} in policy["ingress"]
        assert {"to": [own], "ports": [{"protocol": "TCP", "port": 8443}]} in policy["egress"]
    assert not any(port["port"] == 8445 for rule in app["egress"] for port in rule.get("ports", []))


def test_with_connectors_the_workspace_gets_every_server_and_controls_routes_no_project():
    """CS-20: control's status names each project's services, so the workspace is given the
    deployment's servers once each, one narrowed to a project included, and control's
    routes with its own check token, and no project; the token reaches only the
    workspace's projection, and control gets its digest."""
    items = objects(configured(with_connectors()))
    command = workspace_command(items)
    assert "--mcp-project" not in command
    assert command[command.index("--mcp-service") :] == [
        "--mcp-service", "crypto-research-mcp=",
        "--mcp-service", "papers=",
        "--mcp-check", "https://research-control.research-test.svc:8443",
        "--mcp-check-token-file", "/private/mcp-check-token",
        "--mcp-check-ca-file", "/private/worker-ca.crt",
    ]  # fmt: skip
    projected = {
        init["name"]: {pair[0] for pair in json.loads(init["args"][-1])}
        for init in pod(items, "app")["initContainers"]
        if init["name"].startswith("copy-")
    }
    assert "mcp-check-token" in projected["copy-workspace"]
    assert "mcp-check-token" not in projected["copy-control"]
    assert "mcp-check-token.sha256" in projected["copy-control"]
