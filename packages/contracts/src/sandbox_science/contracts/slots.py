# SPDX-License-Identifier: MIT
"""Scarce slots: the reservations that admit a bounded number of transfers or captures at
once, and how long one may be held before retrying cannot help (docs/ARTIFACTS.md, "Held
reservations")."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Final, Literal

SlotKind = Literal["artifact_transfer", "upload_transfer", "capture_lease"]

HELD_SECONDS: Final = 600
"""A reservation held longer than this outlives any transfer or capture deadline: its
owner is gone or stuck, and retrying will not help until it is released."""


def since(at: datetime) -> str:
    """When a reservation was made, as a refusal or a report names it."""
    return at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
