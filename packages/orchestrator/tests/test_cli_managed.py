# SPDX-License-Identifier: MIT
"""``sandbox-science-harness managed`` (docs/specs/managed-connectors-and-skills.md, MC-7
to MC-9, MC-44): the operator's commands on the control store's records, attributed to
their login name, credentials never taken as an argument, and ``apply`` with its dry run."""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
from typing import Any

import pytest

from sandbox_science.contracts import sealing
from sandbox_science.contracts.oauth import origin_of, server_of
from sandbox_science.orchestrator import cli, cli_managed
from sandbox_science.orchestrator.control import ControlStore
from sandbox_science.orchestrator.control.store import store_path
from sandbox_science.orchestrator.managed import ManagedRecords
from sandbox_science.orchestrator.managed.credentials import pending, record_key

SECRET = "test-secret-0123456789"


@pytest.fixture(autouse=True)
def login(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("getpass.getuser", lambda: "andy")


def _run(capsys: pytest.CaptureFixture[str], state: Path, *argv: str) -> tuple[int, Any, str]:
    status = cli.main(["managed", *argv[:2], *argv[2:], "--state-dir", str(state)])
    out, err = capsys.readouterr()
    return status, json.loads(out) if status == 0 else None, err


def _grant(key: Any, registration: Any) -> Any:
    """A refresh token sealed as the auth job seals one: the exchange's report holds it."""
    from sandbox_science.contracts.oauth import seal_value
    from sandbox_science.contracts.sealing import new_write, sealed_now

    bound = registration.bound(key.deployment, "notes", new_write(), "refresh_token", sealed_now())
    return seal_value(sealing.public(key), bound, "test-secret-refresh-cli-0123")


def _records(state: Path) -> ManagedRecords:
    return ManagedRecords(ControlStore(store_path(state)))


def test_the_operators_changes_are_attributed_to_their_login_name(tmp_path, capsys):
    """MC-7: ``cli:<name>``, the way ``cli``."""
    status, made, _ = _run(capsys, tmp_path, "server", "add", "papers", "--about", "Papers")
    assert status == 0
    assert (made["revision"], made["owner"], made["body"]["about"]) == (1, "interactive", "Papers")
    status, events, _ = _run(capsys, tmp_path, "events")
    assert (events[0]["actor"]["way"], events[0]["actor"]["name"]) == ("cli", "andy")


def test_each_record_changes_through_its_command(tmp_path, capsys):
    run = lambda *argv: _run(capsys, tmp_path, *argv)  # noqa: E731
    assert (
        run("server", "add", "papers", "--auth", "headers", "--header", "X-Key=PAPERS_KEY")[0] == 0
    )
    assert run("server", "change", "papers", "--no-index", "--expected", "1")[1]["revision"] == 2
    assert run("project", "add", "crypto")[0] == 0
    assert run("assign", "crypto", "papers")[1]["state"] == "awaiting_credential"
    assert run("server", "disable", "papers", "--expected", "2")[1]["status"] == "disabled"
    assert run("server", "restore", "papers", "--expected", "3")[1]["status"] == "active"
    assert run("unassign", "crypto", "papers", "--expected", "1")[1]["status"] == "removed"
    source = ("source", "add", "pack", "--git", "https://git.example/pack", "--ref", "main")
    assert run(*source)[1]["body"]["ref"] == "main"
    assert run("source", "change", "pack", "--model-pass", "--expected", "1")[1]["body"] == {
        "kind": "git",
        "origin": "https://git.example/pack",
        "ref": "main",
        "path": None,
        "model_pass": True,
    }
    assert run("source", "remove", "pack", "--expected", "2")[0] == 0
    assert run("project", "remove", "crypto", "--expected", "1")[0] == 0
    _, listed, _ = run("list")
    assert [record["name"] for record in listed] == ["papers"]
    _, shown, _ = run("show", "server", "papers")
    assert [event["operation"] for event in shown["events"]][:2] == ["restore", "disable"]


def test_a_stale_revision_and_a_files_record_are_refused_with_their_reason(tmp_path, capsys):
    _run(capsys, tmp_path, "server", "add", "papers")
    status, _, err = _run(capsys, tmp_path, "server", "disable", "papers")
    assert status == 1
    assert err.startswith("error: conflict: server papers is at revision 1, not 0")
    path = tmp_path / "site.toml"
    path.write_text('label = "site"\n[servers.portal]\n')
    assert _run(capsys, tmp_path, "apply", str(path))[0] == 0
    shown = _run(capsys, tmp_path, "show", "server", "portal")[1]
    assert shown["record"]["owner"] == "file:site"
    assert shown["applied"] == hashlib.sha256(path.read_bytes()).hexdigest()
    status, _, err = _run(capsys, tmp_path, "server", "remove", "portal", "--expected", "1")
    assert "owned by the file site" in err
    assert _run(capsys, tmp_path, "detach", "server", "portal", "--expected", "1")[0] == 0
    assert _run(capsys, tmp_path, "server", "remove", "portal", "--expected", "2")[0] == 0


def test_undo_reverses_a_latest_change(tmp_path, capsys):
    _run(capsys, tmp_path, "server", "add", "papers")
    _run(capsys, tmp_path, "project", "add", "crypto")
    _run(capsys, tmp_path, "assign", "crypto", "papers")
    event = _run(capsys, tmp_path, "events")[1][0]["event"]
    status, undone, _ = _run(capsys, tmp_path, "undo", str(event))
    assert (status, undone["status"]) == (0, "removed")


def test_apply_prints_its_dry_run_and_applies_only_the_plan_it_showed(tmp_path, capsys):
    """MC-8: ``--dry-run`` changes nothing; ``--plan`` refuses another plan."""
    path = tmp_path / "file.toml"
    path.write_text(
        'label = "atlas-test"\n[servers.papers]\n[projects.crypto]\nservers = ["papers"]\n'
    )
    status, dry, _ = _run(capsys, tmp_path, "apply", str(path), "--dry-run")
    assert (status, dry["applied"]) == (0, False)
    assert [step["action"] for step in dry["steps"]] == ["add", "add", "add"]
    assert _run(capsys, tmp_path, "list")[1] == []
    status, _, err = _run(capsys, tmp_path, "apply", str(path), "--plan", "0" * 64)
    assert (status, "changed since the dry run" in err) == (1, True)
    status, made, _ = _run(capsys, tmp_path, "apply", str(path), "--plan", dry["digest"])
    assert (status, made["applied"]) == (0, True)
    events = _run(capsys, tmp_path, "events")[1]
    assert (events[0]["operation"], events[0]["actor"]["name"]) == ("apply", "atlas-test")
    assert events[0]["detail"]["by"] == "cli:andy"


def test_a_credential_is_never_an_argument(tmp_path, capsys):
    """MC-9, F4's CLI part: no option takes a value."""
    _run(
        capsys,
        tmp_path,
        "server",
        "add",
        "papers",
        "--auth",
        "bearer",
        "--header",
        "Authorization=TOKEN",
    )
    for given in (["--value", SECRET], [f"TOKEN={SECRET}"]):
        with pytest.raises(SystemExit) as refused:
            cli.main(
                ["managed", "credential", "set", "papers", *given, "--state-dir", str(tmp_path)]
            )
        assert refused.value.code == 2
    capsys.readouterr()


def test_a_credential_file_must_be_the_operators_own_and_private(tmp_path, capsys):
    _run(
        capsys,
        tmp_path,
        "server",
        "add",
        "papers",
        "--auth",
        "bearer",
        "--header",
        "Authorization=TOKEN",
    )
    values = tmp_path / "papers.env"
    values.write_text(f"# the token\nexport TOKEN='{SECRET}'\n")
    values.chmod(0o644)
    status, _, err = _run(
        capsys, tmp_path, "credential", "set", "papers", "--from-file", str(values)
    )
    assert (status, "mode 600" in err) == (1, True)
    link = tmp_path / "link.env"
    link.symlink_to(values)
    values.chmod(0o600)
    status, _, err = _run(capsys, tmp_path, "credential", "set", "papers", "--from-file", str(link))
    assert (status, "cannot open" in err) == (1, True)
    values.write_text("OTHER=1\n")
    status, _, err = _run(
        capsys, tmp_path, "credential", "set", "papers", "--from-file", str(values)
    )
    assert "gives no TOKEN" in err


def test_a_read_credential_is_sealed_and_stored_as_its_envelope_alone(
    tmp_path, capsys, monkeypatch
):
    """F4 (the CLI), MC-9, MC-19: read from a file or the environment, it is sealed in the
    operator's process to the registrar's key control recorded and stored only as its
    envelope; no output, file of the store, record or event holds the value, and the
    envelope opens with the registrar's key alone. Without a key nothing is stored."""
    _run(
        capsys,
        tmp_path,
        "server",
        "add",
        "papers",
        "--auth",
        "bearer",
        "--header",
        "Authorization=TOKEN",
    )
    values = tmp_path / "papers.env"
    values.write_text(f'TOKEN="{SECRET}"\n')
    os.chmod(values, 0o600)
    monkeypatch.setenv("PAPERS_TOKEN", SECRET)
    status, _, err = _run(
        capsys, tmp_path, "credential", "set", "papers", "--from-file", str(values)
    )
    assert (status, "no sealing key" in err, SECRET in err) == (1, True, False)
    key = sealing.generate("host-0123456789abcdef")
    record_key(tmp_path, sealing.public(key))
    status, shown, _ = _run(capsys, tmp_path, "key")
    assert (status, shown["id"]) == (0, sealing.public(key).id)
    for expected, given in (
        (0, ["--from-file", str(values)]),
        (1, ["--from-env", "TOKEN=PAPERS_TOKEN"]),
    ):
        status, made, err = _run(
            capsys, tmp_path, "credential", "set", "papers", *given, "--expected", str(expected)
        )
        assert (status, made["body"]["state"], SECRET in json.dumps(made)) == (0, "pending", False)
        assert ("not a revocation" in err) == bool(expected)  # MC-23: a rotation says so
    for stored in tmp_path.glob(f"{store_path(tmp_path).name}*"):
        assert SECRET.encode() not in stored.read_bytes()
    records = _records(tmp_path)
    assert SECRET not in json.dumps([e.model_dump(mode="json") for e in records.events()])
    (job,) = pending(records).pending
    assert sealing.unseal(key, job.envelope, job.bound(key.deployment)) == {"TOKEN": SECRET}
    records.control.close()
    monkeypatch.delenv("PAPERS_TOKEN")
    status, _, err = _run(
        capsys, tmp_path, "credential", "set", "papers", "--from-env", "TOKEN=PAPERS_TOKEN"
    )
    assert "the environment gives no TOKEN" in err


def test_a_removed_server_or_source_is_added_again_at_its_tombstones_revision(tmp_path, capsys):
    """MC-3: ``add --expected`` names the tombstone's revision."""
    run = lambda *argv: _run(capsys, tmp_path, *argv)  # noqa: E731
    origin = ("--git", "https://git.example/pack")
    for kind, extra in (("server", ()), ("source", origin)):
        assert run(kind, "add", "named", *extra)[0] == 0
        assert run(kind, "remove", "named", "--expected", "1")[0] == 0
        status, again, _ = run(kind, "add", "named", *extra, "--expected", "2")
        assert (status, again["revision"], again["status"]) == (0, 3, "active")


def test_an_empty_name_is_refused_as_a_request_with_its_event(tmp_path, capsys):
    status, _, err = _run(capsys, tmp_path, "server", "add", "")
    assert (status, err.startswith("error: invalid_request:")) == (1, True)
    events = _run(capsys, tmp_path, "events")[1]
    assert (events[0]["outcome"], events[0]["name"]) == ("refused", "-")


def test_a_fifo_given_as_a_credential_file_is_refused_at_once(tmp_path, capsys):
    """MC-9: the file is opened without waiting for a writer, then refused."""
    _run(
        capsys,
        tmp_path,
        "server",
        "add",
        "papers",
        "--auth",
        "bearer",
        "--header",
        "Authorization=TOKEN",
    )
    fifo = tmp_path / "papers.env"
    os.mkfifo(fifo, 0o600)
    status, _, err = _run(capsys, tmp_path, "credential", "set", "papers", "--from-file", str(fifo))
    assert (status, "not a regular file" in err) == (1, True)


@pytest.mark.parametrize("budget", ["0", "-5", "100000001", "lots"])
def test_the_fetch_owners_pass_budget_is_bounded_as_its_settings_are(tmp_path, capsys, budget):
    """Final check L-i: the host owner's --pass-budget takes 1 to 100,000,000 tokens, as
    the launcher's [skills] pass_budget and control's fetch_pass_budget do."""
    state = tmp_path / "state"
    with pytest.raises(SystemExit) as refused:
        cli.main(["managed", "fetch-owner", "--pass-budget", budget, "--state-dir", str(state)])
    assert refused.value.code == 2
    assert "argument --pass-budget" in capsys.readouterr().err


def test_the_operator_repairs_a_record_that_no_longer_reads(tmp_path, capsys):
    """Re-check of M2, N1: a stored server that no longer parses as one (a key an earlier
    version's checks let in) is listed and shown, ``unreadable``, and disabled, restored,
    changed or removed, its assignment and credential with it."""
    from .managed_support import unparsed

    run = lambda *argv: _run(capsys, tmp_path, *argv)  # noqa: E731
    run("server", "add", "research", "--auth", "headers", "--header", "X-Key=RESEARCH_KEY")
    run("server", "add", "papers")
    run("project", "add", "crypto")
    run("assign", "crypto", "research")
    run("assign", "crypto", "papers")
    broken = json.dumps({"auth": "headers", "headers": {"X-Key": "research_key"}})
    unparsed(tmp_path, "server", "research", broken)
    status, listed, _ = run("list", "--kind", "server")
    assert status == 0
    assert {r["name"]: r["state"] for r in listed}["research"] == "unreadable"
    status, shown, _ = run("show", "server", "research")
    assert (status, shown["record"]["state"]) == (0, "unreadable")
    assert shown["record"]["body"]["headers"] == {"X-Key": "research_key"}
    _, listed, _ = run("list", "--kind", "assignment")
    assert {r["name"]: r["state"] for r in listed}["crypto/research"] == "invalid_record"
    assert run("server", "disable", "research", "--expected", "1")[1]["status"] == "disabled"
    assert run("server", "restore", "research", "--expected", "2")[1]["status"] == "active"
    status, _, err = run("server", "remove", "research", "--expected", "3")
    assert status == 0, err
    _, listed, _ = run("list")
    assert sorted((r["kind"], r["name"]) for r in listed) == [
        ("assignment", "crypto/papers"),
        ("project", "crypto"),
        ("server", "papers"),
    ]
    # Changed instead, a sound body is written over the one that no longer parses.
    run("server", "add", "notes", "--auth", "headers", "--header", "X-Key=NOTES_KEY")
    unparsed(tmp_path, "server", "notes", broken)
    status, changed, err = run(
        "server", "change", "notes", "--header", "X-Key=NOTES_KEY", "--expected", "1"
    )
    assert (status, changed["state"], changed["body"]["headers"]) == (
        0,
        "awaiting_credential",
        {"X-Key": "NOTES_KEY"},
    ), err


def test_the_operator_removes_a_record_whose_name_its_kind_no_longer_takes(tmp_path, capsys):
    """Re-check of M2, N1: a server stored under a name the records no longer take is
    shown, unassigned and removed by that name; none is made by it."""
    from .managed_support import unreadable_name

    run = lambda *argv: _run(capsys, tmp_path, *argv)  # noqa: E731
    run("project", "add", "crypto")
    long = unreadable_name(tmp_path, "crypto")
    status, shown, err = run("show", "server", long)
    assert (status, shown["record"]["state"]) == (0, "unreadable"), err
    status, _, err = run("unassign", "crypto", long, "--expected", "1")
    assert status == 0, err
    status, _, err = run("server", "disable", long, "--expected", "1")
    assert status == 0, err
    status, _, err = run("server", "remove", long, "--expected", "2")
    assert status == 0, err
    assert [r["name"] for r in run("list")[1]] == ["crypto"]
    status, _, err = run("server", "add", long, "--expected", "3")
    assert status == 1
    assert "cannot name a server" in err


def test_a_server_naming_one_header_twice_in_two_cases_is_refused(tmp_path, capsys):
    """Re-check of M2, L-b: as the operator adds it."""
    twice = ("--header", "Authorization=PAPERS_TOKEN", "--header", "authorization=OTHER")
    status, _, err = _run(capsys, tmp_path, "server", "add", "papers", "--auth", "headers", *twice)
    assert status == 1
    assert "differ only in case" in err
    assert _records(tmp_path).records() == []


def test_a_credential_sealed_on_the_operators_machine_goes_in_as_its_envelope_alone(
    tmp_path, capsys, monkeypatch
):
    """MC-9, MC-21 in Kubernetes: ``seal``, with no control store, seals to the key
    ``managed key`` printed for the server ``managed show`` printed; ``credential set
    --envelope -`` in control's container then takes the envelope alone, so no value
    enters it. A seal for another server's record, or another key's ID, is refused."""
    state = tmp_path / "deployment"
    _run(
        capsys,
        state,
        "server",
        "add",
        "papers",
        "--auth",
        "bearer",
        "--header",
        "Authorization=TOKEN",
    )
    key = sealing.generate("research/atlas-test")
    record_key(state, sealing.public(key))
    printed = tmp_path / "printed"
    printed.mkdir()
    for name, argv in (("key.json", ["key"]), ("server.json", ["show", "server", "papers"])):
        status, shown, _ = _run(capsys, state, *argv)
        (printed / name).write_text(json.dumps(shown))
    values = tmp_path / "papers.env"
    values.write_text(f"TOKEN={SECRET}\n")
    values.chmod(0o600)
    argv = ["managed", "seal", "papers", "--key", str(printed / "key.json"), "--server",
            str(printed / "server.json"), "--from-file", str(values)]  # fmt: skip
    assert cli.main(argv) == 0
    envelope = capsys.readouterr().out
    assert SECRET not in envelope
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(envelope.encode())))
    status, made, _ = _run(capsys, state, "credential", "set", "papers", "--envelope", "-")
    assert (status, made["body"]["state"]) == (0, "pending")
    records = _records(state)
    (job,) = pending(records).pending
    assert sealing.unseal(key, job.envelope, job.bound(key.deployment)) == {"TOKEN": SECRET}
    records.control.close()
    assert cli.main([*argv[:2], "notes", *argv[3:]]) == 1
    assert "not server notes shown" in capsys.readouterr().err
    other = json.loads((printed / "key.json").read_text()) | {"id": "0" * 64}
    (printed / "key.json").write_text(json.dumps(other))
    assert cli.main(argv) == 1
    assert "another key's ID" in capsys.readouterr().err


def test_connect_prints_the_authorization_url_and_waits_for_the_connection(
    tmp_path, capsys, monkeypatch
):
    """MC-55: ``managed connect`` waits for the registrar's discovery, makes the attempt and
    prints its URL on standard error alone, which holds its state (review L4); ``--wait``
    waits for the connection, an admin confirming it in the app; ``disconnect`` says it
    revokes nothing."""
    from urllib.parse import parse_qs, urlsplit

    from sandbox_science.contracts.oauth import Discovered, Exchanged, Registration
    from sandbox_science.orchestrator.managed import Actor, Server, connections

    records = _records(tmp_path)
    key = sealing.generate("host-0123456789abcdef")
    record_key(tmp_path, sealing.public(key))
    records.add(
        Actor(way="cli", name="andy"),
        "server",
        "notes",
        Server(url="https://mcp.example.test/mcp", auth="oauth"),
    )
    status, _, err = _run(capsys, tmp_path, "connect", "notes", "--timeout", "1")
    assert status == 1
    assert "the workspace has recorded no callback" in err
    connections.record_callback(tmp_path, "http://127.0.0.1:8200")
    status, _, err = _run(capsys, tmp_path, "connect", "notes", "--timeout", "0.5")
    assert (status, "still discovering" in err) == (1, True)
    (job,) = connections.jobs(records).discover
    assert server_of(job.redirect_uri) == "notes"
    assert origin_of(job.redirect_uri) == "http://127.0.0.1:8200"
    registration = Registration(
        issuer="https://auth.example.test",
        authorization_endpoint="https://auth.example.test/authorize",
        token_endpoint="https://auth.example.test/token",
        resource="https://mcp.example.test/mcp",
        auth_method="none",
        client_id="client-1",
        redirect_uri=job.redirect_uri,
    )
    connections.report(
        records,
        "notes",
        Discovered(write=job.write, outcome="registered", registration=registration),
    )
    revision = connections.connection(records, "notes").revision
    status, made, err = _run(capsys, tmp_path, "connect", "notes", "--expected", str(revision))
    assert status == 0
    assert "authorization_url" not in made  # machine-readable output holds no state
    assert "share it with no one" in err
    assert "https://auth.example.test/authorize?" in err
    assert made["connection"]["step"] == "signing_in"
    started: list[str] = []
    real = connections.connect

    def recording(*args: Any, **kwargs: Any) -> Any:
        found = real(*args, **kwargs)
        started.append(found.url or "")
        return found

    def signed_in(_: float) -> None:
        # The admin signs in meanwhile and confirms the attempt the CLI began; the
        # registrar exchanges.
        state = parse_qs(urlsplit(started[-1]).query)["state"][0]
        admin = Actor(way="app", name="carol", admin=True)
        if connections.connection(records, "notes").connection.step == "signing_in":
            connections.callback(
                records, admin, state, server="notes", code="test-secret-code-cli", claim=True
            )
            (exchange,) = connections.jobs(records).exchange
            said = Exchanged(
                attempt=exchange.attempt, outcome="connected", scopes=("a",),
                refresh=_grant(key, exchange.registration),
            )  # fmt: skip
            connections.report(records, "notes", said)

    monkeypatch.setattr(connections, "connect", recording)
    monkeypatch.setattr("time.sleep", signed_in)
    monkeypatch.setattr(cli_managed, "_line", lambda timeout: signed_in(timeout))
    revision = connections.connection(records, "notes").revision
    status, made, err = _run(
        capsys, tmp_path, "connect", "notes", "--expected", str(revision), "--wait"
    )
    assert status == 0
    assert made["connection"]["state"] == "connected"
    assert made["connection"]["connected_by"] == "carol"
    status, made, err = _run(
        capsys, tmp_path, "disconnect", "notes", "--expected", str(made["revision"])
    )
    assert status == 0
    assert "no revocation" in err
    assert "account's own settings" in err
    assert made["connection"]["step"] == "disconnecting"
    status, shown, _ = _run(capsys, tmp_path, "connection", "notes")
    assert shown["connection"]["state"] == "awaiting_connection"


def test_connect_wait_takes_the_address_the_browser_was_sent_back_to(tmp_path, capsys, monkeypatch):
    """Review L4: with no admin group, the app takes no callback; the operator pastes the
    address the callback page shows into ``managed connect --wait``, which completes the
    attempt from the CLI. An address of another server's callback is refused, said, and
    waited past."""
    from urllib.parse import parse_qs, urlsplit

    from sandbox_science.contracts.oauth import Discovered, Exchanged, Registration
    from sandbox_science.orchestrator.managed import Actor, Server, connections

    records = _records(tmp_path)
    key = sealing.generate("host-0123456789abcdef")
    record_key(tmp_path, sealing.public(key))
    records.add(
        Actor(way="cli", name="andy"),
        "server",
        "notes",
        Server(url="https://mcp.example.test/mcp", auth="oauth"),
    )
    connections.record_callback(tmp_path, "http://127.0.0.1:8200")
    _run(capsys, tmp_path, "connect", "notes", "--timeout", "0.1")
    (job,) = connections.jobs(records).discover
    registration = Registration(
        issuer="https://auth.example.test",
        authorization_endpoint="https://auth.example.test/authorize",
        token_endpoint="https://auth.example.test/token",
        resource="https://mcp.example.test/mcp",
        auth_method="none",
        client_id="client-1",
        redirect_uri=job.redirect_uri,
    )
    connections.report(
        records,
        "notes",
        Discovered(write=job.write, outcome="registered", registration=registration),
    )
    started: list[str] = []
    real = connections.connect

    def recording(*args: Any, **kwargs: Any) -> Any:
        found = real(*args, **kwargs)
        started.append(found.url or "")
        return found

    pasted: list[str] = []

    def line(_: float) -> str | None:
        # The operator pastes another server's address, then the right one; the registrar
        # exchanges once the CLI took it.
        step = connections.connection(records, "notes").connection.step
        if step == "exchanging":
            (exchange,) = connections.jobs(records).exchange
            said = Exchanged(
                attempt=exchange.attempt, outcome="connected", scopes=("a",),
                refresh=_grant(key, exchange.registration),
            )  # fmt: skip
            connections.report(records, "notes", said)
            return None
        state = parse_qs(urlsplit(started[-1]).query)["state"][0]
        answer = f"?code=test-secret-code-pasted&state={state}"
        address = (
            f"http://127.0.0.1:8200/oauth/callback/other/{'s' * 22}{answer}\n"
            if not pasted
            else f"{job.redirect_uri}{answer}\n"
        )
        pasted.append(address)
        return address

    monkeypatch.setattr(connections, "connect", recording)
    monkeypatch.setattr(cli_managed, "_line", line)
    revision = connections.connection(records, "notes").revision
    status, made, err = _run(
        capsys, tmp_path, "connect", "notes", "--expected", str(revision), "--wait"
    )
    assert status == 0
    assert made["connection"]["state"] == "connected"
    assert made["connection"]["connected_by"].startswith("cli:")
    assert "not an address of server notes's callback" in err
    assert "test-secret-code-pasted" not in err
    events = [e for e in records.events(name="notes") if e.operation == "callback"]
    assert events[0].actor.way == "cli"
