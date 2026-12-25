# SPDX-License-Identifier: MIT
"""A retained research prefix must survive executor replacement before revision admission."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from sandbox_science.contracts.revisions import MAX_REVISION_NOTE, MAX_REVISION_NOTES

from .store import Store

_log = logging.getLogger(__name__)
_IDENTITY = r"^[0-9a-f]{64}$"
_HALF = re.compile(r"[0-9a-f]{16}")
MAX_HALVES = 8


@dataclass(frozen=True, slots=True)
class LayerMove:
    """An environment's layer and its moves onto new images' bases, as the executor's hello
    tells it (``layer_rebase``; provisioning.layer_move): bounded, research code's text as
    data."""

    before: frozenset[str] = frozenset()
    """The layer's halves of the fingerprint as the moves found it. Its own packages are the
    same since; its copies of base records, which some seeds make count, are not."""
    notes: tuple[str, ...] = ()
    """For the revision the move makes, or the failure makes."""
    error: str | None = None
    """Why the layer could not be moved: it still runs, with the old base's records."""

    @classmethod
    def read(cls, raw: object) -> LayerMove:
        fields = cast(dict[str, object], raw) if isinstance(raw, dict) else {}
        halves, notes, error = fields.get("before"), fields.get("notes"), fields.get("error")
        told = cast(list[object], notes)[:MAX_REVISION_NOTES] if isinstance(notes, list) else []
        lines = [_line(note) for note in told if isinstance(note, str) and note]
        reason = _line(error) if isinstance(error, str) and error else None
        if reason is not None:
            lines = [
                _line(
                    "the environment's package records may name an older image's versions: they"
                    f" could not be moved onto this image's ({reason})"
                )
            ]
        return cls(
            frozenset(
                half
                for half in (cast(list[object], halves) if isinstance(halves, list) else [])[
                    :MAX_HALVES
                ]
                if isinstance(half, str) and _HALF.fullmatch(half)
            ),
            tuple(lines),
            reason,
        )

    def explains(self, known: str, now: str) -> bool:
        """Whether the packages went from the fingerprint ``known`` to ``now`` because the
        image changed under the layer: another base, or the copies the move rewrote."""
        return known != now and (known[16:] != now[16:] or known[:16] in self.before)


def _line(text: str) -> str:
    return re.sub(r"[\x00-\x1f\x7f]", "?", text)[:MAX_REVISION_NOTE]


class PrefixDescription(BaseModel):
    """Bounded executor hello, independent of operator and agent volume configuration."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    protocol: Annotated[int, Field(strict=True, ge=1, le=1)]
    path: Literal["/sandbox/.sandbox-science-prefix"]
    identity: Annotated[str, Field(pattern=r"^prefix-[0-9a-f]{32}$", max_length=39)]
    fingerprint: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$", max_length=32)]
    journal_pending: bool
    seeded: Annotated[str, Field(pattern=_IDENTITY, max_length=64)] | None = None
    """A layer's: the identity of the base it was seeded over (docs/IMAGES.md)."""
    base: Annotated[str, Field(pattern=_IDENTITY, max_length=64)] | None = None
    """A layer's: the identity of the base it runs over now. A layer's fingerprint is its own
    digest's first half and this identity's first 16 characters (provisioning.fingerprint)."""


def base_changed(prefix: PrefixDescription, fingerprint: str, move: LayerMove) -> bool:
    """Whether a layer's packages differ from ``fingerprint`` only by the base under it, as
    when the image is rebuilt with other packages under a retained workspace: the layer's
    half is as it was, or as it was when the layer was moved onto the new base."""
    return (
        prefix.base is not None
        and prefix.fingerprint[16:] == prefix.base[:16]
        and (prefix.fingerprint[:16] == fingerprint[:16] or fingerprint[:16] in move.before)
        and prefix.fingerprint != fingerprint
    )


def hold(store: Store, environment_id: str) -> None:
    """Retain the last known revision and any earlier interrupted-operation hold."""
    revision = store.revision(environment_id)
    store.set_package_status(
        environment_id,
        "needs_recovery",
        "workspace-prefix",
        None if revision is None else revision.revision,
    )


def accept(
    store: Store,
    environment_id: str,
    incarnation: str,
    raw: object,
    reported: object,
    move: LayerMove,
    revise: Callable[[str], object],
) -> bool:
    """Whether hello may establish a baseline; a surviving daemon reconciles by replay.

    False also means a durable hold when layout, identity or a replacement daemon's
    actual packages changed. A current revision always outranks old hello state:
    legitimate managed revisions need not refresh this continuity record.

    A prefix hold ends when the prefix is back as it was, or as it was but for the image's
    base. For the latter ``revise`` counts the fingerprint as a revision first, to which the
    hold follows (``Store.add_revision``), so that it ends against the packages there are.
    """
    try:
        prefix = PrefixDescription.model_validate(raw)
    except ValidationError:
        hold(store, environment_id)
        return False
    previous = store.workspace_prefix(environment_id)
    revision = store.revision(environment_id)
    marked = store.package_status(environment_id)
    prefix_hold = (
        marked is not None and marked[1] == "workspace-prefix"
    ) or store.workspace_prefix_restore_pending(environment_id) is not None
    if (
        previous is not None
        and prefix.identity == previous[0]
        and incarnation == previous[1]
        and not prefix_hold
    ):
        # Pending journals and already-buffered revision events belong to this daemon.
        # Do not turn its ahead/behind hello into an unmanaged revision before replay.
        return revision is None
    rebased = revision is not None and base_changed(prefix, revision.fingerprint, move)
    if (
        prefix.journal_pending
        or (prefix.fingerprint != reported and not prefix_hold)
        or (previous is None and revision is not None)
        or (previous is not None and prefix.identity != previous[0])
        or (revision is not None and prefix.fingerprint != revision.fingerprint and not rebased)
    ):
        hold(store, environment_id)
        return False
    if rebased:
        # Not drift in the workspace: a new image's base. Hello's fingerprint becomes a new
        # revision, as any change of packages found at an executor's start does.
        _log.info(
            "environment %s: the image's base changed under its retained layer, now %s",
            environment_id,
            prefix.base,
        )
    if prefix_hold:
        if rebased:
            revise(prefix.fingerprint)
        return store.restore_workspace_prefix(environment_id, prefix.identity, prefix.fingerprint)
    store.remember_workspace_prefix(environment_id, prefix.identity, incarnation)
    return True
