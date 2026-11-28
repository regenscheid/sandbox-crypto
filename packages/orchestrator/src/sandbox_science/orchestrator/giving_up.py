# SPDX-License-Identifier: MIT
"""What an agent says when it gives work up (plans-and-delegation spec, PD-10).

An item left undone is accounted for by what was tried, each attempt with the limit that
stopped it and who set that limit (the user, the platform or the agent itself), and at
least one other method with why it does not fit or that it was not attempted. Where a
limit the user set stops an item, the user is asked before it is given up: a main run
asks with ``ask_user`` and names the question; a delegated run, which cannot ask,
reports it to its parent with ``message_parent`` and names that message. ``plan_finish``
short of achieved, or abandoning the plan, takes the account in each ``remaining_work``
entry, one entry naming one step or several, and a delegated run's blocked or skipped
track step in its progress; each refuses a call that lacks it once for the plan and the
run's research work (a Resume, or a reopened task's next run, is the same work), naming
what is missing, and takes the next as it is given, keeping what it lacked in the plan's
record. The checks are of presence only: a part given is taken as meant. The account is
kept as text, the form the plan's records and their readers already hold.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Annotated, Final, Literal

from pydantic import Field

from sandbox_science.contracts import Identifier

from .session_plans import MAX_UNACCOUNTED, PlanModel

MAX_PARTS: Final = 6
"""The attempts, and the other methods, one item's account names at most."""
PART_CHARS: Final = 1000
"""The characters of one part of an account: an item, a method, a limit or a reason."""
MAX_GAPS: Final = MAX_UNACCOUNTED
"""The gaps a refusal names, and the plan's record keeps of a call taken as given; it
counts the rest."""
MAX_STEPS: Final = 16
"""The plan steps one entry names at most."""

Part = Annotated[str, Field(min_length=1, max_length=PART_CHARS)]
SetBy = Literal["user", "platform", "agent"]
WHO: Final[dict[str, str]] = {
    "user": "the user",
    "platform": "the platform",
    "agent": "the agent itself",
}


class Tried(PlanModel):
    """One method an item was tried with, the limit that stopped it, and who set that
    limit."""

    method: Part | None = Field(default=None, description="What was tried")
    limit: Part | None = Field(
        default=None,
        description="The limit that stopped it, such as a time, memory or cost cap, a "
        "missing tool, or an obstacle in the work itself",
    )
    set_by: SetBy | None = Field(
        default=None,
        description="Who set that limit: user, platform, or agent for one you set yourself",
    )


class Attempt(Tried):
    """An attempt as a main run gives it, which asks the user about a limit they set."""

    asked: Identifier | None = Field(
        default=None,
        description="For a limit the user set: the question_id of the ask_user question "
        "that asked them whether they will lift it",
    )


class ReportedAttempt(Tried):
    """An attempt as a delegated run gives it, which cannot ask the user: it reports a
    limit the user set to its parent, which can."""

    reported: Identifier | None = Field(
        default=None,
        description="For a limit the user set: the message_id of the message_parent "
        "message that reported it to your parent",
    )


class OtherMethod(PlanModel):
    """A method that was not used, with why it does not fit or that it was not
    attempted."""

    method: Part | None = Field(default=None, description="Another method")
    why_not: Part | None = Field(
        default=None, description="Why it does not fit, or that it was not attempted and why"
    )


class GivenUp(PlanModel):
    """An item left undone, as the agent accounts for it."""

    item: Part = Field(description="What is left undone")
    step_id: Identifier | None = Field(
        default=None, description="The plan step it is, when it is one"
    )
    step_ids: tuple[Identifier, ...] = Field(
        default=(),
        max_length=MAX_STEPS,
        description="The plan steps it is, when one account covers several",
    )
    tried: tuple[Attempt, ...] = Field(default=(), max_length=MAX_PARTS)
    other_methods: tuple[OtherMethod, ...] = Field(default=(), max_length=MAX_PARTS)

    def steps(self) -> tuple[str, ...]:
        """The plan steps the entry names, ``step_id`` first, each once."""
        named = ((self.step_id,) if self.step_id is not None else ()) + self.step_ids
        return tuple(dict.fromkeys(named))


Asked = Callable[[str], bool]
"""Whether a question, or a message, by its ID, is one the session holds."""


def gaps(
    tried: Sequence[Tried],
    others: Sequence[OtherMethod],
    *,
    asked: Asked | None,
    reported: Asked | None = None,
) -> list[str]:
    """What an account lacks, each part named by its place: no attempt, an attempt with
    no method, limit or who set it, one whose limit the user set and the user was not
    asked about (``asked`` says whether the session holds a question; ``None`` for a run
    that cannot ask, which reports it to its parent instead, and ``reported`` says
    whether a message is one it sent its parent), and no other method or one with no
    method or reason. Each part is checked for presence only."""
    found: list[str] = []
    if not tried:
        found.append(
            "tried names no attempt: give each method tried (or what kept the item from "
            "being tried), the limit that stopped it and who set it"
        )
    for index, attempt in enumerate(tried):
        where = f"tried[{index}]"
        lacks = [
            name
            for name, value in (
                ("method", attempt.method),
                ("limit", attempt.limit),
                ("set_by", attempt.set_by),
            )
            if value is None
        ]
        if lacks:
            found.append(f"{where} has no {' or '.join(lacks)}")
        if attempt.set_by != "user":
            continue
        if asked is None:
            message = attempt.reported if isinstance(attempt, ReportedAttempt) else None
            if message is not None and reported is not None and reported(message):
                continue
            named = f" ({message} is not a message you sent your parent)" if message else ""
            found.append(
                f"{where}'s limit was set by the user, whom a delegated run cannot ask: "
                "report it to your parent with message_parent, which can ask the user "
                "whether they will lift it, before you give the work up, then give that "
                f"message's message_id as {where}.reported{named}"
            )
            continue
        question = attempt.asked if isinstance(attempt, Attempt) else None
        if question is None or not asked(question):
            named = f" ({question} is not a question of this session)" if question else ""
            found.append(
                f"{where}'s limit was set by the user, and the session holds no question to "
                f"the user about it{named}: ask the user first, with ask_user, whether they "
                f"will lift it, then give that question's question_id as {where}.asked"
            )
    if not others:
        found.append(
            "other_methods names none: give at least one other method, with why it does "
            "not fit or that it was not attempted"
        )
    for index, other in enumerate(others):
        lacks = [
            name
            for name, value in (("method", other.method), ("why_not", other.why_not))
            if value is None
        ]
        if lacks:
            found.append(f"other_methods[{index}] has no {' or '.join(lacks)}")
    return found


def kept(item: str, tried: Sequence[Tried], others: Sequence[OtherMethod]) -> str:
    """An account as the plan's records keep it: one paragraph of text, the item first,
    then each attempt with its limit and who set it, then the other methods; a part
    that was not given is left out."""
    parts = [item.rstrip(". ") + "."]
    if tried:
        said: list[str] = []
        for attempt in tried:
            text = attempt.method or "an attempt"
            if attempt.limit is not None:
                text += f", stopped by {attempt.limit}"
            if attempt.set_by is not None:
                text += f" (set by {WHO[attempt.set_by]}"
                if isinstance(attempt, Attempt) and attempt.asked:
                    text += f"; the user was asked in {attempt.asked})"
                elif isinstance(attempt, ReportedAttempt) and attempt.reported:
                    text += f"; reported to the parent in {attempt.reported})"
                else:
                    text += ")"
            said.append(text)
        parts.append("Tried: " + "; ".join(said) + ".")
    said = [
        ": ".join(text for text in (other.method, other.why_not) if text is not None)
        for other in others
        if other.method is not None or other.why_not is not None
    ]
    if said:
        parts.append("Other methods: " + "; ".join(said) + ".")
    return " ".join(parts)


def named(found: Sequence[str]) -> str:
    """Gaps as a refusal names them, at most ``MAX_GAPS``, the rest counted."""
    shown = "; ".join(found[:MAX_GAPS])
    more = len(found) - MAX_GAPS
    return shown if more <= 0 else f"{shown}; and {more} more"
