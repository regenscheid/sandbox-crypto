# SPDX-License-Identifier: MIT
"""The control store's error and its kinds, which the tools and the API report."""

from __future__ import annotations

import sqlite3
from typing import Final

INVALID_REQUEST: Final = "invalid_request"
NOT_FOUND: Final = "not_found"
CONFLICT: Final = "conflict"
POLICY_DENIED: Final = "policy_denied"
BUSY: Final = "busy"
"""Another change held the store for longer than a change waits: try again."""
UNAVAILABLE: Final = "unavailable"
"""The file is not a control store this version can use, such as one in another schema
version: the message says what to do."""
INTERNAL: Final = "internal"
LAPSED: Final = "lapsed"
"""A run's session lease that no renewal kept for half its time, the store refusing them
(``store_trouble``): the run stopped, as a transient loss that automatic recovery retries
(D100). A lease another run took is ``conflict``."""


class ControlError(Exception):
    """A request the control store or one of its repositories refuses, with a kind."""

    def __init__(self, kind: str, message: str, details: dict[str, object] | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.details = details or {}


def store_trouble(error: BaseException) -> bool:
    """Whether ``error``, or one of its causes, is the control store's passing trouble:
    SQLite's busy or locked file, or the store's own ``busy`` or ``unavailable``."""
    current: BaseException | None = error
    for _ in range(8):
        if current is None:
            break
        if isinstance(current, ControlError) and current.kind in (BUSY, UNAVAILABLE):
            return True
        if isinstance(current, sqlite3.OperationalError) and any(
            word in str(current).lower() for word in ("locked", "busy")
        ):
            return True
        current = current.__cause__ or current.__context__
    return False
