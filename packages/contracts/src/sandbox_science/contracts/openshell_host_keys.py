# SPDX-License-Identifier: MIT
"""The SSH host-key pins OpenShell's CLI keeps for the sandboxes it reaches.

Since OpenShell 0.1.11 the CLI checks a sandbox's SSH host key on every SSH connection it
makes or configures: ``sandbox upload`` and the ``ProxyCommand`` of ``sandbox ssh-config``
among them (``sandbox exec`` without a terminal runs over the gateway's gRPC, and makes
none). The fingerprint the gateway publishes is the authority. Beside the gateway's profile
the CLI caches the key it admitted, one file a sandbox, where its ``ssh`` reads it::

    <XDG_CONFIG_HOME, or ~/.config>/openshell/known_hosts/<gateway>/openshell-<sandbox>.<workspace>

So whatever runs the CLI needs that directory writable (``PINS`` under its config home), and
OpenShell never removes a file from it: every sandbox name the CLI ever reached leaves one.
The worker and the runtime manager name each sandbox anew, so each drops a sandbox's pins
once it has deleted the sandbox (``forget``). A pin is only a cache: the next connection to
a sandbox without one asks the gateway and writes it again, so dropping one too many costs
nothing.
"""

from __future__ import annotations

import contextlib
import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Final

PINS: Final = "openshell/known_hosts"
"""Where the CLI keeps its pins, under its config home."""

_NAME: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
"""A sandbox name as the platform makes them: one path component, without a dot, which
separates the name from the workspace in a pin's file name."""


def config_home(environment: Mapping[str, str]) -> Path | None:
    """The CLI's config home under ``environment``, as OpenShell resolves it: a non-empty
    ``XDG_CONFIG_HOME``, else ``.config`` under ``HOME``; None when neither is set."""
    if given := environment.get("XDG_CONFIG_HOME"):
        return Path(given)
    if home := environment.get("HOME"):
        return Path(home) / ".config"
    return None


def forget(environment: Mapping[str, str], sandbox: str) -> int:
    """Remove the pins the CLI run with ``environment`` kept for ``sandbox``, under every
    gateway and workspace, and return how many went.

    Only regular files directly inside a directory of the pins' directory are removed,
    and neither that directory nor one in it is taken through a link. Nothing is raised: a
    pin left behind is a few bytes, and one that cannot be read is OpenShell's to report at
    the next connection.
    """
    home = config_home(environment)
    if home is None or _NAME.fullmatch(sandbox) is None:
        return 0
    prefix = f"openshell-{sandbox}."
    removed = 0
    with contextlib.suppress(OSError):
        if not stat.S_ISDIR(os.lstat(home / PINS).st_mode):
            return 0
    with contextlib.suppress(OSError), os.scandir(home / PINS) as gateways:
        for gateway in gateways:
            with contextlib.suppress(OSError):
                if not gateway.is_dir(follow_symlinks=False):
                    continue
                with os.scandir(gateway.path) as pins:
                    for pin in pins:
                        with contextlib.suppress(OSError):
                            if pin.name.startswith(prefix) and pin.is_file(follow_symlinks=False):
                                os.unlink(pin.path)
                                removed += 1
    return removed
