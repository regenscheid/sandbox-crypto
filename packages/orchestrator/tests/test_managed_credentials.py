# SPDX-License-Identifier: MIT
"""A managed server's static credential in control (docs/specs/managed-connectors-and-
skills.md, MC-18 to MC-23, MC-45; fixtures F4's store part, F5's control part and F13's
removal): stored only as its envelope, apart from the record, which no record, event or
answer holds; opened only by the registrar's key, only for its server and write; the
registrar's outcome clears it; a rotation keeps the server served; a removal clears what
is pending and lists the registrar's provider for deletion. Control store version 102."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from sandbox_science.contracts import sealing
from sandbox_science.contracts.sealing import Bound, CredentialReport, Envelope, SealingError
from sandbox_science.orchestrator.confinement.server import ConnectorAccessSettings, create_app
from sandbox_science.orchestrator.control import ControlError, ControlStore, migrations
from sandbox_science.orchestrator.control.store import store_path
from sandbox_science.orchestrator.managed import Actor, Credential, ManagedRecords, Server
from sandbox_science.orchestrator.managed import credentials as managed_credentials
from sandbox_science.orchestrator.managed.credentials import (
    KEY_FILE,
    pending,
    record_key,
    report,
    seal,
    set_sealed,
)
from sandbox_science.orchestrator.managed.declared import apply, apply_at_start, load, plan

from .test_confinement_control import private
from .test_confinement_credentials import MANAGER, configured
from .test_confinement_tls import worker_ready

VALUE = "test-secret-registrar-value-0123456789"
OTHER = "test-secret-rotated-value-9876543210"
ADMIN = Actor(way="app", name="alice", sub="sub-alice", admin=True)
MEMBER = Actor(way="app", name="bob", sub="sub-bob")
OPERATOR = Actor(way="cli", name="andy")
LAUNCHER = "test-secret-launcher-fence-capability-0123456789"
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
assert migrations.VERSION >= 102  # this lane's migration, managed_envelopes


@pytest.fixture(scope="module")
def key() -> sealing.RegistrarKey:
    return sealing.generate("research/atlas-test")


@pytest.fixture
def records(tmp_path: Path, key: sealing.RegistrarKey) -> Iterator[ManagedRecords]:
    control = ControlStore(store_path(tmp_path))
    record_key(tmp_path, sealing.public(key))
    found = ManagedRecords(control)
    found.add(OPERATOR, "server", "notes", NOTES)
    found.add(OPERATOR, "server", "research", ACCESS)
    yield found
    control.close()


def everything(folder: Path) -> bytes:
    """Every byte of the control store's files: the database, its log and its index."""
    return b"".join(
        path.read_bytes() for path in sorted(folder.glob(f"{store_path(folder).name}*"))
    )


def opened(key: sealing.RegistrarKey, records: ManagedRecords, server: str) -> dict[str, str]:
    """What the registrar opens of ``server``'s envelope pending, as control gives it."""
    (job,) = [item for item in pending(records).pending if item.server == server]
    return sealing.unseal(key, job.envelope, job.bound(key.deployment))


def applied(records: ManagedRecords, server: str, revision: str = "1") -> None:
    (job,) = [item for item in pending(records).pending if item.server == server]
    said = CredentialReport(
        state="applied", provider=job.provider, write=job.write, revision=revision
    )
    report(records, server, said)


def test_a_credential_is_stored_as_its_envelope_alone_which_only_the_registrar_opens(
    tmp_path: Path, records: ManagedRecords, key: sealing.RegistrarKey
) -> None:
    """F4 (the store) and MC-19, MC-21, MC-22: the record holds key names, state, write,
    key ID and digest; the value is in no file of the store, no event and no answer; the
    envelope, kept apart, opens with the registrar's key for its server and write."""
    envelope = seal(records, "notes", {"NOTES_TOKEN": VALUE})
    made = set_sealed(records, ADMIN, "notes", envelope, expected=0)
    body = made.body
    assert isinstance(body, Credential)
    assert (body.state, body.keys, body.write, body.sealed_to, body.digest, body.set_by) == (
        "pending", ("NOTES_TOKEN",), envelope.write, sealing.public(key).id,
        envelope.digest(), "alice",
    )  # fmt: skip
    assert records.record("server", "notes").state == "awaiting_credential"
    assert VALUE.encode() not in everything(tmp_path)
    shown = json.dumps(
        [made.model_dump(mode="json"), *(e.model_dump(mode="json") for e in records.events())]
    )
    assert VALUE not in shown
    assert envelope.sealed not in shown  # no answer or event echoes the envelope
    assert opened(key, records, "notes") == {"NOTES_TOKEN": VALUE}
    # Another key does not open it; nor does it open as another server's or write's.
    other = sealing.generate("research/atlas-test")
    (job,) = pending(records).pending
    with pytest.raises(SealingError):
        sealing.unseal(other, job.envelope, job.bound(key.deployment))
    moved = job.model_copy(update={"server": "research", "provider": "ss-mcp-research"})
    with pytest.raises(SealingError):
        sealing.unseal(key, moved.envelope, moved.bound(key.deployment))
    replayed = job.model_copy(update={"write": sealing.new_write()})
    with pytest.raises(SealingError):
        sealing.unseal(key, job.envelope, replayed.bound(key.deployment))


def test_only_an_admin_or_the_operator_sets_one_sealed_to_the_recorded_key_once(
    tmp_path: Path, records: ManagedRecords, key: sealing.RegistrarKey
) -> None:
    """MC-19, MC-42: a member is refused; an envelope sealed to another key, or offered
    with a write ID taken before, is refused; a server that takes no static credential
    takes none; with no key recorded nothing can be sealed. Each refusal is an event."""
    envelope = seal(records, "notes", {"NOTES_TOKEN": VALUE})
    with pytest.raises(ControlError, match="admins"):
        set_sealed(records, MEMBER, "notes", envelope, expected=0)
    other = sealing.generate("research/atlas-test")
    bound = Bound(
        deployment="research/atlas-test", server="notes", write=sealing.new_write(),
        provider="ss-mcp-notes", headers=NOTES.headers, scheme="Bearer",
    )  # fmt: skip
    foreign = sealing.seal(sealing.public(other), bound, {"NOTES_TOKEN": VALUE})
    with pytest.raises(ControlError, match="another key"):
        set_sealed(records, ADMIN, "notes", foreign, expected=0)
    set_sealed(records, ADMIN, "notes", envelope, expected=0)
    with pytest.raises(ControlError, match="taken before"):
        set_sealed(records, ADMIN, "notes", envelope, expected=1)
    records.add(OPERATOR, "server", "open", Server())
    with pytest.raises(ControlError, match="takes no static credential"):
        seal(records, "open", {})
    refused = [e for e in records.events() if e.outcome == "refused"]
    assert {e.operation for e in refused} == {"set"}
    assert len(refused) == 3
    (tmp_path / KEY_FILE).unlink()
    with pytest.raises(ControlError, match="no sealing key"):
        seal(records, "notes", {"NOTES_TOKEN": VALUE})


def test_a_credential_sealed_for_a_server_changed_since_is_refused_at_once(
    records: ManagedRecords,
) -> None:
    """Review of M6: an envelope names the server's headers, scheme and provider it was
    sealed for. Given the server's revision it was sealed for, a server changed since is a
    conflict that sets nothing, naming the revision it is at, rather than a pending
    setting the registrar fails to open."""
    envelope = seal(records, "notes", {"NOTES_TOKEN": VALUE})
    moved = NOTES.model_copy(update={"scheme": "Token"})
    records.change(OPERATOR, "server", "notes", moved, expected=1)
    with pytest.raises(ControlError, match="revision 2, not 1") as refused:
        set_sealed(records, ADMIN, "notes", envelope, expected=0, server_revision=1)
    assert (refused.value.kind, refused.value.details) == ("conflict", {"revision": 2})
    assert pending(records).pending == ()
    again = seal(records, "notes", {"NOTES_TOKEN": VALUE})
    made = set_sealed(records, ADMIN, "notes", again, expected=0, server_revision=2)
    assert made.revision == 1


def test_the_registrars_outcome_clears_the_envelope_and_a_stale_one_changes_nothing(
    tmp_path: Path, records: ManagedRecords, key: sealing.RegistrarKey
) -> None:
    """F5 (control's part), MC-20: ``applied`` with the provider's revision clears the
    envelope; a report of a write no longer pending, or for another provider, is refused."""
    first = set_sealed(
        records, ADMIN, "notes", seal(records, "notes", {"NOTES_TOKEN": VALUE}), expected=0
    )
    stale = first.body.write if isinstance(first.body, Credential) else None
    second = seal(records, "notes", {"NOTES_TOKEN": OTHER})
    set_sealed(records, ADMIN, "notes", second, expected=1)
    (job,) = pending(records).pending  # the first's envelope was cleared by the second
    assert job.write == second.write
    with pytest.raises(ControlError, match="not notes's credential pending"):
        report(
            records,
            "notes",
            CredentialReport(state="applied", provider="ss-mcp-notes", write=stale),
        )
    with pytest.raises(ControlError, match="not server notes's provider"):
        report(
            records,
            "notes",
            CredentialReport(state="applied", provider="notes", write=second.write),
        )
    applied(records, "notes", revision="7")
    done = records.record("credential", "notes").body
    assert isinstance(done, Credential)
    assert (done.state, done.provider, done.revision) == ("applied", "ss-mcp-notes", "7")
    assert done.applied_at is not None
    assert pending(records).pending == ()
    with records.control.read() as tx:
        left = tx.sql.execute("SELECT count(*) FROM managed_envelopes WHERE envelope IS NOT NULL")
        assert left.fetchone() == (0,)
        kept = tx.sql.execute("SELECT count(*) FROM managed_envelopes").fetchone()
        assert kept == (2,)  # both write IDs kept, so neither is taken again
    assert records.record("server", "notes").state != "awaiting_credential"
    (said,) = [
        e
        for e in records.events(kind="credential")
        if (e.operation, e.outcome) == ("applied", "done")
    ]
    assert (said.actor.name, said.detail["by"]) == ("alice", "registrar")


def test_a_rotation_keeps_the_server_served_and_a_failure_keeps_the_last_value(
    tmp_path: Path, records: ManagedRecords
) -> None:
    """MC-23: setting a credential again is a rotation: while the new value is pending,
    or failed, the provider holds the last, and the server stays served. An external
    credential set through the records stays served the same way (MC-50)."""
    set_sealed(records, ADMIN, "notes", seal(records, "notes", {"NOTES_TOKEN": VALUE}), expected=0)
    applied(records, "notes")
    set_sealed(records, ADMIN, "notes", seal(records, "notes", {"NOTES_TOKEN": OTHER}), expected=2)
    assert records.record("server", "notes").state != "awaiting_credential"
    (job,) = pending(records).pending
    said = CredentialReport(
        state="failed", provider=job.provider, write=job.write, reason="the gateway refused it"
    )
    report(records, "notes", said)
    failed = records.record("credential", "notes")
    assert isinstance(failed.body, Credential)
    assert (failed.state, failed.body.reason) == ("failed", "the gateway refused it")
    assert records.record("server", "notes").state != "awaiting_credential"
    adopted = ACCESS.model_copy(update={"provider": "research-access"})
    records.change(OPERATOR, "server", "research", adopted, expected=1)
    external = Credential(keys=ACCESS.keys(), state="external")
    records.add(OPERATOR, "credential", "research", external)
    envelope = seal(records, "research", {"CLIENT_ID": "id", "CLIENT_SECRET": VALUE})
    set_sealed(records, OPERATOR, "research", envelope, expected=1)
    assert records.record("server", "research").state != "awaiting_credential"
    inheriting = records.record("credential", "research").body
    assert isinstance(inheriting, Credential)
    # Nothing was applied: the operator's value is what the provider holds meanwhile.
    assert (inheriting.applied_at, inheriting.inherited) == (None, True)
    # Made the operator's again, what is pending is cleared: no one will open it.
    records.change(OPERATOR, "credential", "research", external, expected=2)
    assert [job.server for job in pending(records).pending] == []
    with records.control.read() as tx:
        cleared = tx.sql.execute(
            "SELECT count(*) FROM managed_envelopes "
            "WHERE server='research' AND envelope IS NOT NULL"
        )
        assert cleared.fetchone() == (0,)


def test_a_removal_clears_what_is_pending_and_lists_the_registrars_provider_to_delete(
    tmp_path: Path, records: ManagedRecords
) -> None:
    """MC-45, F13's records: removing a server takes its credential, clears its envelope
    pending, and lists its provider, ``ss-mcp-<server>``, which the registrar made, until
    the registrar reports it deleted; an adopted one is the operator's; no undo."""
    set_sealed(records, ADMIN, "notes", seal(records, "notes", {"NOTES_TOKEN": VALUE}), expected=0)
    applied(records, "notes")
    set_sealed(records, ADMIN, "notes", seal(records, "notes", {"NOTES_TOKEN": OTHER}), expected=2)
    removed = records.remove(ADMIN, "server", "notes", expected=1)
    assert pending(records).pending == ()
    with records.control.read() as tx:
        cleared = tx.sql.execute(
            "SELECT count(*) FROM managed_envelopes WHERE envelope IS NOT NULL"
        )
        assert cleared.fetchone() == (0,)  # nothing kept that no one will open
    (gone,) = pending(records).removed
    assert (gone.server, gone.provider) == ("notes", "ss-mcp-notes")
    (removal,) = [e for e in records.events(kind="server") if e.operation == "remove"]
    with pytest.raises(ControlError, match="has no undo"):
        records.undo(ADMIN, removal.event)
    with pytest.raises(ControlError, match="no provider of the registrar's to delete"):
        report(records, "notes", CredentialReport(state="deleted", provider="ss-mcp-other"))
    report(records, "notes", CredentialReport(state="deleted", provider="ss-mcp-notes"))
    assert pending(records).removed == ()
    (deleted,) = [
        e
        for e in records.events(kind="credential")
        if (e.operation, e.outcome) == ("deleted", "done")
    ]
    assert (deleted.actor.name, deleted.detail["by"]) == ("alice", "registrar")
    assert removed.status == "removed"
    # Withdrawn alone, a credential's envelope pending is cleared too.
    set_sealed(
        records,
        ADMIN,
        "research",
        seal(records, "research", {"CLIENT_ID": "a", "CLIENT_SECRET": VALUE}),
        expected=0,
    )
    records.remove(ADMIN, "credential", "research", expected=1)
    assert pending(records) == sealing.ManagedCredentials()
    with records.control.read() as tx:
        cleared = tx.sql.execute(
            "SELECT count(*) FROM managed_envelopes WHERE envelope IS NOT NULL"
        )
        assert cleared.fetchone() == (0,)


def test_the_store_keeps_each_write_id_and_only_ever_clears_an_envelope(
    tmp_path: Path, records: ManagedRecords
) -> None:
    """Version 102's rules, beneath the operations: no envelope row is deleted, none set
    again once cleared, and no write ID taken twice."""
    envelope = seal(records, "notes", {"NOTES_TOKEN": VALUE})
    set_sealed(records, ADMIN, "notes", envelope, expected=0)
    db = sqlite3.connect(store_path(tmp_path))
    try:
        for statement in (
            "DELETE FROM managed_envelopes",
            "UPDATE managed_envelopes SET server='research'",
            "INSERT OR REPLACE INTO managed_envelopes SELECT * FROM managed_envelopes",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(statement)
        # A second envelope pending for the server, even one that would replace the first
        # through the one-pending index, never deletes it (a note of the review of M3).
        row = ("b" * 32, "notes", "0" * 64, "1" * 64, "{}", "t")
        for verb in ("INSERT", "INSERT OR REPLACE"):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(f"{verb} INTO managed_envelopes VALUES(?,?,?,?,?,?)", row)
        db.execute("UPDATE managed_envelopes SET envelope=NULL")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE managed_envelopes SET envelope='{}'")
        with pytest.raises(sqlite3.IntegrityError):  # the registrar's provider is its server's
            db.execute("INSERT INTO managed_providers VALUES('notes', 'crypto-research-mcp', 't')")
    finally:
        db.close()


def test_a_files_credential_file_is_sealed_by_the_operators_apply_and_never_by_control(
    tmp_path: Path, records: ManagedRecords, key: sealing.RegistrarKey
) -> None:
    """MC-9, F4's file part: ``credential_file`` is read and sealed by the operator's apply
    (at the dry run too), stored as its envelope; applied again it is unchanged, with
    ``rotate`` it is sealed again; control's own apply at its start seals nothing."""
    secret = tmp_path / "secure" / "notes.env"
    secret.parent.mkdir()
    secret.write_text(f"NOTES_TOKEN={VALUE}\n")
    secret.chmod(0o600)
    path = tmp_path / "managed.toml"
    path.write_text(
        'label = "atlas-test"\n[servers.notes]\nurl = "https://notes.example.test/mcp"\n'
        'auth = "bearer"\nheaders = { Authorization = "NOTES_TOKEN" }\nscheme = "Bearer"\n'
        'credential_file = "secure/notes.env"\n'
    )
    records.remove(OPERATOR, "server", "notes", expected=1)

    def sealer(name: str, server: Server, file: Path) -> Envelope:
        values = managed_credentials.from_file(file, server.keys())
        return managed_credentials.seal_for(sealing.public(key), name, server, values)

    # Control applies the site's file at its start, never sealing: one whose credential
    # file would be sealed is refused there, and changes nothing.
    assert apply_at_start(tmp_path, path) is None
    assert records.record("server", "notes").status == "removed"
    found, digest = load(path)
    dry = plan(records, found, digest, sealer=sealer)
    made = apply(records, found, digest, by="cli:andy", expected=dry.digest, sealer=sealer)
    assert {f"{s.kind}/{s.name}": s.action for s in made.steps} == {
        "server/notes": "add", "credential/notes": "add",
    }  # fmt: skip
    assert opened(key, records, "notes") == {"NOTES_TOKEN": VALUE}
    assert records.record("credential", "notes").owner == "file:atlas-test"
    assert VALUE.encode() not in everything(tmp_path)
    again = apply(records, found, digest, by="cli:andy", sealer=sealer)
    assert {s.action for s in again.steps} == {"unchanged"}
    rotated = apply(
        records, found, digest, by="cli:andy", sealer=sealer, rotate=frozenset({"notes"})
    )
    assert {f"{s.kind}/{s.name}": s.action for s in rotated.steps}["credential/notes"] == "change"
    # One that stands is unchanged at control's apply too: it reads no credential file.
    assert apply_at_start(tmp_path, path) is not None


async def test_the_registrars_routes_need_its_token_and_answer_no_value(
    tmp_path: Path,
    unused_tcp_port_factory: Callable[[], int],
    key: sealing.RegistrarKey,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """MC-20, MC-22: ``GET /managed/credentials`` and its report on the manager listener
    with the manager's token, and on a host's own listener with the launcher's fence
    token; anything else 404. Control records the key it is given at its start."""
    caplog.set_level(logging.DEBUG)
    state = tmp_path / "state"
    control = ControlStore(store_path(state))
    records = ManagedRecords(control)
    records.add(OPERATOR, "server", "notes", NOTES)
    worker = web.Application()
    worker.router.add_get("/v1/ready", worker_ready)
    port = unused_tcp_port_factory()
    async with TestServer(worker) as backend:
        settings = configured(
            tmp_path, str(backend.make_url("")), port, projects=("crypto",),
            connectors=ConnectorAccessSettings(
                listen=f"127.0.0.1:{unused_tcp_port_factory()}", directory=tmp_path / "memory",
                issued=True,
            ),
            sealing=sealing.public(key),
        )  # fmt: skip
        async with TestServer(create_app(settings)), aiohttp.ClientSession() as http:
            assert managed_credentials.sealing_key(state) == sealing.public(key)
            envelope = seal(records, "notes", {"NOTES_TOKEN": VALUE})
            set_sealed(records, ADMIN, "notes", envelope, expected=0)
            url = f"http://127.0.0.1:{port}/managed/credentials"
            for token in (None, "test-secret-wrong", LAUNCHER):
                headers = {"Authorization": f"Bearer {token}"} if token else {}
                async with http.get(url, headers=headers) as refused:
                    assert refused.status == 404
            manager = {"Authorization": "Bearer " + MANAGER}
            async with http.get(url, headers=manager) as ok:
                found = sealing.ManagedCredentials.model_validate(await ok.json())
            (job,) = found.pending
            assert sealing.unseal(key, job.envelope, job.bound(key.deployment)) == {
                "NOTES_TOKEN": VALUE
            }
            said = CredentialReport(state="applied", provider=job.provider, write=job.write)
            async with http.post(
                f"{url}/notes", data=said.model_dump_json(), headers=manager
            ) as ok:
                assert (ok.status, (await ok.json())["state"]) == (200, "applied")
            async with http.post(
                f"{url}/notes", data=said.model_dump_json(), headers=manager
            ) as stale:
                assert stale.status == 409
    fence = private(tmp_path / "fence.sha256", hashlib.sha256(LAUNCHER.encode()).hexdigest())
    host = configured(
        tmp_path, "http://127.0.0.1:9", unused_tcp_port_factory(), projects=("crypto",),
        manager_token_sha256_file=None, fence_token_sha256_file=fence,
        connectors=ConnectorAccessSettings(
            listen=f"127.0.0.1:{unused_tcp_port_factory()}", directory=tmp_path / "connectors"
        ),
        sealing=None,
    )  # fmt: skip
    async with TestServer(create_app(host)) as own, aiohttp.ClientSession() as http:
        url = str(own.make_url("/managed/credentials"))
        async with http.get(url, headers={"Authorization": "Bearer " + MANAGER}) as refused:
            assert refused.status == 404
        async with http.get(url, headers={"Authorization": "Bearer " + LAUNCHER}) as ok:
            assert ok.status == 200
        # Started without a key, control removes the one recorded: nothing is sealed to it.
        with pytest.raises(ControlError, match="no sealing key"):
            managed_credentials.sealing_key(state)
    control.close()
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert VALUE not in logged
    assert envelope.sealed not in logged


def test_the_app_names_no_adopted_provider_and_sets_no_credential_of_one(
    tmp_path: Path, records: ManagedRecords
) -> None:
    """H1 of the review of M3 (MC-8, MC-50): an adopted provider is the operator's, which
    the registrar would write into: the app names none, changes none and sets the
    credential of none; and no interactive record may newly name a provider a file's
    record adopts, while several of one file's servers may share one."""
    rogue = ACCESS.model_copy(update={"provider": "crypto-research-mcp"})
    with pytest.raises(ControlError, match="adopted provider is the operator's"):
        records.add(ADMIN, "server", "rogue", rogue)
    with pytest.raises(ControlError, match="adopted provider is the operator's"):
        records.change(ADMIN, "server", "research", rogue, expected=1)
    records.change(OPERATOR, "server", "research", rogue, expected=1)
    # Changing anything else of it, the provider kept, is the app's as before; dropping
    # the provider is the operator's too.
    records.change(ADMIN, "server", "research", rogue.model_copy(update={"about": "x"}), expected=2)
    with pytest.raises(ControlError, match="adopted provider is the operator's"):
        records.change(ADMIN, "server", "research", ACCESS, expected=3)
    values = {"CLIENT_ID": "id", "CLIENT_SECRET": VALUE}
    with pytest.raises(ControlError, match="is the operator's"):
        set_sealed(records, ADMIN, "research", seal(records, "research", values), expected=0)
    set_sealed(records, OPERATOR, "research", seal(records, "research", values), expected=0)
    path = tmp_path / "site.toml"
    path.write_text(
        'label = "site"\n'
        + "".join(
            f'[servers.{name}]\nauth = "headers"\nprovider = "shared"\n'
            'headers = { "X-Id" = "SHARED_ID" }\ncredential = "external"\n'
            for name in ("first", "second")
        )
    )
    found, digest = load(path)
    apply(records, found, digest, by="operator")  # one file's servers share it
    with pytest.raises(ControlError, match="adopted by server first, owned by file:site"):
        records.add(OPERATOR, "server", "third", rogue.model_copy(update={"provider": "shared"}))
    refused = [e for e in records.events(kind="server") if e.outcome == "refused"]
    assert len(refused) == 4


def test_a_provider_handed_out_is_listed_until_deleted_whatever_its_report_came_to(
    tmp_path: Path, records: ManagedRecords
) -> None:
    """M2 of the review of M3: ``ss-mcp-<server>`` is recorded when an envelope for it is
    handed to the registrar, before the registrar can write it, and listed for deletion
    once no server uses it, until the registrar reports it deleted: after a report lost
    and a withdrawal, and after the server moves to an adopted provider."""
    set_sealed(records, ADMIN, "notes", seal(records, "notes", {"NOTES_TOKEN": VALUE}), expected=0)
    assert [job.provider for job in pending(records).pending] == ["ss-mcp-notes"]
    # Its report lost: control never hears that the registrar wrote it.
    records.remove(ADMIN, "credential", "notes", expected=1)
    (gone,) = pending(records).removed
    assert (gone.server, gone.provider) == ("notes", "ss-mcp-notes")
    report(records, "notes", CredentialReport(state="deleted", provider="ss-mcp-notes"))
    assert pending(records).removed == ()
    # Applied, then the server moved to an adopted provider: its own is no one's now.
    set_sealed(records, ADMIN, "notes", seal(records, "notes", {"NOTES_TOKEN": VALUE}), expected=2)
    applied(records, "notes")
    assert pending(records).removed == ()
    with pytest.raises(ControlError, match="no provider of the registrar's to delete"):
        report(records, "notes", CredentialReport(state="deleted", provider="ss-mcp-notes"))
    moved = NOTES.model_copy(update={"provider": "op"})
    records.change(OPERATOR, "server", "notes", moved, expected=1)
    (gone,) = pending(records).removed
    assert gone.provider == "ss-mcp-notes"
    report(records, "notes", CredentialReport(state="deleted", provider="ss-mcp-notes"))
    assert pending(records).removed == ()


def test_a_waiting_report_shows_why_on_the_record_and_a_refused_one_names_the_registrar(
    tmp_path: Path, records: ManagedRecords
) -> None:
    """M3 and L5 of the review of M3: the registrar's ``waiting`` puts why on the pending
    record, once for each new reason; a report control refuses is recorded as the
    registrar's, never as the refused change of the person who set the credential."""
    set_sealed(records, ADMIN, "notes", seal(records, "notes", {"NOTES_TOKEN": VALUE}), expected=0)
    (job,) = pending(records).pending
    said = CredentialReport(
        state="waiting", provider=job.provider, write=job.write, reason="the gateway is away"
    )
    report(records, "notes", said)
    report(records, "notes", said)
    held = records.record("credential", "notes")
    assert isinstance(held.body, Credential)
    assert (held.state, held.body.reason, held.revision) == ("pending", "the gateway is away", 2)
    stale = said.model_copy(update={"write": "0" * 32})
    with pytest.raises(ControlError, match="not notes's credential pending"):
        report(records, "notes", stale)
    (refused,) = [e for e in records.events(kind="credential") if e.outcome == "refused"]
    assert (refused.operation, refused.detail["by"]) == ("waiting", "registrar")


def test_a_cleared_envelope_leaves_no_ciphertext_in_the_store_file(
    tmp_path: Path, records: ManagedRecords
) -> None:
    """A note of the review of M3: what is cleared is overwritten (``secure_delete``), so
    that the envelope's ciphertext is in no free page of the store once checkpointed. The
    value is long enough that the shorter row written in the old one's place does not
    cover it, as a short one's may."""
    envelope = seal(records, "notes", {"NOTES_TOKEN": VALUE + "-" + "x" * 2000})
    set_sealed(records, ADMIN, "notes", envelope, expected=0)
    applied(records, "notes")
    db = sqlite3.connect(store_path(tmp_path))
    try:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        db.close()
    assert envelope.sealed[:64].encode() not in store_path(tmp_path).read_bytes()


def test_a_credential_file_is_read_as_the_owners_file_is_and_no_name_is_repeated(
    tmp_path: Path,
) -> None:
    """Notes and L4 of the review of M3: a comment after a value, unquoted or quoted, is no
    part of it, as ``access_provider`` reads the owner's file; quotes that do not match are
    refused; and what ``--from-env`` names is never repeated, since it may be the value."""
    file = tmp_path / "values.env"
    file.write_text("A=plain # the comment\nB = \"with # inside\"  # after\nC='x' trailing\n")
    file.chmod(0o600)
    with pytest.raises(ControlError, match="line 3, C: its quotes do not match"):
        managed_credentials.from_file(file, ("A", "B"))
    file.write_text('A=plain # the comment\nB = "with # inside"  # after\n')
    assert managed_credentials.from_file(file, ("A", "B")) == {"A": "plain", "B": "with # inside"}
    with pytest.raises(ControlError) as refused:
        managed_credentials.from_environment({"A": "test-secret-sk/abc+123"}, ("A",), {})
    assert "test-secret" not in refused.value.message


def test_a_server_moved_to_another_provider_waits_for_its_credential_there(
    records: ManagedRecords,
) -> None:
    """L5 of the re-check of M3: a credential's value is in the provider it went to, the
    registrar's last or, for the operator's, the one its server had: a server moved to
    another waits for a credential there, never served from a provider that holds none or
    an earlier value; and its own provider, holding an earlier value, is listed to delete."""
    adopted = NOTES.model_copy(update={"provider": "operator-p"})
    # (A) The operator's value, in its adopted provider: moved to its own, the server waits.
    records.change(OPERATOR, "server", "notes", adopted, expected=1)
    records.add(OPERATOR, "credential", "notes", Credential(keys=NOTES.keys(), state="external"))
    assert records.record("server", "notes").state != "awaiting_credential"
    records.change(OPERATOR, "server", "notes", NOTES, expected=2)
    assert records.record("server", "notes").state == "awaiting_credential"
    moved = records.record("credential", "notes").body
    assert isinstance(moved, Credential)
    assert (moved.state, moved.provider) == ("external", "operator-p")
    records.change(OPERATOR, "server", "research", ACCESS, expected=1)  # an unrelated change
    records.change(OPERATOR, "server", "notes", adopted, expected=3)  # back: served again
    assert records.record("server", "notes").state != "awaiting_credential"
    # (B) Applied to its own, rotated into an adopted one, moved back to its own: it waits,
    # and its own provider, which holds the earlier value, is listed to delete.
    records.remove(OPERATOR, "credential", "notes", expected=2)
    records.change(OPERATOR, "server", "notes", NOTES, expected=4)
    set_sealed(
        records, OPERATOR, "notes", seal(records, "notes", {"NOTES_TOKEN": VALUE}), expected=3
    )
    applied(records, "notes")
    records.change(OPERATOR, "server", "notes", adopted, expected=5)
    assert [gone.provider for gone in pending(records).removed] == ["ss-mcp-notes"]
    set_sealed(
        records, OPERATOR, "notes", seal(records, "notes", {"NOTES_TOKEN": OTHER}), expected=5
    )
    applied(records, "notes")
    records.change(OPERATOR, "server", "notes", NOTES, expected=6)
    assert records.record("server", "notes").state == "awaiting_credential"
    assert [gone.provider for gone in pending(records).removed] == ["ss-mcp-notes"]
    # Set again: its own provider takes it, and is used.
    set_sealed(
        records, OPERATOR, "notes", seal(records, "notes", {"NOTES_TOKEN": VALUE}), expected=7
    )
    assert pending(records).removed == ()
    assert [job.provider for job in pending(records).pending] == ["ss-mcp-notes"]


def test_waiting_reasons_make_a_few_events_a_write_at_most(records: ManagedRecords) -> None:
    """A note of the re-check of M3: a reason that changes at every poll changes the record
    and makes an event no more than ``MAX_WAITING`` times for one write."""
    set_sealed(records, ADMIN, "notes", seal(records, "notes", {"NOTES_TOKEN": VALUE}), expected=0)
    (job,) = pending(records).pending
    for attempt in range(3 * managed_credentials.MAX_WAITING):
        said = CredentialReport(
            state="waiting", provider=job.provider, write=job.write, reason=f"try {attempt}"
        )
        report(records, "notes", said)
    waits = [e for e in records.events(kind="credential", limit=100) if e.operation == "waiting"]
    assert len(waits) == managed_credentials.MAX_WAITING
    held = records.record("credential", "notes").body
    assert isinstance(held, Credential)
    assert held.reason == f"try {managed_credentials.MAX_WAITING - 1}"


def test_a_cleared_envelope_is_left_in_no_write_ahead_log(
    tmp_path: Path, records: ManagedRecords
) -> None:
    """L6 of the re-check of M3, and L5 of its final check: once a change clears an
    envelope, its process checkpoints and truncates the store's write-ahead log, whose
    frames held it; a reader that holds the log then leaves the truncation owed, in the
    store itself, so that control's next poll for the registrar makes it, though another
    process, such as the CLI's or the workspace's, made the change."""
    wal = Path(f"{store_path(tmp_path)}-wal")

    def held(marker: bytes) -> bool:
        return marker in (wal.read_bytes() if wal.exists() else b"") or (
            marker in store_path(tmp_path).read_bytes()
        )

    envelope = seal(records, "notes", {"NOTES_TOKEN": VALUE + "-" + "x" * 2000})
    set_sealed(records, ADMIN, "notes", envelope, expected=0)
    marker = envelope.sealed[100:164].encode()
    assert held(marker)
    applied(records, "notes")
    assert not held(marker)
    values = {"CLIENT_ID": "id", "CLIENT_SECRET": VALUE + "-" + "y" * 2000}
    envelope = seal(records, "research", values)
    set_sealed(records, ADMIN, "research", envelope, expected=0)
    marker = envelope.sealed[100:164].encode()
    control = ManagedRecords(ControlStore(store_path(tmp_path)))  # control's own process
    assert [job.server for job in pending(control).pending] == ["research"]  # handed out
    reader = sqlite3.connect(store_path(tmp_path))
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM managed_records").fetchone()
        records.remove(OPERATOR, "credential", "research", expected=1)  # the CLI's, clearing
        assert held(marker)  # the reader holds the log: owed
    finally:
        reader.close()
    try:
        pending(control)
    finally:
        control.control.close()
    assert not held(marker)


def test_no_server_adopts_a_provider_named_as_the_registrars(records: ManagedRecords) -> None:
    """A note of the re-check of M3: ``ss-mcp-…`` is the registrar's own: no server adopts
    a provider of that name, so that no server's credential is written into another's."""
    with pytest.raises(ValueError, match="registrar's own"):
        Server.model_validate({**NOTES.model_dump(), "provider": "ss-mcp-research"})


def test_an_external_credential_is_one_of_a_server_that_adopts_a_provider(
    records: ManagedRecords,
) -> None:
    """L4 of the final check of M3: an ``external`` credential is in the operator's provider
    the server adopts; a server that adopts none would be shown served from ss-mcp-<name>,
    which only the registrar makes, and that provider then listed to delete."""
    external = Credential(keys=NOTES.keys(), state="external")
    with pytest.raises(ControlError, match="adopts no provider"):
        records.add(OPERATOR, "credential", "notes", external)
    assert records.record("server", "notes").state == "awaiting_credential"
    adopted = NOTES.model_copy(update={"provider": "operator-p"})
    records.change(OPERATOR, "server", "notes", adopted, expected=1)
    records.add(OPERATOR, "credential", "notes", external)
    assert records.record("server", "notes").state != "awaiting_credential"
    assert pending(records).removed == ()
