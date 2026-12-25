# SPDX-License-Identifier: MIT
"""The OpenShell releases Sandbox Science is built and tested against, one for each kind of
deployment.

``OPENSHELL_VERSION`` is the cluster's, and ``OPENSHELL_VM_VERSION`` that of a machine whose
sandboxes are OpenShell's microVMs. Within one deployment the gateway, the CLI, the
supervisor and the driver are versioned together. The policy compiler, the worker's CLI
calls, the middleware and the launcher serve both.

Everything that names a release imports or reads its constant: the launcher's ``up`` and the
runtime manager each refuse another CLI at start, the trusted images' check compares
``openshell --version`` with the cluster's, and the babbage and Mac scripts read this file
(``scripts/personal_up.sh`` with ``sed``, ``scripts/mac_local.py`` with a regular
expression, since neither can import the package). Documentation names the releases in
prose, and ``packages/contracts/tests/test_openshell_version.py`` fails when a version
literal appears in code instead, or when a page that states the required release (an
install directory, an installer line, "requires v...") names another one than its
deployment's.

To move the cluster to another release, change ``OPENSHELL_VERSION`` here, then
``OPENSHELL_VERSION`` in ``images/Containerfile``, and the checksums and protobuf contracts
the tests name. To move the machines, change ``OPENSHELL_VM_VERSION`` here, then the
installer digest in ``scripts/mac_local.py``. The agreement tests list what is left.
"""

from __future__ import annotations

import re
from typing import Final

OPENSHELL_VERSION: Final = "0.1.14"
"""The cluster's: its gateway, chart and supervisors, and the CLI in the trusted images."""
OPENSHELL_VERSION_OUTPUT: Final = f"openshell {OPENSHELL_VERSION}"
"""What ``openshell --version`` prints in the trusted images."""

OPENSHELL_VM_VERSION: Final = "0.1.12"
"""That of babbage, a Mac and the labs: the last release with a VM driver. OpenShell moved
the driver to a project of its own, which had published no stable release by 2026-12-25."""


def pinned_version(output: str, release: str) -> bool:
    """Whether a ``--version`` output names ``release``: for 0.1.12, ``openshell 0.1.12`` or
    ``openshell-gateway v0.1.12``, not ``0.1.120`` or a prerelease of it."""
    return re.search(rf"(?<![\w.])v?{re.escape(release)}(?![\w.+-])", output) is not None
