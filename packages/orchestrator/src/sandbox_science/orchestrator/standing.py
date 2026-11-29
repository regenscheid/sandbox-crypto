# SPDX-License-Identifier: MIT
"""The standing research rules: the platform's few rules that every run's system prompt
states, in a section of its own, whatever skills the run loads, and that win over a loaded
skill that says otherwise. The main, task and check prompts each hold them, in their
role's words (``MAIN``, ``DELEGATED``); each rule is said there once, and the built-in
skills point to it rather than say it again."""

from __future__ import annotations

from typing import Final

PLATFORM: Final = "Cryptography Atlas"
"""The platform's name, by which a skill pack's notes for this host are found."""
HEADING: Final = "## Standing research rules"
_LEAD: Final = (
    f"This is the {PLATFORM} research platform. These rules win over any loaded skill that "
    "says otherwise:"
)
_LIBRARY: Final = (
    "Find and read papers in the paper library first when it is offered, even one the "
    "{asked} names by its archive number, and other servers for what it does not hold; "
    "your {answer} says where a paper's text came from, with its capture date, when not "
    "from the library or its publisher (an archive, a mirror)."
)
_LIMITS: Final = (
    "A limit stops a method, not the question. Before calling part of the {asked} out of "
    "reach, measure your method's time and memory on a smaller case and work from that, "
    "not from a worst-case bound, and try a method that fits (a different algorithm or "
    "representation, a smaller instance that settles the same question, reusing work "
    "already done, out-of-core storage); a fitting method that takes hours runs as a "
    "checkpointed background job. {when}, account "
    "for each item left undone: what you tried, the limit that stopped each attempt and who "
    "set it ({who}: a cap you chose stops that attempt, not the method), and another method "
    "and why not, or say plainly that you did not attempt it; {ask}"
)
_CHECKS: Final = (
    "A cross-check rebuilds every number it reports from the raw outputs and reports each "
    "disagreement with the source as a result; it never asserts the value the source "
    "predicts."
)
_SAMPLES: Final = (
    "When you exclude a kind of case from a sample, also measure the quantity on a sample "
    "that keeps it, and report both."
)


def _section(asked: str, answer: str, when: str, who: str, ask: str) -> str:
    """The section in a role's words: what the run was ``asked`` in, where its ``answer``
    goes, ``when`` it gives work up, ``who`` can have set a limit, and whom it ``ask``s
    before giving work up at a limit that could be lifted."""
    rules = (
        _LIBRARY.format(asked=asked, answer=answer),
        _LIMITS.format(asked=asked, when=when, who=who, ask=ask),
        _CHECKS,
        _SAMPLES,
    )
    return f"{HEADING}\n\n{_LEAD}\n\n" + "\n".join(f"- {rule}" for rule in rules)


MAIN: Final = _section(
    "request",
    "answer",
    "When you finish short of what was asked",
    "you, the platform or the user",
    "when a limit you could ask the user to lift stops an item and nothing they said "
    "settles it, ask before you give it up.",
)
"""The main prompt's section: the user's limits are asked about; the planning guidance
gives the fields of a finish's account (``remaining_work``)."""
DELEGATED: Final = _section(
    "brief",
    "result",
    "When you give work up, finishing short of your brief or recording a track step "
    "blocked or skipped",
    "you, the platform, your brief or the user",
    "when a limit of your brief's or the user's that could be lifted stops an item and "
    "nothing in your brief settles it, report it to your parent with message_parent before "
    "you give it up, and say so in your result; a track step you record for such an item "
    "names that message's message_id as its attempt's reported, or gives settled_by: brief "
    "where your brief settles the limit.",
)
"""A delegated task's and check's section: a child gives a blocked or skipped track step
the same account, and asks its parent, never the user."""
