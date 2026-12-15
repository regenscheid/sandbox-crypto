# SPDX-License-Identifier: MIT
"""Managed connectors and skills (docs/specs/managed-connectors-and-skills.md): the
servers, credentials, connector projects, assignments and skill sources that the web app,
the operator's CLI and a declarative file add, as records in the control store, written
only through these operations. Nothing reads them to serve a run yet: the owners still
take the deployment's configuration (lane M2)."""

from .records import (
    INTERACTIVE,
    Actor,
    Assignment,
    Behind,
    Credential,
    Event,
    Project,
    Record,
    Server,
    Source,
)
from .store import ManagedRecords

__all__ = [
    "INTERACTIVE",
    "Actor",
    "Assignment",
    "Behind",
    "Credential",
    "Event",
    "ManagedRecords",
    "Project",
    "Record",
    "Server",
    "Source",
]
