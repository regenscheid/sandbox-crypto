# SPDX-License-Identifier: MIT
"""Scarce slots: the reservations that admit a bounded number of transfers or captures at
once, and the log record that reports how long the oldest is held (docs/ARTIFACTS.md,
"Held reservations"; docs/KUBERNETES-BUNDLE.md, "Alert rules").

Each service that holds them logs ``event: scarce_slot_held`` every ``REPORT_SECONDS``
while it holds any, one record per kind: ``kind``, ``held`` (how many take a slot),
``stale`` (of them, those whose holder is gone or unknown, which will not free by
themselves), ``orphaned`` (those whose owner gave them up after a failure: they hold
bytes, not a slot), ``oldest_seconds`` and ``oldest``, the age and identity of the
oldest stale one (0 and empty when none is), and ``oldest_live_seconds`` and
``oldest_live``, those of the oldest one whose holder still lives. The bundle's alerts
fire on a stale one older than ``HELD_SECONDS`` and on a live one older than
``LIVE_HELD_SECONDS``, which its transfer's deadline should have ended; orphans are
reported, not alerted on.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Final, Literal, NamedTuple

SlotKind = Literal["artifact_transfer", "upload_transfer", "capture_lease"]

SLOT_EVENT: Final = "scarce_slot_held"
"""The event of the records that report the reservations a service holds."""
HELD_SECONDS: Final = 600
"""How long a reservation whose holder's liveness is unknown (an upload's, a capture's,
or a publication's made with no run holding its session's lease) may be held before it
is taken as stale: longer than an upload request or a capture may take. A stale one's
refusal says retrying will not help until it is released, and the alert fires on one
held longer than this."""
LIVE_HELD_SECONDS: Final = 7200
"""How long a reservation whose holder still lives may be held before the alert says its
run may be hung: longer than a transfer's deadline (30 minutes by default), so only a
write the kernel never finishes, or a stuck run, holds one so long. The operator's way out
is to restart control, after which the reservation is stale and can be released."""
REPORT_SECONDS: Final = 60.0
"""Seconds between a service's records of the reservations it holds."""


def since(at: datetime) -> str:
    """When a reservation was made, as a refusal or a report names it."""
    return at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


class Held(NamedTuple):
    """One reservation as a report counts it."""

    identity: str
    made: str
    """When it was made, ISO text; one unknown or unreadable counts as made twice
    ``HELD_SECONDS`` ago, past the bound."""
    stale: bool
    """Its holder is gone, or unknown and it is older than ``HELD_SECONDS``."""
    orphaned: bool = False
    """Its owner gave it up: it holds bytes, not a slot."""


def held_record(
    kind: SlotKind, reservations: Sequence[Held], now: datetime
) -> dict[str, str | int] | None:
    """The fields of one ``SLOT_EVENT`` record of ``kind``'s reservations; ``None`` when
    there are none."""
    if not reservations:
        return None

    def age(made: str) -> float:
        try:
            return max(0.0, (now - datetime.fromisoformat(made)).total_seconds())
        except ValueError:
            return 2.0 * HELD_SECONDS

    slots = [held for held in reservations if not held.orphaned]
    stale = [(age(held.made), held.identity) for held in slots if held.stale]
    live = [(age(held.made), held.identity) for held in slots if not held.stale]
    oldest, identity = max(stale) if stale else (0.0, "")
    oldest_live, live_identity = max(live) if live else (0.0, "")
    return {
        "kind": kind,
        "held": len(slots),
        "stale": len(stale),
        "orphaned": len(reservations) - len(slots),
        "oldest_seconds": round(oldest),
        "oldest": identity,
        "oldest_live_seconds": round(oldest_live),
        "oldest_live": live_identity,
    }
