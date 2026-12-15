# SPDX-License-Identifier: MIT
"""The deployment's configured servers, connector projects and packs as a managed file
(docs/specs/managed-connectors-and-skills.md, MC-50; fixture F14): the site's, written
into control's Secret with ``[connectors]`` and applied by control at its start, and the
host config's, which ``up`` applies as the file ``launcher``. The records are read back
through the orchestrator's operations, as control and the CLI read them."""

from __future__ import annotations

import asyncio
import io
import stat
import tomllib
import zipfile
from pathlib import Path
from typing import Any, cast

import pytest

from sandbox_science.launcher import managed_file, toml
from sandbox_science.launcher.config import load_config
from sandbox_science.launcher.kubernetes_config import MANAGED_FILE, projected_files
from sandbox_science.launcher.kubernetes_config import load as load_bundle
from sandbox_science.launcher.managed_file import host_document
from sandbox_science.launcher.state import Layout
from sandbox_science.orchestrator.confinement.server import ControlSettings
from sandbox_science.orchestrator.control import ControlStore, migrations
from sandbox_science.orchestrator.control.store import store_path
from sandbox_science.orchestrator.documents import USER
from sandbox_science.orchestrator.managed import ManagedRecords, Server, apply, load
from sandbox_science.orchestrator.managed.connectors import view
from sandbox_science.orchestrator.managed.declared import apply_at_start
from sandbox_science.orchestrator.skills import SkillStore, from_archive, snapshot

from .test_kubernetes_site import CONNECTORS, generate, site_file, site_values

TWO_PROJECTS: dict[str, Any] = {
    "projects": ["crypto", "notes"],
    "servers": {
        "crypto-research-mcp": {
            "credentials": {
                "CF-Access-Client-Id": "CF_ACCESS_CLIENT_ID",
                "CF-Access-Client-Secret": "CF_ACCESS_CLIENT_SECRET",
            }
        },
        "papers": {"projects": ["notes"]},
    },
    "about": {
        "crypto-research-mcp": "Cryptography research servers",
        "crypto-research-mcp/e-print-mcp": "IACR ePrint papers",
    },
    "index": ["crypto-research-mcp/e-print-mcp"],
    "provider": "research-portal",
    "provider_secret": "test-mcp-provider",
}


def _records(state: Path) -> dict[tuple[str, str], Any]:
    control = ControlStore(store_path(state))
    try:
        return {(r.kind, r.name): r for r in ManagedRecords(control).records()}
    finally:
        control.close()


def test_control_starts_with_the_sites_mcp_direct_as_file_owned_records(tmp_path):
    """F14, and what control then serves by (MC-26): the same projects, servers, provider
    and purposes as the site's ``[mcp_direct]``, owned by the file ``site``, each credential
    ``external``, which control's view of the records gives its runs and the owners."""
    output = generate(tmp_path, direct=True, connectors=CONNECTORS)
    secrets = output / "secrets/control"
    control = ControlSettings.model_validate_json((secrets / "control.json").read_text())
    assert str(control.managed_file) == f"/private/{MANAGED_FILE}"
    bundle = load_bundle(tmp_path / "inputs/bundle.toml")
    direct = bundle.mcp_direct
    assert direct is not None
    made = apply_at_start(tmp_path / "state", secrets / MANAGED_FILE)
    assert made is not None
    records = _records(tmp_path / "state")
    assert {r.owner for r in records.values()} == {"file:site"}
    store = ControlStore(store_path(tmp_path / "state"))
    try:
        found = view(store, control.projects)
    finally:
        store.close()
    assert found.served.projects == {
        project: bundle.connector_servers(project) for project in bundle.connector_projects()
    }
    assert set(found.servers) == set(direct.servers)
    assert found.about == dict(direct.about)
    assert found.shown is None
    served = found.served.servers["crypto-research-mcp"]
    assert served.provider == "crypto-research-mcp"  # the bundle's provider, adopted
    assert served.headers == dict(direct.servers["crypto-research-mcp"].credentials)
    server = cast(Server, records["server", "crypto-research-mcp"].body)
    assert server.about == direct.about["crypto-research-mcp"]
    credential = records["credential", "crypto-research-mcp"]
    assert (credential.state, credential.body.keys) == ("external", ("CF_ACCESS_CLIENT_ID",))
    # Control's next start changes nothing.
    again = apply_at_start(tmp_path / "state", secrets / MANAGED_FILE)
    assert again is not None
    assert {step.action for step in again.steps} == {"unchanged"}


def test_the_sites_servers_projects_and_purposes_keep_their_narrowings(tmp_path):
    """MC-30: each assignment as the configuration names it, a server named for some
    projects in those alone; what the index says of a server behind a portal is kept."""
    values = site_values(tmp_path, direct=True, connectors=CONNECTORS)
    bundle = tmp_path / "inputs/bundle.toml"
    document = tomllib.loads(bundle.read_text())
    document["mcp_direct"] = TWO_PROJECTS
    bundle.write_text(toml.dumps(document))
    site = site_file(tmp_path, values)
    from sandbox_science.launcher.kubernetes_site import plan, write
    from sandbox_science.launcher.kubernetes_site_config import load as load_site

    output = tmp_path / "out"
    write(output, plan(*load_site(site)))
    apply_at_start(tmp_path / "state", output / "secrets/control" / MANAGED_FILE)
    records = _records(tmp_path / "state")
    assert sorted(name for kind, name in records if kind == "assignment") == [
        "crypto/crypto-research-mcp",
        "notes/crypto-research-mcp",
        "notes/papers",
    ]
    portal = cast(Server, records["server", "crypto-research-mcp"].body)
    assert (portal.provider, portal.index) == ("research-portal", False)
    assert portal.behind["e-print-mcp"].model_dump() == {
        "about": "IACR ePrint papers",
        "index": True,
    }
    papers = cast(Server, records["server", "papers"].body)
    assert (papers.auth, papers.provider) == ("none", None)
    assert ("credential", "papers") not in records


def test_only_a_site_with_connectors_gives_control_a_managed_file(tmp_path):
    """Without ``[connectors]`` the Secrets stay as before connector sandboxes."""
    output = generate(tmp_path, direct=True)
    assert not (output / "secrets/control" / MANAGED_FILE).exists()
    bundle = load_bundle(tmp_path / "inputs/bundle.toml")
    assert MANAGED_FILE not in projected_files(bundle, "control")


def test_up_applies_the_host_configs_mcp_direct_and_packs_as_the_file_launcher(
    make_config, tmp_path
):
    """MC-50 on a host: the connector projects and their servers, the provider of
    ``provider_env_file`` as each server's, and each pack a source."""
    from .test_direct_mcp import direct_files

    direct_files(tmp_path)
    config = load_config(
        make_config(
            {
                "mcp_direct": {
                    "servers": {
                        "papers": {
                            "url": "https://mcp.example.test/mcp",
                            "credentials": {"CF-Access-Client-Id": "CF_ACCESS_CLIENT_ID"},
                        }
                    },
                    "providers": ["crypto-research-mcp"],
                    "index": ["papers"],
                },
                "skills": {"packs": {"crypto": {"git": "https://git.example/crypto.git"}}},
            }
        )
    )
    path = tmp_path / "launcher.toml"
    path.write_text(host_document(config))
    found, digest = load(path)
    control = ControlStore(store_path(tmp_path / "state"))
    try:
        made = apply(ManagedRecords(control), found, digest, by="up")
    finally:
        control.close()
    assert {f"{s.kind}/{s.name}": s.action for s in made.steps} == {
        "server/papers": "add",
        "credential/papers": "add",
        "project/crypto": "add",
        "assignment/crypto/papers": "add",
        "source/crypto": "add",
    }
    records = _records(tmp_path / "state")
    server = cast(Server, records["server", "papers"].body)
    assert (server.url, server.provider, server.index) == (
        "https://mcp.example.test/mcp",
        "crypto-research-mcp",
        True,
    )
    assert records["source", "crypto"].body.origin == "https://git.example/crypto.git"
    assert {r.owner for r in records.values()} == {"file:launcher"}


def test_a_host_config_without_connectors_is_an_empty_file(make_config):
    config = load_config(make_config())
    assert tomllib.loads(host_document(config)) == {
        "label": "launcher",
        "servers": {},
        "projects": {},
        "sources": {},
    }


class _Harness:
    """Stands for the supervisor: the harness's ``managed apply`` exits ``status``."""

    def __init__(self, status: int) -> None:
        self.status = status
        self.argv: list[str] = []

    async def outcome(self, name: str, argv: list[str], *_: object) -> tuple[int, str]:
        self.argv = argv
        return self.status, "error: conflict: the file cannot be applied: server papers\n"


def test_up_says_when_the_file_is_refused_and_goes_on(make_config):
    """MC-50: ``up`` says what was refused, loudly, and what it means now that the
    connectors follow the records (MC-25), and starts."""
    config = load_config(make_config())
    layout = Layout(config.state_dir)
    layout.make()
    refused = _Harness(1)
    said = asyncio.run(managed_file.apply(config, layout, cast(Any, refused), {}))
    assert said == [
        "error: managed records: the config was not applied as the file launcher: "
        "error: conflict: the file cannot be applied: server papers; the connectors follow "
        "the records as they stand, so a connector project the config names and the records "
        "do not gets no connector"
    ]
    written = Path(refused.argv[3])
    assert refused.argv[1:3] == ["managed", "apply"]
    assert stat.S_IMODE(written.stat().st_mode) == 0o600
    assert tomllib.loads(written.read_text())["label"] == "launcher"
    assert asyncio.run(managed_file.apply(config, layout, cast(Any, _Harness(0)), {})) == []


def test_the_host_files_pack_names_no_credential_of_its_git_url(make_config):
    """MC-1: the pack's origin as a skill import records it, as no record holds a secret."""
    secret = "ghp_test-secret-0123456789"
    config = load_config(
        make_config(
            {
                "skills": {
                    "packs": {
                        "ss": {"git": f"https://x-access-token:{secret}@github.com/o/r.git"},
                        "keys": {"git": "ssh://git@github.com/o/keys.git"},
                    }
                }
            }
        )
    )
    written = tomllib.loads(host_document(config))
    assert written["sources"]["ss"]["git"] == "https://github.com/o/r.git"
    assert written["sources"]["keys"]["git"] == "ssh://git@github.com/o/keys.git"


def test_up_upgrading_a_store_with_its_packs_takes_the_migrations_sources(
    make_config, tmp_path, monkeypatch
):
    """MC-50: a host whose ``up`` imported its pack at version 99 upgrades; the store's
    migration makes the pack a source record, and the file ``launcher`` takes it with the
    rest of the config instead of being refused."""
    state = tmp_path / "state"
    with monkeypatch.context() as older:
        older.setattr(
            migrations, "MIGRATIONS", migrations.MIGRATIONS[: 99 - migrations.BASELINE + 1]
        )
        older.setattr(migrations, "VERSION", 99)
        control = ControlStore(store_path(state))
        SkillStore(control).add("ss", snapshot(from_archive(_pack(tmp_path))), USER)
        control.close()
    from .test_direct_mcp import direct_files

    direct_files(tmp_path)
    config = load_config(
        make_config(
            {
                "mcp_direct": {
                    "servers": {"papers": {"credentials": {"X-Key": "PAPERS_KEY"}}},
                    "providers": ["papers"],
                },
                "skills": {"packs": {"ss": {"git": "https://git.example/ss.git"}}},
            }
        )
    )
    path = tmp_path / "launcher.toml"
    path.write_text(host_document(config))
    made = apply_at_start(state, path)
    assert made is not None
    assert {f"{s.kind}/{s.name}": s.action for s in made.steps}["source/ss"] == "adopt"
    records = _records(state)
    assert {r.owner for r in records.values()} == {"file:launcher"}
    assert ("assignment", "crypto/papers") in records


def _pack(tmp_path: Path) -> Path:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "skills/reading/SKILL.md", "---\nname: reading\ndescription: Read a paper.\n---\nBody\n"
        )
    path = tmp_path / "pack.zip"
    path.write_bytes(buffer.getvalue())
    return path


def test_a_server_the_records_cannot_take_is_never_made_into_the_file():
    """Re-check of M2, N1: the file is checked where it is made against the patterns the
    records take (``contracts.managed_connectors``), naming the server and the rule, so a
    file is never made to be refused at control's start."""
    from sandbox_science.launcher.config import LauncherError

    def made(headers: dict[str, str], name: str = "papers") -> str:
        return managed_file.document(
            "launcher", {name: (headers, None, None)}, ("crypto",), {}, None, "papers", {}
        )

    assert tomllib.loads(made({"X-Id": "PAPERS_ID", "X-Secret": "PAPERS_SECRET"}))
    with pytest.raises(LauncherError, match=r"server papers cannot be a managed record: .*twice"):
        made({"X-Id": "PAPERS_ID", "x-id": "PAPERS_OTHER"})
    with pytest.raises(LauncherError, match="server papers cannot be a managed record"):
        made({"X Id": "PAPERS_ID"})
    with pytest.raises(LauncherError, match="cannot be a managed record: a server's name"):
        made({}, name="p" * 57)


def test_up_says_it_made_no_file_of_a_server_the_records_cannot_take(make_config):
    """Re-check of M2, N1: ``up`` writes no file of a config the records could not take
    and applies none; it says which server and why, and starts."""
    config = load_config(
        make_config(
            {
                "mcp_direct": {
                    "servers": {"papers": {"credentials": {"X-Id": "A_ID", "x-id": "B_ID"}}},
                    "providers": ["papers"],
                }
            }
        )
    )
    layout = Layout(config.state_dir)
    layout.make()
    harness = _Harness(0)
    (said,) = asyncio.run(managed_file.apply(config, layout, cast(Any, harness), {}))
    assert "server papers cannot be a managed record" in said
    assert "none twice in any case" in said
    assert harness.argv == []
    assert not (layout.root / f"launcher-{MANAGED_FILE}").exists()


@pytest.mark.parametrize(
    "server",
    [
        {"credentials": {"X-Id!": "PAPERS_ID"}},  # a token character the records refuse
        {"credentials": {"X-Id": "papers_id"}},  # a key the policy's placeholders refuse
        {"credentials": {"X-Id": "_PAPERS_ID"}},
    ],
)
def test_the_host_config_refuses_credentials_the_records_cannot_take(make_config, server):
    """Re-check of M2, N1: the config's schema takes the records' patterns, one place."""
    from sandbox_science.launcher.config import LauncherError

    with pytest.raises(LauncherError, match="credentials"):
        load_config(make_config({"mcp_direct": {"servers": {"papers": server}}}))


@pytest.mark.parametrize(
    "direct",
    [
        {"servers": {"Papers": {}}},
        {"servers": {"papers.v2": {}}},
        {"servers": {"papers": {}}, "providers": ["Research"]},
    ],
)
def test_the_host_config_refuses_server_and_provider_names_the_records_cannot_take(
    make_config, direct
):
    from sandbox_science.launcher.config import LauncherError

    with pytest.raises(LauncherError, match="mcp_direct"):
        load_config(make_config({"mcp_direct": direct}))


def test_the_site_refuses_to_render_a_server_the_records_cannot_take(tmp_path):
    """Re-check of M2, N1: ``site`` renders no Secrets with a managed file control would
    refuse: it names the server and the rule."""
    from sandbox_science.launcher.kubernetes_config import BundleError
    from sandbox_science.launcher.kubernetes_site import plan
    from sandbox_science.launcher.kubernetes_site_config import load as load_site

    values = site_values(tmp_path, direct=True, connectors=CONNECTORS)
    bundle = tmp_path / "inputs/bundle.toml"
    document = tomllib.loads(bundle.read_text())
    server = document["mcp_direct"]["servers"]["crypto-research-mcp"]
    server["credentials"] = {
        "CF-Access-Client-Id": "CF_ACCESS_CLIENT_ID",
        "cf-access-client-id": "CF_ACCESS_CLIENT_SECRET",
    }
    bundle.write_text(toml.dumps(document))
    with pytest.raises(
        BundleError, match=r"server crypto-research-mcp cannot be a managed record: .*twice"
    ):
        plan(*load_site(site_file(tmp_path, values)))


@pytest.mark.parametrize(
    "servers",
    [
        {"Papers": {}},
        {"papers": {"credentials": {"X-Id": "papers_id"}}},
        {"papers": {"credentials": {"X_Id": "PAPERS_ID"}}},
    ],
)
def test_the_site_bundle_refuses_names_the_records_cannot_take(tmp_path, servers):
    """Re-check of M2, N1: the bundle's ``[mcp_direct]`` takes the records' patterns."""
    from sandbox_science.launcher.kubernetes_config import BundleError

    site_values(tmp_path, direct=True, connectors=CONNECTORS)
    bundle = tmp_path / "inputs/bundle.toml"
    document = tomllib.loads(bundle.read_text())
    document["mcp_direct"].pop("about")
    document["mcp_direct"]["servers"] = {"papers": {"credentials": {"X-Id": "PAPERS_ID"}}}
    bundle.write_text(toml.dumps(document))
    assert load_bundle(bundle).mcp_direct is not None
    document["mcp_direct"]["servers"] = servers
    bundle.write_text(toml.dumps(document))
    with pytest.raises(BundleError, match="invalid deployment configuration"):
        load_bundle(bundle)


BEARER = """
      auth:
        mode: bearer
        provider: crypto-research-mcp
"""


def test_a_server_its_policy_sends_a_bearer_token_is_a_bearer_record(make_config, tmp_path):
    """Re-check of M2, L-a: a host whose policy sends the server's credential as a bearer
    token makes it a ``bearer`` record, so the approval asks only for the bearer entry's
    ``key``, not a change of mode that would stop the server being served."""
    from sandbox_science.orchestrator.managed.connectors import entry

    from .test_direct_mcp import direct_files

    site = direct_files(tmp_path)
    policy = site / "policy.yaml"
    text = policy.read_text()
    start = text.index("      auth:", text.index("crypto-research-mcp:"))
    end = text.index("      # The server lists")
    policy.write_text(text[:start] + BEARER.lstrip("\n") + text[end:])
    assert managed_file.bearer_servers(policy) == {"crypto-research-mcp"}
    config = load_config(
        make_config(
            {
                "mcp_direct": {
                    "servers": {
                        "crypto-research-mcp": {"credentials": {"Authorization": "RESEARCH_TOKEN"}},
                        "papers": {"credentials": {"X-Key": "PAPERS_KEY"}},
                    },
                    "providers": ["crypto-research-mcp"],
                }
            }
        )
    )
    path = tmp_path / "launcher.toml"
    path.write_text(host_document(config))
    found, digest = load(path)
    control = ControlStore(store_path(tmp_path / "state"))
    try:
        apply(ManagedRecords(control), found, digest, by="up")
    finally:
        control.close()
    records = _records(tmp_path / "state")
    research = cast(Server, records["server", "crypto-research-mcp"].body)
    assert research.auth == "bearer"
    assert entry("crypto-research-mcp", research)["auth"] == {
        "mode": "bearer",
        "provider": "crypto-research-mcp",
        "header": "Authorization",
        "key": "RESEARCH_TOKEN",
    }
    assert cast(Server, records["server", "papers"].body).auth == "headers"
    policy.write_text("not: [a policy")
    assert managed_file.bearer_servers(policy) == frozenset()
