# SPDX-License-Identifier: MIT
"""Looks that fail and are tried again (run-service spec RS-3a, RS-3b).

The run service looks at its sessions every second; in the confined deployment the
runtime's polls of control are those looks. Either way a look that fails is tried again
after 1 s, the wait doubling up to 60 s, and only once looks have failed for 600 s in a
row does the looking end. ``Looks`` counts the failures in a row and says how long to
wait before the next; its caller logs them and decides what an end means.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Final

from pydantic import JsonValue

from sandbox_science.contracts import Clock

from .control.errors import store_trouble

LOOK_RETRY: Final = 1.0
"""Seconds before a look that failed is tried again; the wait doubles with each failure in
a row, up to ``LOOK_RETRY_MAX``."""
LOOK_RETRY_MAX: Final = 60.0
"""The longest wait between two looks that fail."""
LOOK_FAILING_MAX: Final = 600.0
"""Seconds of looks failing in a row after which the looking ends. A store's stalls (a
backup, a large archive append, a slow disk) last minutes, and one look waits up to the
store's own 10 s for each change it makes, so a count of failures says little of how long
the store has been out: the bound is a time."""


@dataclass
class Failing:
    """Looks failing in a row."""

    since: datetime
    """When the first of them failed, by the wall clock."""
    began: float
    """The same moment by the monotonic clock, which the bound is measured by."""
    failures: int = 0
    error: str = ""
    """The last failure's class, with its kind for an error that has one."""
    store: bool = False
    """Whether the last failure was the control store's trouble (``store_trouble``)."""


def described(error: BaseException) -> str:
    """An error's class, with its kind for one that has a kind (a control store's or the
    control channel's error): what a status and a log say of a failed look."""
    kind = getattr(error, "kind", None)
    name = type(error).__name__
    return f"{name}({kind})" if isinstance(kind, str) else name


class Looks:
    """The failures in a row of a look made again and again, and the wait before the next."""

    def __init__(
        self,
        clock: Clock,
        *,
        retry: float = LOOK_RETRY,
        retry_max: float = LOOK_RETRY_MAX,
        failing_max: float = LOOK_FAILING_MAX,
    ) -> None:
        self.clock = clock
        self.retry, self.retry_max, self.failing_max = retry, retry_max, failing_max
        self.failing: Failing | None = None
        """The looks failing in a row, if they are."""

    def failed(self, error: BaseException) -> tuple[Failing, float | None]:
        """Count a look that failed: the failures in a row, and the seconds to wait before
        the next look, or ``None`` once looks have failed for ``failing_max``."""
        now = self.clock.monotonic()
        failing = self.failing
        if failing is None:
            failing = self.failing = Failing(self.clock.now(), now)
        failing.failures += 1
        failing.error, failing.store = described(error), store_trouble(error)
        if now - failing.began >= self.failing_max:
            return failing, None
        return failing, min(self.retry * 2 ** min(failing.failures - 1, 32), self.retry_max)

    def went_through(self) -> Failing | None:
        """A look went through: the failures in a row it ends, if there were any."""
        failing, self.failing = self.failing, None
        return failing

    def health(self) -> dict[str, JsonValue]:
        """``ok``, or ``failing``: since when, how many in a row and the last one's error,
        so that an operator sees a store's trouble before the runs it holds up do."""
        failing = self.failing
        if failing is None:
            return {"looks": "ok"}
        return {
            "looks": "failing",
            "failing_since": failing.since.isoformat(),
            "failures": failing.failures,
            "error": failing.error,
            "store": failing.store,
        }
