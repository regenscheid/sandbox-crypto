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
_BASE = re.compile(_IDENTITY)
_HALF = re.compile(r"[0-9a-f]{16}")
MAX_HALVES = 8


@dataclass(frozen=True, slots=True)
class LayerMove:
    """An environment's layer and its moves onto new images' bases, as the executor's hello
    tells it (``layer_rebase``; provisioning.layer_move): bounded, research code's text as
    data."""

    base: str | None = None
    """The identity of the base the layer has moved onto, from its marker; None when no move
    is reported, as for a layer that never moved and for one a move left where it was."""
    before: frozenset[str] = frozenset()
    """The layer's halves of the fingerprint as the moves found it. Its own packages are the
    same since; its copies of base records, which some seeds make count, are not. A half a
    start recorded under the old base is not always among them: which of the copies counted
    depends on that base's file times, which the new base's records no longer carry, so the
    move cannot always compute it (docs/IMAGES.md)."""
    notes: tuple[str, ...] = ()
    """For the revision the move makes, or the failure makes."""
    error: str | None = None
    """Why the layer could not be moved, naming the path in the way where there is one. It
    still runs, with the old base's records, so where the workspace prefix is required
    ``accept`` holds the environment until a start moves it."""

    @classmethod
    def read(cls, raw: object) -> LayerMove:
        fields = cast(dict[str, object], raw) if isinstance(raw, dict) else {}
        halves, notes, error = fields.get("before"), fields.get("notes"), fields.get("error")
        onto = fields.get("base")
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
            onto if isinstance(onto, str) and _BASE.fullmatch(onto) else None,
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

    def explains(self, known: str, now: str, base: str | None) -> bool:
        """Whether the packages went from the fingerprint ``known`` to ``now`` because the
        image changed under the layer: another base, or the copies a move rewrote.

        ``base`` is the identity of the base this start says its layer runs over
        (``PrefixDescription.base``), and a reported move counts only for that base, as the
        evidence ``base_changed`` takes does: a move onto another base, or one whose base the
        start does not name, says nothing about the layer this start found. Where the prefix
        is required the two gates decide the same hello, so they take the same evidence."""
        return known != now and (
            known[16:] != now[16:]
            or known[:16] in self.before
            or (self.base is not None and self.base == base)
        )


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


def reported_base(raw: object) -> str | None:
    """The identity of the base a start says its layer runs over, from its hello's prefix
    description; None for a whole prefix, and for a description this worker does not read,
    which ``accept`` holds the environment for where the prefix is required."""
    try:
        return PrefixDescription.model_validate(raw).base
    except ValidationError:
        return None


def base_changed(prefix: PrefixDescription, fingerprint: str, move: LayerMove) -> bool:
    """Whether a layer's packages differ from ``fingerprint`` only by the image under it, as
    when the image is rebuilt with other packages under a retained workspace. The layer's half
    is as it was; or a move names it among the halves it found; or the layer reports that it
    has moved onto the very base this start reports, which is the only evidence left when that
    half is one no later start can compute.

    Which of the layer's copies of base records counted in a half depends on the base's file
    times, so where a seed kept none (Kubernetes) a move settles the layer's half on a value
    the worker never recorded and nothing brings the old one back: without this last form a
    workspace-prefix hold would outlive every remedy, the image rollback and the worker
    rollback of docs/COMPATIBILITY.md included. The report stands for the layer's own packages
    being unchanged, since the executor sends it only while they are
    (provisioning.layer_move), and the hold it ends is the one the move itself made. Research
    code can write the marker and the layer both, so it can make that claim: what the claim
    buys it is that a change of its own packages that no package command explains is recorded
    as a revision over the new base instead of holding the environment. It cannot forge the
    prefix identity, undo or lower a revision, hide what the lockfile then lists, or clear a
    hold on anything else."""
    return (
        prefix.base is not None
        and prefix.fingerprint[16:] == prefix.base[:16]
        and (
            prefix.fingerprint[:16] == fingerprint[:16]
            or fingerprint[:16] in move.before
            or move.base == prefix.base
        )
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
    actual packages changed, and when the start says its layer could not be moved onto this
    image's base: the move is then unfinished -- the marker says a move began and no notes
    account for it -- so the lockfile and the binding inventory would report as settled a
    layer that is not, and whose records may be an older image's. How much of the move was
    done decides which: a failure at its last step, writing the notes, leaves this image's
    records in the layer; one before any record is written leaves the older image's. The move
    clears what it can of whatever the workspace left in its way, and the layer is the
    workspace's to write, so what it cannot clear ends here rather than quietly
    (provisioning.rebase_layer).
    A current revision always outranks old hello state: legitimate managed revisions need not
    refresh this continuity record.

    A prefix hold ends when the prefix is back as it was, or as it was but for the image's
    base. For the latter ``revise`` counts the fingerprint as a revision first, to which the
    hold follows (``Store.add_revision``), so that it ends against the packages there are. A
    hold for a layer that could not be moved ends the same way, at the start that moves it:
    the operator's way back is to clear what the logged reason names, which keeps the
    workspace. Putting the image the layer is on back does not end that hold where the move
    had begun, since the layer's marker says a move began and the start under the old image
    moves it again and ends on the same path (provisioning.rebase_layer).
    """
    try:
        prefix = PrefixDescription.model_validate(raw)
    except ValidationError:
        hold(store, environment_id)
        return False
    if move.error is not None:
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
            "environment %s: the image's base changed under its retained layer, now %s; the"
            " layer read as %s before the moves it reports",
            environment_id,
            prefix.base,
            ", ".join(sorted(move.before)) or "the half it reports now",
        )
    if prefix_hold:
        if rebased:
            revise(prefix.fingerprint)
        return store.restore_workspace_prefix(environment_id, prefix.identity, prefix.fingerprint)
    store.remember_workspace_prefix(environment_id, prefix.identity, incarnation)
    return True
