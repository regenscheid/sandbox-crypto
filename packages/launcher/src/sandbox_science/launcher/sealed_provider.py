# SPDX-License-Identifier: MIT
"""The registrar's process for one sealed credential (docs/specs/managed-connectors-and-
skills.md, MC-19 to MC-22, MC-24): it opens the envelope and puts the values into the
server's OpenShell provider, as ``access_provider`` does with the owner's file.

    python -I -m sandbox_science.launcher.sealed_provider --key KEY_FILE \\
        --openshell /absolute/path/to/openshell [--attachable PROVIDER ...] < credential.json

Its standard input is one ``PendingCredential`` as control gave it to the registrar. It:

1. refuses to run with a variable the tests' stand-ins record calls with (``FAKE_*``), or
   one that loads code (``LD_*``), writes no core file and cannot be traced
   (``access_provider.harden``), and refuses an OpenShell CLI that is not the user's or
   root's own, outside every git checkout (``access_provider.check_cli``);
2. refuses a provider that is neither the server's own, ``ss-mcp-<server>``, nor one the
   owner's configuration lets it attach (``--attachable``): control cannot have it write
   another provider;
3. lists the gateway's providers, and waits, opening nothing, while the gateway does not
   answer, or while an adopted provider, the operator's (MC-50), does not exist: it
   updates one, never makes one; and refuses ``ss-mcp-<server>`` when it exists with
   another profile than this shape's, or one the listing does not name;
4. reads the registrar's key file, a regular file of the user's own that no one else may
   read (``read_key``; in Kubernetes a copy, mode 600, in a volume mounted read-only),
   and on a host checks it against the public half beside it, which control was given
   (``public_file``);
5. opens the envelope for the key's deployment and the job's server, write, provider,
   headers and scheme (``sealing.unseal``): moved to another server, offered as another
   write, or for another provider or other headers, it does not open;
6. refuses a provider key that names a variable of its own environment or one that
   changes how a program runs (``refused_key``), since each value reaches the provider's
   command as a variable of that name;
7. tells the registrar it opened the envelope (``OPENED`` on its standard output) and
   waits for its answer (``go`` on its standard input), so that the registrar remembers
   the write, and when it was sealed, which only an envelope that opened vouches for,
   before any command gets its values; any other answer ends it, ``WAIT``;
8. creates ``ss-mcp-<server>`` from a profile it generates for the server (``profile``:
   each key ``auth_style: header`` with its header, or ``bearer`` in ``Authorization``; no
   endpoints, D57), imported after ``lint`` when the gateway lacks it; or updates the
   provider that exists with ``--wait``. One that fails may have taken all the same (an
   update whose wait times out on one stuck sandbox): the gateway's listing tells, by the
   provider made or its revision moved;
9. prints what it did and the provider's revision, as JSON: unknown, with a warning, when
   the listing after a create or update that took does not answer.

It exits ``REFUSED`` when the credential itself cannot be applied (``RefusedError``: steps
2, 5 and 6, a provider that exists for another shape, a key named by two headers), which
the registrar reports ``failed``; ``TRIED`` when the command that got the values failed and
did not take, which the registrar tries a few times; and ``WAIT`` for anything else, such
as a gateway that does not answer or a key file the operator must mend, which leaves the
credential pending.

The values reach one child only, ``openshell provider create`` or ``update``, through that
child's environment, as ``access_provider.register`` gives them; nothing that child says
is kept or shown. They are never in an argument, an error or anything this process prints.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Final, cast

import yaml

from sandbox_science.contracts.managed_connectors import reserved_key
from sandbox_science.contracts.sealing import (
    PendingCredential,
    RegistrarKey,
    SealingError,
    SealingKey,
    public,
    unseal,
)

from .access_provider import (
    OpenShell,
    RegistrationError,
    check_cli,
    check_environment,
    harden,
    has_profile,
    provider_names,
)

_STDIN_BYTES: Final = 256 * 1024
REFUSED: Final = 1
"""The exit status of a credential that cannot be applied: ``failed`` until set again."""
WAIT: Final = 3
"""The exit status of trouble that is not the credential's, met before any command got its
values: it stays pending."""
TRIED: Final = 4
"""The exit status of a ``provider create`` or ``update`` that got the values and failed,
and did not take as far as the gateway's listing tells: the registrar tries it again a few
times, then fails it, since each try puts the values in a command's environment and an
update closes every attached sandbox's connections (CS-31)."""
COMMANDS: Final = 7
"""The OpenShell commands one credential takes at most, each within its own bound: the
listing, the profiles', the lint, the import, the create or update, and two listings."""
_KEY_BYTES: Final = 16 * 1024
OPENED: Final = "opened"
"""The line it writes once the envelope opened, before any command gets its values."""


class TriedError(RegistrationError):
    """The command that got the values failed, and nothing shows it took."""


class RefusedError(RegistrationError):
    """The credential itself cannot be applied: it is ``failed`` until set again."""


def provider_type(job: PendingCredential) -> str:
    """The generated profile's ID: the server and its credential's shape, so that another
    shape is another profile, which an existing provider of the old one does not take."""
    # The scheme is the connector's to send, not the profile's: a new one keeps the profile.
    shape = json.dumps({"server": job.server, "headers": job.headers}, sort_keys=True)
    return "ss-mcp-" + hashlib.sha256(shape.encode()).hexdigest()[:24]


def profile(job: PendingCredential) -> dict[str, object]:
    """The provider profile generated for ``job``'s server (MC-20, MC-24): each provider key
    a credential placed in its header, with no endpoint, the connectors' compiled policy
    binding it to the server's host (D57)."""
    by_key: dict[str, str] = {}
    for header, key in sorted(job.headers.items()):
        if by_key.setdefault(key, header) != header:
            raise RefusedError(f"{key} is named by two headers: one header a key")
    credentials: list[dict[str, object]] = []
    for key, header in sorted(by_key.items()):
        # OpenShell takes Bearer, token and Basic in Authorization (profiles, "auth_style").
        authorization = header.lower() == "authorization"
        credentials.append(
            {
                "name": key.lower(),
                "description": f"{header} of the managed MCP server {job.server}",
                "env_vars": [key],
                "required": True,
                "auth_style": "bearer" if authorization else "header",
                "header_name": header.lower(),
            }
        )
    return {
        "id": provider_type(job),
        "display_name": f"{job.server} (managed MCP server)",
        "description": "A managed MCP server's credential, bound to its host by the "
        "connectors' compiled policy",
        "category": "other",
        "credentials": credentials,
    }


def public_file(path: Path) -> Path:
    """Where the public half of the registrar's key at ``path`` is kept beside it on a
    host, as the launcher gave it to control (``registrar.make_key``)."""
    return path.with_name(path.stem + ".public.json")


def matched(path: Path, key: RegistrarKey) -> None:
    """``key``, the registrar's key at ``path``, checked against the public half beside it,
    if there is one (a host's): control was given that half, so an envelope is sealed to it,
    and a private half of another pair would open none."""
    beside = public_file(path)
    try:
        raw = beside.read_bytes()
    except FileNotFoundError:
        return  # Kubernetes: the public half is in control's settings alone
    except OSError as exc:
        raise RegistrationError(f"cannot read the registrar's public key {beside}: {exc}") from None
    try:
        given = SealingKey.model_validate_json(raw)
    except ValueError:  # a ValidationError is one
        raise RegistrationError(f"{beside} is not the registrar's public key") from None
    if given != public(key):
        raise RegistrationError(
            f"the registrar's public key {beside} is not the public half of its key {path}: "
            "control was given another key than the one that opens envelopes; put back the "
            f"pair's own files, or remove {path.parent} to make a new pair and set the "
            "credentials again"
        )


def read_key(path: Path) -> RegistrarKey:
    """The registrar's key: a regular file, not a link, with one link, the user's own, that
    its group and others may not read. Its directory is not checked as the owner's file's
    is: in Kubernetes it is the root of a volume the kubelet makes, mounted read-only."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOCTTY
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise RegistrationError(f"cannot open the registrar's key {path}: {exc.strerror}") from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise RegistrationError(f"the registrar's key {path} is not a regular file")
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RegistrationError(f"the registrar's key {path} must be this user's, mode 600")
        raw = os.read(descriptor, _KEY_BYTES + 1)
    finally:
        os.close(descriptor)
    try:
        if len(raw) > _KEY_BYTES:
            raise ValueError("too large")
        return RegistrarKey.model_validate_json(raw)
    except ValueError:  # a ValidationError is one
        raise RegistrationError("the registrar's key file is not a registrar key") from None


def refused_key(key: str, environment: Mapping[str, str]) -> bool:
    """A key the values may not reach a command under: one that names a variable that
    changes how a program runs (``reserved_key``, which the records refuse too) or one of
    this process's own environment."""
    return key in environment or reserved_key(key)


def revision_of(listing: object, provider: str) -> str | None:
    """The provider's revision as ``provider list -o json`` names it, if it names one."""
    found = cast(dict[str, object], listing) if isinstance(listing, dict) else {}
    items = found.get("providers")
    for item in cast(list[object], items) if isinstance(items, list) else []:
        entry = cast(dict[str, object], item) if isinstance(item, dict) else {}
        if entry.get("name") != provider:
            continue
        metadata = entry.get("metadata")
        places = [entry, cast(dict[str, object], metadata) if isinstance(metadata, dict) else {}]
        for place in places:
            for key in ("revision", "resource_version", "generation", "version"):
                value = place.get(key)
                text = str(value) if isinstance(value, str | int) else ""
                if (
                    0 < len(text) <= 128
                    and text.isascii()
                    and text.isprintable()
                    and " " not in text
                ):
                    return text
    return None


def type_of(listing: object, provider: str) -> str | None:
    found = cast(dict[str, object], listing) if isinstance(listing, dict) else {}
    items = found.get("providers")
    for item in cast(list[object], items) if isinstance(items, list) else []:
        entry = cast(dict[str, object], item) if isinstance(item, dict) else {}
        if entry.get("name") == provider and isinstance(entry.get("type"), str):
            return str(entry["type"])
    return None


def register(
    job: PendingCredential,
    key_file: Path,
    *,
    cli: str,
    attachable: Sequence[str],
    consent: Callable[[], None] = lambda: None,
) -> dict[str, object]:
    """Put ``job``'s values into its provider; what was done. Nothing is opened while the
    gateway does not answer, or for a provider the operator has not registered."""
    environment = dict(os.environ)
    check_environment(environment)
    openshell = OpenShell(check_cli(cli))
    own = job.provider == f"ss-mcp-{job.server}"
    if not own and job.provider not in attachable:
        raise RefusedError(
            f"the provider {job.provider} is neither ss-mcp-{job.server} nor one the "
            "owner's configuration lets it attach"
        )
    listing = openshell.json("provider", "list")
    exists = job.provider in provider_names(listing)
    if not own and not exists:
        # An adopted provider is the operator's (MC-50): the registrar updates it, never
        # makes it.
        raise RegistrationError(
            f"the operator's provider {job.provider} does not exist: the operator registers "
            "it, and its credential waits until then"
        )
    held, wanted = type_of(listing, job.provider), provider_type(job)
    if own and exists and held is None:
        # Which profile it has, the listing does not say: it may be one the operator made
        # by hand under this name, which the registrar writes no value into.
        raise RefusedError(
            f"the gateway's listing names no profile for the provider {job.provider}: the "
            "registrar updates only one it knows it made"
        )
    if own and exists and held != wanted:
        raise RefusedError(
            f"the provider {job.provider} exists for other headers: withdraw the credential, "
            "wait for its provider's deletion, then set it again"
        )
    key = read_key(key_file)
    matched(key_file, key)
    try:
        values = unseal(key, job.envelope, job.bound(key.deployment))
    except SealingError as error:
        raise RefusedError(f"the envelope cannot be opened: {error}") from None
    if refused := sorted(name for name in values if refused_key(name, environment)):
        raise RefusedError(
            f"{', '.join(refused)} cannot be a provider key: it names a variable that changes "
            "how a program runs, or one of the registrar's own environment"
        )
    credentials = [option for name in sorted(values) for option in ("--credential", name)]
    before = revision_of(listing, job.provider)
    if exists:
        command = ["provider", "update", job.provider, *credentials, "--wait"]
        action = "updated"
    else:
        generated = profile(job)
        if not has_profile(openshell.json("provider", "profile", "list"), str(generated["id"])):
            with tempfile.TemporaryDirectory(prefix="ss-profile-") as folder:
                path = Path(folder) / f"{generated['id']}.yaml"
                path.write_text(yaml.safe_dump(generated, sort_keys=False), encoding="utf-8")
                openshell.checked("provider", "profile", "lint", "-f", str(path))
                openshell.checked("provider", "profile", "import", "-f", str(path))
        command = ["provider", "create", "--name", job.provider, "--type", wanted, *credentials]
        action = "created"
    warning = None
    consent()  # the registrar remembers the write first, or nothing gets the values
    try:
        openshell.registered(command, values)
    except RegistrationError as error:
        # It may have taken all the same, as an update --wait that times out on one stuck
        # sandbox has: the gateway's listing tells. A listing that does not answer tells
        # nothing, and the values went to a command: a try all the same.
        try:
            after = openshell.json("provider", "list")
        except RegistrationError:
            raise TriedError(f"{error}; the listing after it did not answer") from None
        took = (
            job.provider in provider_names(after)
            if action == "created"
            else None not in (before, revision_of(after, job.provider))
            and revision_of(after, job.provider) != before
        )
        if not took:
            raise TriedError(str(error)) from None
        warning = f"it took, though: {error}"
    try:
        revision = revision_of(openshell.json("provider", "list"), job.provider)
    except RegistrationError as error:
        # Done all the same: a listing that does not answer now must not have it done again.
        revision = None
        unknown = f"its revision is not known: {error}"
        warning = f"{warning}; {unknown}" if warning else unknown
    return {"action": action, "provider": job.provider, "revision": revision, "warning": warning}


def _consent() -> None:
    """The registrar's leave to give the values to a command, once the envelope opened: it
    answers ``go`` once it has remembered the write."""
    sys.stdout.write(f"{OPENED}\n")
    sys.stdout.flush()
    if sys.stdin.buffer.readline(16).strip() != b"go":
        raise RegistrationError("the registrar could not remember the write: nothing applied")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -I -m sandbox_science.launcher.sealed_provider",
        description="Open one sealed credential and put it into its OpenShell provider.",
    )
    parser.add_argument("--key", type=Path, required=True, help="the registrar's key file")
    parser.add_argument("--openshell", required=True, help="the OpenShell CLI's absolute path")
    parser.add_argument("--attachable", action="append", default=[], metavar="PROVIDER")
    args = parser.parse_args(argv)
    try:
        harden()
        raw = sys.stdin.buffer.readline(_STDIN_BYTES + 1)
        if len(raw) > _STDIN_BYTES:
            raise RegistrationError("the credential is over its byte bound")
        try:
            job = PendingCredential.model_validate_json(raw)
        except ValueError:
            raise RefusedError("the credential is not one control gives") from None
        done = register(
            job, args.key, cli=args.openshell, attachable=args.attachable, consent=_consent
        )
    except RefusedError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return REFUSED
    except TriedError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return TRIED
    except RegistrationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return WAIT
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"error: {type(exc).__name__} while registering the provider", file=sys.stderr)
        return WAIT
    print(json.dumps(done))
    return 0


if __name__ == "__main__":
    sys.exit(main())
