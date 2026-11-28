# SPDX-License-Identifier: MIT
"""Scarce slots: the reservations that admit a bounded number of transfers or captures at
once, and the log record that reports how long the oldest is held (docs/ARTIFACTS.md,
"Held reservations"; docs/KUBERNETES-BUNDLE.md, "Alert rules").

Each service that holds them logs ``event: scarce_slot_held`` every ``REPORT_SECONDS``
while it holds any, one record per kind: ``kind``, ``held`` (how many), ``orphaned`` (of
them, those whose owner gave them up after a failure), ``oldest_seconds`` and ``oldest``
(the oldest one's identity). The bundle's alert fires on a reservation older than
``HELD_SECONDS``.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Final, Literal

SlotKind = Literal["artifact_transfer", "upload_transfer", "capture_lease"]

SLOT_EVENT: Final = "scarce_slot_held"
"""The event of the records that report the reservations a service holds."""
HELD_SECONDS: Final = 600
"""A reservation held longer than this outlives any transfer or capture deadline: its
owner is gone or stuck, retrying will not help until it is released, and the alert fires."""
REPORT_SECONDS: Final = 60.0
"""Seconds between a service's records of the reservations it holds."""


def since(at: datetime) -> str:
    """When a reservation was made, as a refusal or a report names it."""
    return at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def held_record(
    kind: SlotKind, held: Sequence[tuple[str, str, bool]], now: datetime
) -> dict[str, str | int] | None:
    """The fields of one ``SLOT_EVENT`` record of ``kind``'s reservations, ``held``
    each as its identity, when it was made (ISO text; one unknown or unreadable is
    reported as held for twice ``HELD_SECONDS``, past the bound) and whether it is
    orphaned; ``None`` when there are none."""
    if not held:
        return None

    def age(made: str) -> float:
        try:
            return max(0.0, (now - datetime.fromisoformat(made)).total_seconds())
        except ValueError:
            return 2.0 * HELD_SECONDS

    ages = [(age(made), identity) for identity, made, _ in held]
    oldest, identity = max(ages)
    return {
        "kind": kind,
        "held": len(held),
        "orphaned": sum(orphaned for _, _, orphaned in held),
        "oldest_seconds": round(oldest),
        "oldest": identity,
    }
