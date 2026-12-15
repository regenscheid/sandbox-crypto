# SPDX-License-Identifier: MIT
"""The fetch owner on a host (docs/specs/managed-connectors-and-skills.md, MC-35, MC-36,
MC-39): ``sandbox-science-harness managed fetch-owner``, which the launcher runs at its
poll, makes each open fetch of a source whose host its ``[skills] source_hosts`` lists
with today's ``from_git`` and the user's git, as ``up`` imports a pack (SK-28); a source
on another host, or without one, waits as ``awaiting_source_host``. With the launcher's
gateway, it runs the import's pass of a source that asks for it, within its budget; its
calls count for no project, and their cost is the fetch's (MC-39).

In Kubernetes the runtime manager owns fetches instead, in fetch sandboxes, and the
result is checked against its commit before anything is kept (``skills/objects.py``).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import re
from typing import Final
from urllib.parse import urlsplit

from sandbox_science.orchestrator.control import ControlError
from sandbox_science.orchestrator.skills import SkillStore, Snapshot, from_git

from . import fetches
from .records import Origin
from .store import ManagedRecords

_log = logging.getLogger(__name__)
_SCP: Final = re.compile(r"[A-Za-z0-9._-]+@([A-Za-z0-9.-]+):(?!//)")


def source_host(origin: Origin, schemes: tuple[str, ...] = ("https",)) -> str | None:
    """The host a source's origin reaches, in lower case, when its scheme is one of
    ``schemes`` (an SSH login's ``user@host:path`` counts as ``ssh``); None for a local
    path or any other scheme, which no helper policy lists (MC-35)."""
    if (found := _SCP.match(origin)) is not None:
        return found[1].lower() if "ssh" in schemes else None
    try:
        parts = urlsplit(origin)
        host = parts.hostname
    except ValueError:
        return None
    return host if parts.scheme in schemes and host else None


async def own(
    records: ManagedRecords,
    hosts: frozenset[str],
    runner: fetches.PassRunner | None = None,
    budget: int = fetches.PASS_TOKENS,
) -> list[fetches.Fetch]:
    """Make each open fetch whose source's host ``hosts`` lists, one at a time: the
    fetches that ended, and those that wait for their host."""
    made: list[fetches.Fetch] = []
    for pending in fetches.pending(records):
        try:
            made.append(await _made(records, pending, hosts, runner, budget))
        except ControlError as error:
            # Cancelled, or its source removed, while it was made: the others go on.
            _log.warning("fetch %d of %s: %s", pending.fetch, pending.source, error.message)
    return made


async def _made(
    records: ManagedRecords,
    pending: fetches.Pending,
    hosts: frozenset[str],
    runner: fetches.PassRunner | None,
    budget: int,
) -> fetches.Fetch:
    host = source_host(pending.origin, ("https", "ssh"))
    if host is None or host not in hosts:
        why = f"{host or 'a local path'} is not among the launcher's [skills] source_hosts"
        return fetches.report(records, pending.fetch, "awaiting_source_host", why)
    fetches.report(records, pending.fetch, "running")
    try:
        fetched = await asyncio.to_thread(from_git, pending.origin, pending.ref, pending.path)
    except ControlError as error:
        return fetches.report(records, pending.fetch, "failed", error.message)
    return await fetches.complete(records, pending.fetch, fetched, runner=runner, budget=budget)


def runner(args: argparse.Namespace) -> fetches.PassRunner | None:
    """The import's pass through the gateway the arguments name, as ``skills import``
    runs it, its calls counted for no project (MC-39); None without a model."""
    if args.metadata_model is None and args.embedding_model is None:
        return None
    from sandbox_science.orchestrator.cli_skills import derive_pass, embed_pass
    from sandbox_science.orchestrator.skills.derive import VERSION, Derived

    key = args.api_key_file.read_text().strip()
    # One attempt: a fetch's budget counts the pass's call once, and the next fetch of the
    # same commit, which keeps the import, runs a pass that failed again (MC-39).
    asked = argparse.Namespace(
        **{**vars(args), "project": None, "api": [], "reasoning_effort": [], "attempts": 1}
    )

    async def run(skills: SkillStore, snap: Snapshot) -> dict[str, object]:
        done: dict[str, object] = {}
        if (alias := args.metadata_model) is not None:
            derived = await derive_pass(skills, asked, key, snap)
            if isinstance(derived, Derived):
                if not derived.cached and derived.derived:
                    skills.add_metadata(
                        snap.sha256, alias, VERSION, derived.model, derived.derived,
                        derived.dropped,
                    )  # fmt: skip
                found = derived.report(alias)
                kept = {key: found[key] for key in ("alias", "model", "version", "cached")}
                counts = {key: len(found.get(key) or ()) for key in ("topics", "entry", "dropped")}
                done["derived"] = {**kept, **counts, "cost": derived.cost}
            else:
                done["derived"] = {"alias": alias, "failed": str(derived)}
        if args.embedding_model is not None:
            done["embeddings"] = await embed_pass(skills, asked, key, snap.sha256)
        return done

    return run
