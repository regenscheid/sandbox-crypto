# SPDX-License-Identifier: MIT
"""How the operator's ways take a credential (docs/specs/managed-connectors-and-skills.md,
MC-9): never as a command-line argument, but from a file of ``KEY=VALUE`` lines that is
the operator's own and private, or from named environment variables. The values are then
sealed in the operator's process to the registrar's public key before anything leaves it
(MC-19), which is lane M3's: until then ``seal`` refuses, and nothing is stored.
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Final, NoReturn

from sandbox_science.orchestrator.control import ControlError
from sandbox_science.orchestrator.control.errors import INVALID_REQUEST, UNAVAILABLE

MAX_BYTES: Final = 65536
_VARIABLE: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")


def from_file(path: Path, keys: Collection[str]) -> dict[str, str]:
    """``keys``' values from the file, once it is shown to be a regular file of this
    user's that no one else may read, as the launcher reads the owner's provider file."""
    try:
        # Without waiting: a FIFO's open would block until a writer came.
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NOCTTY | os.O_NONBLOCK
        descriptor = os.open(path, flags)
    except OSError as error:
        raise ControlError(INVALID_REQUEST, f"cannot open {path}: {error.strerror}") from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ControlError(INVALID_REQUEST, f"{path} is not a regular file with one link")
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            mode = stat.S_IMODE(info.st_mode)
            raise ControlError(INVALID_REQUEST, f"{path} must be yours and mode 600, not {mode:o}")
        raw = os.read(descriptor, MAX_BYTES + 1)
    finally:
        os.close(descriptor)
    if len(raw) > MAX_BYTES:
        raise ControlError(INVALID_REQUEST, f"{path} is over {MAX_BYTES} bytes")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ControlError(INVALID_REQUEST, f"{path} is not UTF-8 text") from None
    found: dict[str, str] = {}
    for number, line in enumerate(text.split("\n"), 1):
        text = line.removesuffix("\r").strip()
        if not text or text.startswith("#"):
            continue
        key, equals, value = text.removeprefix("export ").partition("=")
        key, value = key.strip(), value.strip()
        if not equals or _VARIABLE.fullmatch(key) is None:
            raise ControlError(INVALID_REQUEST, f"{path}, line {number}: not KEY=VALUE")
        if len(value) > 1 and value[0] in "'\"" and value[-1] == value[0]:
            value = value[1:-1]
        if key in keys:
            if key in found:
                raise ControlError(INVALID_REQUEST, f"{path}: {key} is set twice")
            found[key] = value
    return _complete(found, keys, str(path))


def from_environment(
    names: Mapping[str, str], keys: Collection[str], environ: Mapping[str, str] = os.environ
) -> dict[str, str]:
    """``keys``' values from the environment variables ``names`` gives each."""
    for key, variable in names.items():
        if _VARIABLE.fullmatch(variable) is None:
            raise ControlError(INVALID_REQUEST, f"{key}: {variable!r} is not a variable's name")
    return _complete(
        {key: environ.get(variable, "") for key, variable in names.items()}, keys, "the environment"
    )


def seal(server: str, values: Mapping[str, str]) -> NoReturn:
    """Seal ``values`` for ``server`` to the registrar's public key (MC-19). Not built:
    the key pair and the registrar are lane M3's, so this refuses and nothing is stored."""
    raise ControlError(
        UNAVAILABLE,
        f"the credential of {server} is sealed to the registrar's public key, which this version "
        "does not have yet: nothing was stored. Until then the operator registers the "
        "provider, and the server's credential is external",
    )


def _complete(found: dict[str, str], keys: Collection[str], where: str) -> dict[str, str]:
    missing = sorted(key for key in keys if not found.get(key))
    if missing or set(found) != set(keys):
        raise ControlError(INVALID_REQUEST, f"{where} gives no {', '.join(missing) or 'such keys'}")
    if not all(value.isprintable() for value in found.values()):
        raise ControlError(INVALID_REQUEST, f"a value in {where} has a control character")
    return found
