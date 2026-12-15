# SPDX-License-Identifier: MIT
"""The registrar (docs/specs/managed-connectors-and-skills.md, MC-19 to MC-24, MC-45;
fixtures F5 and F13's deletion), against the fake OpenShell CLI and a control store whose
credentials the operator's CLI path seals:

- F5: a pending envelope is opened in a process of its own, the provider created from a
  generated profile (each key in its header, no endpoint), the envelope cleared, the state
  ``applied`` with the provider's revision; set again, the provider is updated and each
  connector that attaches it attached again; no value is in any output, journal or record;
- an envelope offered as another server's, a provider the owner may not write, a key that
  names a variable of the registrar's environment, an adopted provider the operator has not
  registered, and an envelope sealed to an earlier key, each fail or wait, untouched;
- an update that took though its command failed is applied; one that did not is tried a
  few times, the record told why it waits, then failed; a process past its bound is killed
  with every command it started;
- a write from before the one last applied, as a restored store of control's gives again,
  is refused; a report that was lost is made again, the provider left alone;
- a provider of the registrar's that no server uses is deleted only once no connector
  sandbox attaches it, and only if it is the registrar's: one item's trouble keeps no
  other from going on.
"""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import os
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from sandbox_science.contracts import sealing
from sandbox_science.contracts.sealing import (
    CredentialReport,
    ManagedCredentials,
    RegistrarKey,
    RemovedProvider,
)
from sandbox_science.launcher import access_provider, sealed_provider
from sandbox_science.launcher.config import LauncherError
from sandbox_science.launcher.mcp import OpenShell
from sandbox_science.launcher.registrar import (
    AHEAD,
    TIMEOUT,
    TRIES,
    Registrar,
    make_key,
    public_file,
)
from sandbox_science.launcher.state import private_dir
from sandbox_science.orchestrator.control import ControlError, ControlStore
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
        self.public = make_key(self.key_file, "host-0123456789abcdef")
        record_key(self.state, self.public)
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
        self.reports: list[tuple[str, CredentialReport]] = []

    @property
    def key(self) -> RegistrarKey:
        """The registrar's private key, as only its process reads it."""
        return RegistrarKey.model_validate_json(self.key_file.read_text())

    def registrar(
        self,
        *,
        attachable: tuple[str, ...] = (),
        env: dict[str, str] | None = None,
        read: Callable[[], ManagedCredentials] | None = None,
        cli: Path | None = None,
        timeout: float | None = None,
    ) -> Registrar:
        async def reattach(provider: str) -> None:
            self.reattached.append(provider)

        made = Registrar(
            key_file=self.key_file,
            cli=OpenShell.at(str(cli or self.cli), env or {}),
            attachable=attachable,
            read=read or (lambda: pending(self.records)),
            report=self.report,
            attaching=lambda provider: provider in self.attached,
            reattach=reattach,
            memory=self.key_file.with_name("written.json"),
            say=self.said.append,
        )
        if timeout is not None:
            made.timeout = timeout
        return made

    def report(self, server: str, said: CredentialReport) -> None:
        self.reports.append((server, said))
        report(self.records, server, said)

    def credential(self, server: str) -> Credential:
        found = self.records.record("credential", server).body
        assert isinstance(found, Credential)
        return found

    def gateway(self) -> dict[str, Any]:
        return json.loads(self.fake.read_text())

    def set(self, server: str, values: dict[str, str], actor: Actor = ADMIN) -> None:
        held = self.records.record("credential", server) if self.has(server) else None
        envelope = seal(self.records, server, values)
        expected = held.revision if held is not None else 0
        set_sealed(self.records, actor, server, envelope, expected=expected)

    def has(self, server: str) -> bool:
        return any(r.name == server for r in self.records.records("credential", removed=True))

    def wrapped(self, name: str, script: str) -> Path:
        """An OpenShell CLI that runs ``script`` (Python, with ``real`` the fake's path)
        before handing every call to the fake."""
        wrapper = self.tmp_path / name / "openshell"
        wrapper.parent.mkdir()
        wrapper.parent.chmod(0o755)
        wrapper.write_text(
            f"#!{sys.executable}\nimport os, subprocess, sys, time\nreal = {str(self.cli)!r}\n"
            f"{script}\nos.execv(real, [real, *sys.argv[1:]])\n"
        )
        wrapper.chmod(0o755)
        return wrapper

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


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


async def test_a_pending_envelope_becomes_a_provider_from_a_generated_profile(site: Site) -> None:
    """F5 and MC-20, MC-24: the provider is created from the profile generated for the
    server (its key in its header, ``bearer`` for ``Authorization``, no endpoint), the
    envelope cleared and the state ``applied`` with the provider's revision. Set again,
    it is updated and each connector that attaches it attached again (CS-31)."""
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
    assert site.reattached == ["ss-mcp-notes"]  # by its provider, whichever server's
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
    outcome = (await registrar.apply(moved)).report
    assert outcome is not None
    assert (outcome.state, "does not open" in outcome.reason) == ("failed", True)
    other = job.model_copy(update={"provider": "github-readonly"})
    outcome = (await registrar.apply(other)).report
    assert outcome is not None
    assert (outcome.state, "github-readonly is neither" in outcome.reason) == ("failed", True)
    site.fake.write_text(json.dumps({"providers": ["github-readonly"], "sandboxes": {}}))
    outcome = (await site.registrar(attachable=("github-readonly",)).apply(other)).report
    assert outcome is not None
    assert (outcome.state, "does not open" in outcome.reason) == ("failed", True)
    assert site.gateway()["providers"] == ["github-readonly"]
    assert VALUE not in site.everything()


async def test_a_key_the_records_take_but_the_registrars_environment_has_fails(
    site: Site,
) -> None:
    """Each value reaches the provider's command as a variable of its key's name: a key
    that names a variable of the registrar's own environment fails rather than override
    it; one that changes how a program runs the records refuse already, and a credential
    control gives with one is no credential the process reads, also failed."""
    site.set("notes", {"NOTES_TOKEN": VALUE})
    await site.registrar(env={"NOTES_TOKEN": "test-secret-not-the-value"}).once()
    assert site.records.record("credential", "notes").state == "failed"
    assert "cannot be a provider key" in (site.credential("notes").reason or "")
    with pytest.raises(ValueError, match="changes how a program runs"):
        Server(auth="headers", headers={"X-Key": "LD_PRELOAD"})
    site.set("notes", {"NOTES_TOKEN": VALUE})
    (job,) = pending(site.records).pending
    forged = job.model_construct(**{**dict(job), "headers": {"Authorization": "LD_PRELOAD"}})
    outcome = (await site.registrar().apply(forged)).report
    assert outcome is not None
    assert (outcome.state, "not one control gives" in outcome.reason) == ("failed", True)
    assert site.gateway()["providers"] == []
    assert VALUE not in site.everything()


async def test_an_envelope_sealed_to_an_earlier_key_fails_and_is_entered_again(
    site: Site,
) -> None:
    """MC-19: a new key pair fails the envelopes still pending under the old one."""
    site.set("notes", {"NOTES_TOKEN": VALUE})
    site.key_file.unlink()
    public_file(site.key_file).unlink()
    make_key(site.key_file, "host-0123456789abcdef")
    await site.registrar().once()
    failed = site.records.record("credential", "notes")
    assert failed.state == "failed"
    assert "another key" in (site.credential("notes").reason or "")
    assert site.records.record("server", "notes").state == "awaiting_credential"


async def test_an_adopted_provider_the_operator_has_not_registered_waits(site: Site) -> None:
    """H1 of the review of M3 (MC-50): an adopted provider is the operator's, which the
    registrar updates and never makes; without it the credential waits, opened by no one,
    the record saying why, and is applied once the operator registers it."""
    site.records.add(OPERATOR, "server", "portal", ACCESS.model_copy(update={"provider": "op"}))
    site.set("portal", {"CLIENT_ID": "id", "CLIENT_SECRET": VALUE}, actor=OPERATOR)
    registrar = site.registrar(attachable=("op",))
    await registrar.once()
    assert site.gateway()["providers"] == []
    held = site.records.record("credential", "portal")
    assert held.state == "pending"
    assert "does not exist" in (site.credential("portal").reason or "")
    site.fake.write_text(json.dumps({"providers": ["op"], "sandboxes": {}}))
    await registrar.once()
    assert site.records.record("credential", "portal").state == "applied"
    assert site.reattached == ["op"]


async def test_an_update_that_took_though_its_command_failed_is_applied(site: Site) -> None:
    """M3 of the review of M3: ``provider update --wait`` that the gateway applies, then
    fails (one stuck sandbox), is applied, as the gateway's revision moved, and each
    connector attaching the provider is attached again, rather than updated at each poll."""
    site.set("notes", {"NOTES_TOKEN": VALUE})
    await site.registrar().once()
    failing = site.wrapped(
        "stuck",
        "if sys.argv[1:3] == ['provider', 'update']:\n"
        "    subprocess.run([real, *sys.argv[1:]], stdout=subprocess.DEVNULL,"
        " stderr=subprocess.DEVNULL)\n"
        "    sys.exit(1)",
    )
    site.set("notes", {"NOTES_TOKEN": OTHER})
    registrar = site.registrar(cli=failing)
    for _ in range(3):
        await registrar.once()
    assert site.gateway()["provider_revisions"]["ss-mcp-notes"] == 2  # updated once
    credential = site.credential("notes")
    assert (credential.state, credential.revision) == ("applied", "2")
    assert "it took, though" in (credential.reason or "")
    assert site.reattached == ["ss-mcp-notes"]


async def test_an_update_that_did_not_take_is_tried_a_few_times_then_failed(site: Site) -> None:
    """M3 of the review of M3: a create or update that got the values and failed is tried
    ``TRIES`` times, the record told why it waits, then failed; never once a poll for
    good, each try putting the values in a command's environment."""
    site.set("notes", {"NOTES_TOKEN": VALUE})
    refusing = site.wrapped(
        "refusing",
        "if sys.argv[1:3] == ['provider', 'create']:\n"
        "    print('error: the gateway refused it', file=sys.stderr)\n"
        "    sys.exit(1)",
    )
    registrar = site.registrar(cli=refusing)
    for attempt in range(1, TRIES):
        await registrar.once()
        assert site.records.record("credential", "notes").state == "pending"
        assert f"try {attempt} of {TRIES}" in (site.credential("notes").reason or "")
    await registrar.once()
    assert site.records.record("credential", "notes").state == "failed"
    assert f"{TRIES} times" in (site.credential("notes").reason or "")
    await registrar.once()  # nothing pending: no more tries
    # Its provider holds no value of the credential's, so control lists it to delete: not
    # there, it is told deleted at once.
    assert [said.state for _, said in site.reports] == ["waiting"] * (TRIES - 1) + [
        "failed",
        "deleted",
    ]
    assert "provider create" not in site.journal.read_text()  # the wrapper refused each


async def test_a_failed_update_the_gateway_cannot_then_list_counts_as_a_try(
    site: Site,
) -> None:
    """M3 of the review of M3: when the listing after a failed create or update does not
    answer, nothing tells whether it took, and the values went to a command: it counts as
    one of the write's ``TRIES``, never as trouble that is not the credential's, which
    would try it at every poll for good."""
    site.set("notes", {"NOTES_TOKEN": VALUE})
    await site.registrar().once()
    marker = site.tmp_path / "updated"
    flaky = site.wrapped(
        "flaky",
        "if sys.argv[1:3] == ['provider', 'update']:\n"
        f"    open({str(marker)!r}, 'w').close()\n"
        "    sys.exit(1)\n"
        f"if sys.argv[1:3] == ['provider', 'list'] and os.path.exists({str(marker)!r}):\n"
        f"    os.unlink({str(marker)!r})\n"
        "    print('error: the gateway is not reachable', file=sys.stderr)\n"
        "    sys.exit(1)",
    )
    site.set("notes", {"NOTES_TOKEN": OTHER})
    registrar = site.registrar(cli=flaky)
    for _ in range(TRIES):
        await registrar.once()
    credential = site.credential("notes")
    assert site.records.record("credential", "notes").state == "failed"
    assert "the listing after it did not answer" in (credential.reason or "")
    assert site.gateway()["provider_revisions"]["ss-mcp-notes"] == 1  # never updated


async def test_a_process_past_its_bound_is_killed_with_the_command_it_started(
    site: Site,
) -> None:
    """L2 of the review of M3: at its bound the registrar kills its process and every
    command it started, the ``openshell`` command with the values in its environment
    among them, not only the process."""
    site.set("notes", {"NOTES_TOKEN": VALUE})
    marker = site.tmp_path / "slow.pid"
    slow = site.wrapped(
        "slow",
        "if sys.argv[1:3] == ['provider', 'create']:\n"
        f"    open({str(marker)!r}, 'w').write(str(os.getpid()))\n"
        "    time.sleep(60)",
    )
    await site.registrar(cli=slow, timeout=3.0).once()
    pid = int(marker.read_text())
    deadline = time.monotonic() + 10
    while _running(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not _running(pid)
    assert site.records.record("credential", "notes").state == "pending"


async def test_the_registrars_bound_covers_every_command_one_credential_runs(
    site: Site,
) -> None:
    """L2 of the review of M3: one credential runs at most ``COMMANDS`` OpenShell commands,
    as many as a create that took though it failed runs, each within its own bound; the
    registrar's bound is past them all, so it never kills a process its commands' bounds
    would have ended."""
    site.set("notes", {"NOTES_TOKEN": VALUE})
    failing = site.wrapped(
        "took",
        "if sys.argv[1:3] == ['provider', 'create']:\n"
        "    subprocess.run([real, *sys.argv[1:]], stdout=subprocess.DEVNULL,"
        " stderr=subprocess.DEVNULL)\n"
        "    sys.exit(1)",
    )
    await site.registrar(cli=failing).once()
    assert site.records.record("credential", "notes").state == "applied"
    calls = site.calls.read_text().splitlines()
    assert len(calls) == sealed_provider.COMMANDS
    assert TIMEOUT > sealed_provider.COMMANDS * access_provider.TIMEOUT


class Skewed:
    """The registrar's clock, the system's shifted by ``ahead`` milliseconds."""

    def __init__(self, ahead: int) -> None:
        self.ahead = ahead

    def now(self) -> datetime.datetime:
        return datetime.datetime.now(datetime.UTC) + datetime.timedelta(milliseconds=self.ahead)

    def monotonic(self) -> float:
        return time.monotonic()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


def sealed_at(site: Site, at: int, values: dict[str, str], *, opens: bool = True) -> None:
    """``values`` set for notes, sealed as if at ``at`` by its sealer's clock; with ``opens``
    False, an envelope of that time that does not open (its sealed bytes another's)."""
    bound = sealing.Bound(
        deployment=site.public.deployment, server="notes", write=sealing.new_write(),
        sealed_at=at, provider="ss-mcp-notes", headers=NOTES.headers, scheme=NOTES.scheme,
    )  # fmt: skip
    envelope = sealing.seal(site.public, bound, values)
    if not opens:
        envelope = envelope.model_copy(update={"sealed": sealing.encoded(b"\x00" * 64)})
    held = site.records.record("credential", "notes") if site.has("notes") else None
    set_sealed(site.records, ADMIN, "notes", envelope, expected=held.revision if held else 0)


async def test_an_envelope_that_does_not_open_moves_no_servers_order(site: Site) -> None:
    """L1 of the final check of M3: the registrar remembers a write, and when it was sealed,
    only once its envelope opened, which alone vouches for that time, and before any command
    gets its values; one that does not open, its time however near ahead, moves no
    server's order, and the next rotation, sealed by a clock that is right, is applied."""
    sealed_at(site, sealing.sealed_now(), {"NOTES_TOKEN": VALUE})
    await site.registrar().once()
    sealed_at(site, sealing.sealed_now() + AHEAD // 2, {"NOTES_TOKEN": OTHER}, opens=False)
    await site.registrar().once()
    assert site.records.record("credential", "notes").state == "failed"
    sealed_at(site, sealing.sealed_now(), {"NOTES_TOKEN": "test-secret-rotated-again"})
    await site.registrar().once()
    assert site.records.record("credential", "notes").state == "applied"
    held = site.gateway()["provider_values"]["ss-mcp-notes"]
    assert held == {"NOTES_TOKEN": digest("test-secret-rotated-again")}


async def test_a_refusal_for_its_time_names_both_clocks(site: Site) -> None:
    """L2 of the final check of M3: a refusal for an envelope's time names the sealer's
    clock and the registrar's, and blames neither alone: one sealed three minutes ahead is
    refused (``AHEAD`` is two), and one no later than a last write sealed ahead of the
    registrar's clock says to set it again once that clock is past it."""
    sealed_at(site, sealing.sealed_now() + 3 * 60_000, {"NOTES_TOKEN": VALUE})
    await site.registrar().once()
    reason = site.credential("notes").reason or ""
    assert site.records.record("credential", "notes").state == "failed"
    assert "by its sealer's clock, the registrar's reading" in reason
    assert "the sealer's clock runs ahead, or the registrar's behind" in reason
    sealed_at(site, sealing.sealed_now() + AHEAD // 2, {"NOTES_TOKEN": VALUE})
    await site.registrar().once()
    assert site.records.record("credential", "notes").state == "applied"
    sealed_at(site, sealing.sealed_now(), {"NOTES_TOKEN": OTHER})
    await site.registrar().once()
    reason = site.credential("notes").reason or ""
    assert "which is ahead of the registrar's clock" in reason
    assert "once the registrar's clock is past it" in reason


async def test_a_memory_begun_ahead_of_the_clock_says_to_delete_it(site: Site) -> None:
    """L2 of the final check of M3: a memory begun anew while the registrar's clock ran
    ahead refuses what is sealed after the clock is put right; the refusal says the way
    out, which works: delete the memory's file, then set the credential again."""
    written = site.key_file.with_name("written.json")
    written.unlink()
    registrar = site.registrar()
    registrar.clock = Skewed(60 * 60_000)
    await registrar.once()
    registrar.clock = Skewed(0)  # put right, the registrar running on
    sealed_at(site, sealing.sealed_now(), {"NOTES_TOKEN": VALUE})
    await registrar.once()
    assert site.records.record("credential", "notes").state == "failed"
    assert f"delete {written}" in (site.credential("notes").reason or "")
    written.unlink()
    await registrar.once()  # begun anew, its clock right, without a restart
    time.sleep(0.005)  # past the millisecond it was begun in, which it takes nothing of
    sealed_at(site, sealing.sealed_now(), {"NOTES_TOKEN": VALUE})
    await registrar.once()
    assert site.records.record("credential", "notes").state == "applied"


async def test_a_memory_that_could_not_be_saved_is_begun_when_its_loss_was_found(
    site: Site,
) -> None:
    """A note of the final check of M3: a memory found missing, which cannot be saved for a
    while, is begun at the time its loss was first found, not when it could first be
    saved, so that what was set meanwhile is taken: it was sealed after the loss. It is
    held only once saved, and said then, as a new volume's first poll says it."""
    written = site.key_file.with_name("written.json")
    written.unlink()
    folder = site.key_file.parent
    registrar = site.registrar()
    folder.chmod(0o500)
    try:
        await registrar.once()  # its loss found; nothing can be saved
        time.sleep(0.01)
        site.set("notes", {"NOTES_TOKEN": VALUE})  # set during the outage
        await registrar.once()
        assert site.records.record("credential", "notes").state == "pending"
        assert not [line for line in site.said if line.startswith("registrar memory begun")]
    finally:
        folder.chmod(0o700)
    await registrar.once()
    assert site.records.record("credential", "notes").state == "applied"
    assert [line for line in site.said if line.startswith("registrar memory begun at")]


async def test_a_memory_begun_anew_takes_nothing_sealed_in_its_millisecond(site: Site) -> None:
    """The final check of M3's probe: a memory begun anew takes no envelope sealed then or
    before, the very millisecond it was begun included, which no clock tells apart from a
    moment before it."""
    site.key_file.with_name("written.json").unlink()
    registrar = site.registrar()
    at = sealing.sealed_now() + 1000
    registrar.clock = Fixed(at)
    await registrar.once()  # begun at ``at``
    sealed_at(site, at, {"NOTES_TOKEN": VALUE})
    await registrar.once()
    assert site.records.record("credential", "notes").state == "failed"
    assert "not after the registrar's memory was begun anew" in (
        site.credential("notes").reason or ""
    )


class Fixed(Skewed):
    """The registrar's clock, stopped at ``at`` milliseconds since the Unix epoch."""

    def __init__(self, at: int) -> None:
        super().__init__(0)
        self.at = at

    def now(self) -> datetime.datetime:
        return datetime.datetime.fromtimestamp(self.at / 1000, datetime.UTC)


def _running(pid: int) -> bool:
    status = Path(f"/proc/{pid}/status")
    try:
        return "zombie" not in status.read_text()
    except FileNotFoundError:
        return False


async def test_an_envelope_sealed_before_the_last_one_taken_is_refused_seen_or_not(
    site: Site,
) -> None:
    """L7 of the review of M3 and its re-check: an envelope's sealing time is in its
    associated data, and the registrar applies none of a server sealed no later than the
    last it took for that server, so that a store of control's restored to an earlier state
    puts no old value back: neither a write it applied before nor one it never saw, set and
    then replaced before its poll. A report of the last write that was lost is made again,
    the provider left alone."""
    site.set("notes", {"NOTES_TOKEN": VALUE})
    (seen,) = pending(site.records).pending
    registrar = site.registrar()
    await registrar.once()
    site.set("notes", {"NOTES_TOKEN": "test-secret-never-seen"})
    (unseen,) = pending(site.records).pending
    site.set("notes", {"NOTES_TOKEN": OTHER})  # replaced before the registrar's poll
    await registrar.once()
    assert site.gateway()["provider_values"]["ss-mcp-notes"] == {"NOTES_TOKEN": digest(OTHER)}
    for old in (seen, unseen):
        reported: list[CredentialReport] = []
        again = site.registrar(read=lambda old=old: ManagedCredentials(pending=(old,)))
        again.report = lambda server, said, reported=reported: reported.append(said)
        await again.once()
        assert [
            (said.state, "no later than the last write" in said.reason) for said in reported
        ] == [("failed", True)]
    assert site.gateway()["provider_values"]["ss-mcp-notes"] == {"NOTES_TOKEN": digest(OTHER)}
    # The last write's report lost: made again, without updating the provider again.
    site.set("notes", {"NOTES_TOKEN": VALUE})
    lost = site.registrar()

    def lose(server: str, said: CredentialReport) -> None:
        raise LauncherError("control did not answer")

    lost.report = lose
    await lost.once()
    revisions = site.gateway()["provider_revisions"]["ss-mcp-notes"]
    await site.registrar().once()
    assert site.records.record("credential", "notes").state == "applied"
    assert site.gateway()["provider_revisions"]["ss-mcp-notes"] == revisions


@pytest.mark.parametrize("memory", ["missing", "unreadable"])
async def test_a_memory_lost_takes_nothing_sealed_before_it_is_begun_again(
    site: Site, memory: str
) -> None:
    """L1 of the re-check of M3: a registrar whose memory is missing or cannot be read
    begins it anew, at its time, and takes no envelope sealed before then, so that what it
    forgot is refused rather than replayed; it says so, and a credential set again after it
    is applied."""
    site.set("notes", {"NOTES_TOKEN": VALUE})
    (old,) = pending(site.records).pending
    await site.registrar().once()
    site.set("notes", {"NOTES_TOKEN": OTHER})
    await site.registrar().once()
    written = site.key_file.with_name("written.json")
    if memory == "missing":
        written.unlink()
    else:
        written.write_text("{not json")
    reported: list[CredentialReport] = []
    forgetful = site.registrar(read=lambda: ManagedCredentials(pending=(old,)))
    forgetful.report = lambda server, said: reported.append(said)
    await forgetful.once()
    assert [(said.state, "begun anew" in said.reason) for said in reported] == [("failed", True)]
    assert any(line.startswith("registrar memory begun at") for line in site.said)
    assert site.gateway()["provider_values"]["ss-mcp-notes"] == {"NOTES_TOKEN": digest(OTHER)}
    time.sleep(0.005)  # past the millisecond it was begun in, which it takes nothing of
    site.set("notes", {"NOTES_TOKEN": "test-secret-set-again"})
    await site.registrar().once()
    assert site.records.record("credential", "notes").state == "applied"


async def test_a_memory_that_cannot_be_saved_applies_nothing_and_says_why(site: Site) -> None:
    """A note of the re-check of M3: the registrar saves the write it takes before it
    applies it; while it cannot, it applies nothing, at no poll, and the record says why."""
    site.set("notes", {"NOTES_TOKEN": VALUE})
    folder = site.key_file.parent
    folder.chmod(0o500)
    try:
        registrar = site.registrar()
        for _ in range(3):
            await registrar.once()
    finally:
        folder.chmod(0o700)
    credential = site.credential("notes")
    assert site.records.record("credential", "notes").state == "pending"
    assert "cannot be saved" in (credential.reason or "")
    assert "ss-mcp-notes" not in site.gateway()["providers"]
    await registrar.once()
    assert site.records.record("credential", "notes").state == "applied"


async def test_an_envelope_sealed_far_ahead_of_the_registrars_clock_fails(site: Site) -> None:
    """L1 of the re-check of M3: no envelope sealed more than ``AHEAD`` ahead of the
    registrar's clock is taken, so that no clock that runs ahead moves a server's order
    past the credentials set after it."""
    ahead = sealing.sealed_now() + AHEAD + 60_000
    bound = sealing.Bound(
        deployment=site.public.deployment, server="notes", write=sealing.new_write(),
        sealed_at=ahead, provider="ss-mcp-notes", headers=NOTES.headers, scheme=NOTES.scheme,
    )  # fmt: skip
    envelope = sealing.seal(site.public, bound, {"NOTES_TOKEN": VALUE})
    set_sealed(site.records, ADMIN, "notes", envelope, expected=0)
    await site.registrar().once()
    assert site.records.record("credential", "notes").state == "failed"
    assert "minutes ahead of it" in (site.credential("notes").reason or "")
    assert "ss-mcp-notes" not in site.gateway()["providers"]


async def test_a_lost_report_is_made_again_only_for_the_provider_its_value_went_to(
    site: Site,
) -> None:
    """L4 of the re-check of M3: a report the registrar made again from its memory names
    the provider the value went to; a server moved to another provider since is not told
    applied there, and its envelope, sealed for the other, fails."""
    site.records.change(
        OPERATOR, "server", "notes", NOTES.model_copy(update={"provider": "operator-p"}),
        expected=1,
    )  # fmt: skip
    site.fake.write_text(json.dumps({"providers": ["operator-p"], "sandboxes": {}}))
    site.set("notes", {"NOTES_TOKEN": VALUE}, actor=OPERATOR)
    lost = site.registrar(attachable=("operator-p",))

    def lose(server: str, said: CredentialReport) -> None:
        raise LauncherError("control did not answer")

    lost.report = lose
    await lost.once()
    site.records.change(OPERATOR, "server", "notes", NOTES, expected=2)  # back to its own
    await site.registrar(attachable=("operator-p",)).once()
    credential = site.credential("notes")
    assert site.records.record("credential", "notes").state == "failed"
    assert credential.provider != "ss-mcp-notes"
    assert site.gateway()["providers"] == ["operator-p"]
    assert site.records.record("server", "notes").state == "awaiting_credential"


async def test_a_provider_of_the_registrars_goes_once_nothing_attaches_it(site: Site) -> None:
    """MC-45 and F13's end: removing a server lists its provider; while a connector
    sandbox may attach it, it is kept (said once); then it is deleted, and control told."""
    site.set("notes", {"NOTES_TOKEN": VALUE})
    await site.registrar().once()
    site.records.remove(ADMIN, "server", "notes", expected=1)
    site.attached.add("ss-mcp-notes")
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
    with pytest.raises(ControlError, match="no provider of the registrar's"):
        report(site.records, "notes", CredentialReport(state="deleted", provider="ss-mcp-notes"))


async def test_the_registrar_deletes_only_its_own_providers_whatever_control_names(
    site: Site,
) -> None:
    """M1 of the review of M3: control's list names what to delete, and the registrar
    deletes only ``ss-mcp-<server>`` with a profile it generates: another provider, or one
    of that name with another profile, is left and not reported deleted."""
    site.fake.write_text(
        json.dumps(
            {
                "providers": ["crypto-research-mcp", "ss-mcp-hand"],
                "provider_types": {"ss-mcp-hand": "cloudflare-access"},
                "sandboxes": {},
            }
        )
    )
    reported: list[tuple[str, CredentialReport]] = []
    answer = ManagedCredentials(
        removed=(
            RemovedProvider(server="nothing", provider="crypto-research-mcp"),
            RemovedProvider(server="hand", provider="ss-mcp-hand"),
        )
    )
    registrar = site.registrar(read=lambda: answer)
    registrar.report = lambda server, said: reported.append((server, said))
    await registrar.once()
    await registrar.once()
    assert site.gateway()["providers"] == ["crypto-research-mcp", "ss-mcp-hand"]
    assert reported == []
    assert sum("registrar deletes only its own" in line for line in site.said) == 1
    assert sum("not one the registrar generates" in line for line in site.said) == 1


STRIP_TYPES = """
if sys.argv[1:3] == ['provider', 'list']:
    found = json.loads(subprocess.run([real, *sys.argv[1:]], capture_output=True, text=True).stdout)
    for item in found['providers']:
        item.pop('type', None)
    print(json.dumps(found))
    sys.exit(0)
"""
"""An OpenShell CLI whose listing names no provider's profile."""


async def test_a_provider_whose_profile_the_listing_does_not_name_is_left_alone(
    site: Site,
) -> None:
    """L3 of the re-check of M3: when the gateway's listing names no profile, the registrar
    cannot tell its own provider from one made by hand under its name: it neither deletes
    it nor writes a value into it, and says so."""
    site.set("notes", {"NOTES_TOKEN": VALUE})
    await site.registrar().once()
    untyped = site.wrapped("untyped", "import json\n" + STRIP_TYPES)
    answer = ManagedCredentials(removed=(RemovedProvider(server="notes", provider="ss-mcp-notes"),))
    reported: list[CredentialReport] = []
    deleting = site.registrar(read=lambda: answer, cli=untyped)
    deleting.report = lambda server, said: reported.append(said)
    await deleting.once()
    assert "ss-mcp-notes" in site.gateway()["providers"]
    assert reported == []
    assert any("no profile the gateway's listing names" in line for line in site.said)
    site.set("notes", {"NOTES_TOKEN": OTHER})
    await site.registrar(cli=untyped).once()
    assert site.records.record("credential", "notes").state == "failed"
    assert "names no profile" in (site.credential("notes").reason or "")
    assert site.gateway()["provider_values"]["ss-mcp-notes"] == {"NOTES_TOKEN": digest(VALUE)}


async def test_an_update_whose_last_listing_fails_is_applied_once(site: Site) -> None:
    """L2 of the re-check of M3: an update that went through, whose listing after it does
    not answer, is applied, its revision unknown, and its connectors attached again: never
    made again at the next polls, each closing every attached sandbox's connections."""
    site.set("notes", {"NOTES_TOKEN": VALUE})
    await site.registrar().once()
    marker = site.tmp_path / "updated"
    flaky = site.wrapped(
        "flaky-after",
        "if sys.argv[1:3] == ['provider', 'update']:\n"
        "    done = subprocess.run([real, *sys.argv[1:]], stdout=subprocess.DEVNULL,"
        " stderr=subprocess.DEVNULL)\n"
        f"    open({str(marker)!r}, 'w').close()\n"
        "    sys.exit(done.returncode)\n"
        f"if sys.argv[1:3] == ['provider', 'list'] and os.path.exists({str(marker)!r}):\n"
        f"    os.unlink({str(marker)!r})\n"
        "    print('error: the gateway is not reachable', file=sys.stderr)\n"
        "    sys.exit(1)",
    )
    site.set("notes", {"NOTES_TOKEN": OTHER})
    registrar = site.registrar(cli=flaky)
    for _ in range(3):
        await registrar.once()
    credential = site.credential("notes")
    assert site.records.record("credential", "notes").state == "applied"
    assert credential.revision is None
    assert "its revision is not known" in (credential.reason or "")
    assert site.gateway()["provider_revisions"]["ss-mcp-notes"] == 2  # updated once
    assert site.reattached == ["ss-mcp-notes"]


async def test_a_public_key_file_that_is_not_the_private_keys_holds_every_credential(
    site: Site,
) -> None:
    """A note of the re-check of M3: on a host the registrar's process checks its private
    key against the public half beside it, which control was given; another pair's waits,
    saying so, rather than failing every credential as sealed to another key."""
    site.set("notes", {"NOTES_TOKEN": VALUE})
    other = sealing.public(sealing.generate("host-0123456789abcdef"))
    public_file(site.key_file).write_text(other.model_dump_json())
    await site.registrar().once()
    assert site.records.record("credential", "notes").state == "pending"
    assert "is not the public half of its key" in (site.credential("notes").reason or "")
    assert "ss-mcp-notes" not in site.gateway()["providers"]


async def test_a_reason_that_changes_with_each_try_is_told_once(site: Site) -> None:
    """A note of the re-check of M3: a command's error with a time or an ID in it says the
    same trouble differently at each poll; the registrar tells control its first line
    without them, once, not a new reason every poll."""
    counter = site.tmp_path / "count"
    noisy = site.wrapped(
        "noisy",
        "if sys.argv[1:3] == ['provider', 'list']:\n"
        f"    n = int(open({str(counter)!r}).read()) + 1 \\\n"
        f"        if os.path.exists({str(counter)!r}) else 1\n"
        f"    open({str(counter)!r}, 'w').write(str(n))\n"
        "    print(f'2026-12-15T05:00:{n:02d}.123Z gateway unreachable, request '\n"
        "          f'{n:08x}-0000-4000-8000-{n:012x}, after {n}.5s', file=sys.stderr)\n"
        "    print('second line', file=sys.stderr)\n"
        "    sys.exit(1)",
    )
    site.set("notes", {"NOTES_TOKEN": VALUE})
    registrar = site.registrar(cli=noisy)
    for _ in range(4):
        await registrar.once()
    waits = [said for _, said in site.reports if said.state == "waiting"]
    assert len(waits) == 1
    assert "gateway unreachable" in waits[0].reason
    assert "2026-12-15" not in waits[0].reason
    assert "second line" not in waits[0].reason


async def test_one_providers_deletion_that_fails_keeps_no_other_from_going(site: Site) -> None:
    """L1 of the review of M3: each item is tried apart; one whose deletion fails at every
    poll is said once, and the others go."""
    generated = "ss-mcp-" + "0" * 24
    names = ("aaa", "bbb", "ccc")
    site.fake.write_text(
        json.dumps(
            {
                "providers": [f"ss-mcp-{name}" for name in names],
                "provider_types": {f"ss-mcp-{name}": generated for name in names},
                "sandboxes": {},
            }
        )
    )
    refusing = site.wrapped(
        "refusing",
        "if sys.argv[1:] == ['provider', 'delete', 'ss-mcp-aaa']:\n"
        "    print('error: provider is attached to a sandbox', file=sys.stderr)\n"
        "    sys.exit(1)",
    )
    answer = ManagedCredentials(
        removed=tuple(RemovedProvider(server=n, provider=f"ss-mcp-{n}") for n in names)
    )
    registrar = site.registrar(read=lambda: answer, cli=refusing)
    registrar.report = lambda server, said: None
    for _ in range(3):
        await registrar.once()
    assert site.gateway()["providers"] == ["ss-mcp-aaa"]
    assert sum("ss-mcp-aaa is not deleted" in line for line in site.said) == 1


async def test_a_gateway_that_does_not_answer_leaves_the_credential_pending(site: Site) -> None:
    """Trouble that is not the credential's, a gateway that refuses connections, fails no
    credential and opens no envelope: it stays pending, said once and shown on the record,
    and is applied once the gateway answers."""
    site.set("notes", {"NOTES_TOKEN": VALUE})
    site.fake.write_text(
        json.dumps({"providers": [], "sandboxes": {}, "behaviour": "gateway-refuses"})
    )
    registrar = site.registrar()
    await registrar.once()
    await registrar.once()
    assert site.records.record("credential", "notes").state == "pending"
    assert site.credential("notes").reason is not None
    assert sum("waits" in line for line in site.said) == 1
    site.fake.write_text(json.dumps({"providers": [], "sandboxes": {}}))
    await registrar.once()
    assert site.records.record("credential", "notes").state == "applied"
    assert site.credential("notes").reason is None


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


def test_the_launcher_keeps_the_public_half_and_never_reads_the_private_one(
    tmp_path: Path,
) -> None:
    """M5 of the review of M3: the pair is made once, the public half kept beside the
    private one; later the launcher reads the public half alone, so a private key it could
    not read is no matter to it, and a public half that is gone is said, never derived."""
    key_file = private_dir(tmp_path / "sealing") / "registrar.json"
    made = make_key(key_file, "host-0123456789abcdef")
    assert made == sealing.public(RegistrarKey.model_validate_json(key_file.read_text()))
    assert public_file(key_file).stat().st_mode & 0o777 == 0o600
    os.chmod(key_file, 0o000)  # the launcher's process never opens it again
    try:
        assert make_key(key_file, "host-0123456789abcdef") == made
        public_file(key_file).unlink()
        with pytest.raises(LauncherError, match="cannot be read"):
            make_key(key_file, "host-0123456789abcdef")
        assert not public_file(key_file).exists()
    finally:
        os.chmod(key_file, 0o600)
