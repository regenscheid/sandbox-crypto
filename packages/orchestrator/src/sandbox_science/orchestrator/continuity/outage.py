# SPDX-License-Identifier: MIT
"""A model service that cannot be reached (D100, amended by the owner on 2026-12-15).

The classifier (``transient.py``) names such a failure ``model_unavailable``, which is not
transient: automatic recovery does not retry it, and the input its run was offered is
held, once, for the user's Resume. A run's record keeps what failed in its failure
summary; the work's reason, the held input's reason and the run's ``stopped`` event say
so from it.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final, cast

UNAVAILABLE: Final = "model_unavailable"
"""The kind of a model service that cannot be reached: a work's reason begins with it,
before what failed, and its held input's reason is it."""
MAX_DETAIL: Final = 300
"""The most of an unavailable model's error a record, a reason or an event keeps."""


def unavailable_of(summaries: Mapping[str, object]) -> str | None:
    """What failed, when a saved run's failure summary says the model service could not
    be reached; ``None`` otherwise, as for every record from before 2026-12-15."""
    failure = summaries.get("failure")
    if not isinstance(failure, Mapping):
        return None
    said = cast(Mapping[str, object], failure).get(UNAVAILABLE)
    return said[:MAX_DETAIL] if isinstance(said, str) and said else None


def unavailable_reason(detail: str) -> str:
    """A work's reason for a model service that cannot be reached, with what failed."""
    return f"{UNAVAILABLE}: {detail}"[:1000]
