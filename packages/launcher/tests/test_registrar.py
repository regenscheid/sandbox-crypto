# SPDX-License-Identifier: MIT
"""The registrar (docs/specs/managed-connectors-and-skills.md, MC-19 to MC-24, MC-45;
fixtures F5 and F13's deletion), against the fake OpenShell CLI and a control store whose
credentials the operator's CLI path seals:

- F5: a pending envelope is opened in a process of its own, the provider created from a
  generated profile (each key in its header, no endpoint), the envelope cleared, the state
  ``applied`` with the provider's revision; set again, the provider is updated and each
  connector serving it attached again; no value is in any output, journal or record;
- an envelope offered as another server's, a provider the owner may not write, a key that
  names a variable that changes how a program runs, and an envelope sealed to an earlier
  key each fail, the provider untouched;
- a removed server's provider is deleted only once no connector sandbox attaches it.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from sandbox_science.contracts import sealing
from sandbox_science.contracts.sealing import CredentialReport
from sandbox_science.launcher.mcp import OpenShell
from sandbox_science.launcher.registrar import Registrar, make_key
from sandbox_science.launcher.state import private_dir
from sandbox_science.orchestrator.control import ControlStore
from sandbox_science.orchestrator.control.store import store_path
from sandbox_science.orchestrator.managed import Actor, Credential, ManagedRecords, Server
from sandbox_science.orchestrator.managed.credentials import (
    pending,
    record_key,
    report,
    seal,
    set_sealed,
)

from .conftest import openshell_stand_in

pytestmark = pytest.mark.slow

VALUE = "test-secret-registrar-0123456789"
OTHER = "test-secret-rotated-9876543210"
ADMIN = Actor(way="app", name="alice", sub="sub-alice", admin=True)
OPERATOR = Actor(way="cli", name="andy")
NOTES = Server(
    url="https://notes.example.test/mcp",
    auth="bearer",
    headers={"Authorization": "NOTES_TOKEN"},
    scheme="Bearer",
)
ACCESS = Server(
    url="https://research.example.test/mcp",
    auth="headers",
    headers={"CF-Access-Client-Id": "CLIENT_ID", "CF-Access-Client-Secret": "CLIENT_SECRET"},
)


class Site:
    """A control store, the registrar's key and the fake gateway."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.state = tmp_path / "state"
        self.records = ManagedRecords(ControlStore(store_path(self.state)))
        self.key_file = private_dir(tmp_path / "sealing") / "registrar.json"
        self.key = make_key(self.key_file, "host-0123456789abcdef")
        record_key(self.state, sealing.public(self.key))
        self.fake = tmp_path / "openshell.json"
        self.fake.write_text(json.dumps({"providers": [], "sandboxes": {}}))
        self.journal = tmp_path / "journal"
        self.calls = tmp_path / "calls"
        self.cli = openshell_stand_in(
            tmp_path / "bin" / "openshell",
            FAKE_OPENSHELL=self.fake,
            FAKE_JOURNAL=self.journal,
            FAKE_OPENSHELL_CALLS=self.calls,
        )
        self.said: list[str] = []
        self.reattached: list[str] = []
        self.attached: set[str] = set()

    def registrar(self, *, attachable: tuple[str, ...] = ()) -> Registrar:
        async def reattach(server: str) -> None:
            self.reattached.append(server)

        return Registrar(
            key_file=self.key_file,
            cli=OpenShell.at(str(self.cli), {}),
            attachable=attachable,
            read=lambda: pending(self.records),
            report=self.report,
            attaching=lambda server: server in self.attached,
            reattach=reattach,
            say=self.said.append,
        )

    def report(self, server: str, said: CredentialReport) -> None:
        report(self.records, server, said)

    def credential(self, server: str) -> Credential:
        found = self.records.record("credential", server).body
        assert isinstance(found, Credential)
        return found

    def gateway(self) -> dict[str, Any]:
        return json.loads(self.fake.read_text())

    def set(self, server: str, values: dict[str, str]) -> None:
        held = self.records.record("credential", server) if self.has(server) else None
        envelope = seal(self.records, server, values)
        expected = held.revision if held is not None else 0
        set_sealed(self.records, ADMIN, server, envelope, expected=expected)

    def has(self, server: str) -> bool:
        return any(r.name == server for r in self.records.records("credential", removed=True))

    def everything(self) -> str:
        """Every output of the run: the journal, the CLI's calls but the one that took the
        values, what the registrar said, the gateway's state and the control store."""
        lines = self.calls.read_text().splitlines() if self.calls.exists() else []
        calls = [json.loads(line) for line in lines]
        shown = [
            call
            for call in calls
            if call["argv"][:2] not in (["provider", "create"], ["provider", "update"])
        ]
        store = b"".join(p.read_bytes() for p in self.state.glob(f"{store_path(self.state).name}*"))
        return "\n".join(
            [
                self.journal.read_text() if self.journal.exists() else "",
                json.dumps(shown),
                *self.said,
                self.fake.read_text(),
                store.decode("latin-1"),
            ]
        )


@pytest.fixture
def site(tmp_path: Path) -> Iterator[Site]:
    found = Site(tmp_path)
    found.records.add(OPERATOR, "server", "notes", NOTES)
    yield found
    found.records.control.close()


def applied(found: tuple[CredentialReport, bool] | None) -> tuple[CredentialReport, bool]:
    """An outcome the registrar would report: never None, which leaves it pending."""
    assert found is not None
    return found


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


async def test_a_pending_envelope_becomes_a_provider_from_a_generated_profile(site: Site) -> None:
    """F5 and MC-20, MC-24: the provider is created from the profile generated for the
    server (its key in its header, ``bearer`` for ``Authorization``, no endpoint), the
    envelope cleared and the state ``applied`` with the provider's revision. Set again,
    it is updated and each connector serving it attached again (CS-31)."""
    site.set("notes", {"NOTES_TOKEN": VALUE})
    await site.registrar().once()
    gateway = site.gateway()
    kind = gateway["provider_types"]["ss-mcp-notes"]
    assert kind.startswith("ss-mcp-")
    assert len(kind) == len("ss-mcp-") + 24
    profile = yaml.safe_load(gateway["profile_files"][kind])
    assert "endpoints" not in profile
    assert profile["credentials"] == [
        {
            "name": "notes_token",
            "description": "Authorization of the managed MCP server notes",
            "env_vars": ["NOTES_TOKEN"],
            "required": True,
            "auth_style": "bearer",
            "header_name": "authorization",
        }
    ]
    assert gateway["provider_values"]["ss-mcp-notes"] == {"NOTES_TOKEN": digest(VALUE)}
    credential = site.credential("notes")
    assert (credential.state, credential.provider, credential.revision) == (
        "applied", "ss-mcp-notes", "1",
    )  # fmt: skip
    assert pending(site.records).pending == ()
    assert site.reattached == []  # a new provider: no connector attached it yet
    site.set("notes", {"NOTES_TOKEN": OTHER})
    await site.registrar().once()
    assert site.gateway()["provider_values"]["ss-mcp-notes"] == {"NOTES_TOKEN": digest(OTHER)}
    assert site.credential("notes").revision == "2"
    assert site.reattached == ["notes"]
    steps = site.journal.read_text().splitlines()
    assert steps[-1] == "openshell provider update ss-mcp-notes NOTES_TOKEN"
    assert f"openshell provider create {kind}" in "\n".join(steps)
    # The values reached one command each, in its environment alone, with no core file.
    calls = [json.loads(line) for line in site.calls.read_text().splitlines()]
    took = [call for call in calls if VALUE in json.dumps(call) or OTHER in json.dumps(call)]
    assert [call["argv"][:2] for call in took] == [["provider", "create"], ["provider", "update"]]
    assert all(call["core"] == [0, 0] for call in took)
    assert all(VALUE not in " ".join(call["argv"]) for call in calls)
    found = site.everything()
    assert VALUE not in found
    assert OTHER not in found


async def test_an_envelope_offered_for_another_server_or_provider_fails_untouched(
    site: Site,
) -> None:
    """MC-19, MC-20: what control says an envelope is for is checked by the envelope
    itself: offered as another server's it does not open, and a provider that is neither
    the server's own nor one its owner attaches is refused. Each fails, saying why, and
    no provider is made."""
    site.records.add(OPERATOR, "server", "research", ACCESS)
    site.set("notes", {"NOTES_TOKEN": VALUE})
    (job,) = pending(site.records).pending
    registrar = site.registrar()
    moved = job.model_copy(update={"server": "research", "provider": "ss-mcp-research"})
    outcome, _ = applied(await registrar.apply(moved))
    assert (outcome.state, "does not open" in outcome.reason) == ("failed", True)
    other = job.model_copy(update={"provider": "github-readonly"})
    outcome, _ = applied(await registrar.apply(other))
    assert (outcome.state, "github-readonly is neither" in outcome.reason) == ("failed", True)
    outcome, _ = applied(await site.registrar(attachable=("github-readonly",)).apply(other))
    assert (outcome.state, "does not open" in outcome.reason) == ("failed", True)
    assert site.gateway()["providers"] == []
    assert VALUE not in site.everything()


async def test_a_key_naming_a_variable_that_changes_a_program_fails(site: Site) -> None:
    """Each value reaches the provider's command as a variable of its key's name, so a key
    such as ``LD_PRELOAD`` or ``SSLKEYLOGFILE`` fails rather than reaching it."""
    for key in ("LD_PRELOAD", "SSLKEYLOGFILE", "PATH"):
        name = f"x-{key.lower().replace('_', '-')}"
        site.records.add(OPERATOR, "server", name, Server(auth="headers", headers={"X-Key": key}))
        site.set(name, {key: VALUE})
    await site.registrar().once()
    for found in site.records.records("credential"):
        assert found.state == "failed"
        assert "cannot be a provider key" in (site.credential(found.name).reason or "")
    assert site.gateway()["providers"] == []
    assert VALUE not in site.everything()


async def test_an_envelope_sealed_to_an_earlier_key_fails_and_is_entered_again(
    site: Site,
) -> None:
    """MC-19: a new key pair fails the envelopes still pending under the old one."""
    site.set("notes", {"NOTES_TOKEN": VALUE})
    site.key_file.unlink()
    make_key(site.key_file, "host-0123456789abcdef")
    await site.registrar().once()
    failed = site.records.record("credential", "notes")
    assert failed.state == "failed"
    assert "another key" in (site.credential("notes").reason or "")
    assert site.records.record("server", "notes").state == "awaiting_credential"


async def test_a_removed_servers_provider_is_deleted_once_nothing_attaches_it(
    site: Site,
) -> None:
    """MC-45 and F13's end: removing a server lists its provider; while a connector
    sandbox may attach it, it is kept (said once); then it is deleted, and control told."""
    site.set("notes", {"NOTES_TOKEN": VALUE})
    await site.registrar().once()
    site.records.remove(ADMIN, "server", "notes", expected=1)
    site.attached.add("notes")
    registrar = site.registrar()
    await registrar.once()
    await registrar.once()
    assert site.gateway()["providers"] == ["ss-mcp-notes"]
    assert sum("deleted once no connector" in line for line in site.said) == 1
    site.attached.clear()
    await registrar.once()
    assert site.gateway()["providers"] == []
    assert "openshell provider delete ss-mcp-notes" in site.journal.read_text()
    assert pending(site.records).removed == ()
    said = report  # the report is refused once made: the provider is no one's now
    with pytest.raises(Exception, match="no removed credential's provider"):
        said(site.records, "notes", CredentialReport(state="deleted", provider="ss-mcp-notes"))


async def test_a_gateway_that_does_not_answer_leaves_the_credential_pending(site: Site) -> None:
    """Trouble that is not the credential's, a gateway that refuses connections, fails no
    credential: it stays pending, said once, and is applied once the gateway answers."""
    site.set("notes", {"NOTES_TOKEN": VALUE})
    site.fake.write_text(
        json.dumps({"providers": [], "sandboxes": {}, "behaviour": "gateway-refuses"})
    )
    registrar = site.registrar()
    await registrar.once()
    await registrar.once()
    assert site.records.record("credential", "notes").state == "pending"
    assert sum("waits" in line for line in site.said) == 1
    site.fake.write_text(json.dumps({"providers": [], "sandboxes": {}}))
    await registrar.once()
    assert site.records.record("credential", "notes").state == "applied"


def test_the_registrars_key_is_read_from_a_volume_root_but_only_if_it_is_private(
    tmp_path: Path,
) -> None:
    """In Kubernetes the key is a copy, mode 600, at the root of a volume the kubelet makes,
    whose directory its group may write and the manager does not own: the key is read
    there. A key its group or others may read, a link to one, or no key file, is not."""
    from sandbox_science.launcher.access_provider import RegistrationError
    from sandbox_science.launcher.sealed_provider import read_key

    volume = tmp_path / "private"
    volume.mkdir()
    volume.chmod(0o2775)
    key_file = volume / "sealing-key.json"
    made = sealing.generate("research/atlas-test")
    key_file.write_text(made.model_dump_json())
    key_file.chmod(0o600)
    assert read_key(key_file) == made
    link = volume / "link.json"
    link.symlink_to(key_file)
    with pytest.raises(RegistrationError, match="cannot open"):
        read_key(link)
    key_file.chmod(0o640)
    with pytest.raises(RegistrationError, match="mode 600"):
        read_key(key_file)
    key_file.chmod(0o600)
    key_file.write_text("{}")
    with pytest.raises(RegistrationError, match="not a registrar key"):
        read_key(key_file)
