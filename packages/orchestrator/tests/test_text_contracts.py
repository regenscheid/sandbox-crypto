# SPDX-License-Identifier: MIT
"""Platform text tested for truth (the path audit's text contracts): every tool, parameter
and state name the main, task and check prompts, the planning guidance, the briefs the
platform writes, the notice framings and the built-in skills mention is one the role
reading it is offered, and every example call in them is one the schema that role is
offered takes.

A role's vocabulary is what its model is offered: its tools' names, with every tool of
its groups and the connector tool (``test_tool_groups.full``, ``mcp_tools_spec``), and
every property, enum value and constant of their schemas. A name the platform gives in a
result or a notice rather than in a schema is in ``GIVEN``, with the constant, text or
module that gives it, which the test checks still holds it; the connector servers' own
names, which their servers list when a run starts, are in ``CONNECTOR``. Any other name a
text mentions fails, naming the text and the name. Example calls, and the values the
texts give parameters in prose, are checked against the role's own schemas with
``schema_check.problems``; every fenced JSON example of a built-in skill is accounted
for, as a call or fragment of one, or as not a call.
"""

from __future__ import annotations

import inspect
import json
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, Final, cast, get_args

import pytest
from markdown_it import MarkdownIt

from sandbox_science.contracts import ErrorKind
from sandbox_science.contracts.provisioning import ProvisionOutcome
from sandbox_science.orchestrator import jobs, notices, plan_tools, question_tool
from sandbox_science.orchestrator.confinement.connector_calls import HELD
from sandbox_science.orchestrator.consistency import notices as review_notices
from sandbox_science.orchestrator.delegation import hook
from sandbox_science.orchestrator.delegation.outcome import (
    DESCRIPTION,
    SUBMIT,
    Target,
    check_schema,
    task_schema,
)
from sandbox_science.orchestrator.delegation.prompt import (
    CHECK_PROMPT,
    TASK_PROMPT,
    brief_text,
    check_task,
    processes_text,
    task_text,
    write_area_text,
)
from sandbox_science.orchestrator.delegation.prompt import NO_CONNECTORS as DELEGATED_NO_CONNECTORS
from sandbox_science.orchestrator.delegation.records import Ended
from sandbox_science.orchestrator.delegation.specs import SPECS as DELEGATION_SPECS
from sandbox_science.orchestrator.documents import annotations
from sandbox_science.orchestrator.ledger import proposals
from sandbox_science.orchestrator.loop import NO_CONNECTORS, SYSTEM_PROMPT
from sandbox_science.orchestrator.model import ToolSpec
from sandbox_science.orchestrator.notices import FRAMINGS
from sandbox_science.orchestrator.plan_tools import (
    ANSWER_HELD,
    COMPACT,
    GUIDANCE,
    MORE_CHANGED,
    PLAN_OPEN,
    REOPENED,
    REREAD,
    UNREAD,
)
from sandbox_science.orchestrator.purpose import FIELD, offered
from sandbox_science.orchestrator.purpose import GUIDANCE as PURPOSE_GUIDANCE
from sandbox_science.orchestrator.skills import discovery
from sandbox_science.orchestrator.skills.builtin import DELEGATING, ROLES
from sandbox_science.orchestrator.tools import (
    LOST_STATE,
    OVERRUN,
    RESTARTED_BEFORE,
    SHARED_IN_CODE,
    STOPPED_WHILE,
    STOPPED_WITH,
    mcp_tools_spec,
)

from .schema_check import at_path, problems
from .scripted import PURPOSE
from .test_tool_groups import full

PACK: Final = Path(__file__).resolve().parents[3] / "skills" / "builtin"
NAME: Final = re.compile(r"(?<![\w.$/-])[a-z][a-z0-9]*(?:_[a-z0-9]+)+(?![\w-])")
"""A name in snake case, as the platform's tools, parameters and states are spelled."""
VARIABLE: Final = re.compile(r"(?<![\w])\$?[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+(?![\w])")
"""An environment variable, as code reads it."""

Role = str
ROLES_READING: Final = ("main", "task", "check")


def vocabulary(specs: Iterable[ToolSpec]) -> set[str]:
    """Every name ``specs`` offer: the tools', and each property, enum value and constant
    of their schemas, at any depth."""
    found: set[str] = set()
    for spec in specs:
        found.add(spec.name)
        _names(spec.parameters, found)
    return found


def _names(node: object, found: set[str]) -> None:
    if isinstance(node, list):
        for item in cast(list[object], node):
            _names(item, found)
        return
    if not isinstance(node, dict):
        return
    for key, value in cast(dict[str, object], node).items():
        if key in ("properties", "$defs"):
            for name, schema in cast(dict[str, object], value).items():
                if key == "properties":
                    found.add(name)
                _names(schema, found)
        elif key == "enum":
            found.update(str(item) for item in cast(list[object], value))
        elif key == "const":
            found.add(str(value))
        elif key not in ("description", "title", "default", "examples", "pattern", "required"):
            _names(value, found)


def offered_to(role: Role) -> tuple[ToolSpec, ...]:
    """Every tool a run of ``role`` can be offered: its own and its groups', the connector
    tool, and for a task the delegate tools a brief that lets it delegate gives it."""
    specs = (*full(role).specs, offered(mcp_tools_spec("(an index)")))
    if role == "task":
        specs = (*specs, *(offered(spec) for spec in DELEGATION_SPECS))
    return specs


SPECS: Final = {role: offered_to(role) for role in ROLES_READING}
VOCABULARY: Final = {role: vocabulary(specs) for role, specs in SPECS.items()}
DESCRIBED: Final = {
    role: " ".join(f"{spec.description} {json.dumps(spec.parameters)}" for spec in specs)
    for role, specs in SPECS.items()
}
"""What the role's tools and their parameters say, where an environment variable is named."""

GIVEN: Final[dict[str, tuple[object, str]]] = {
    "approval_required": (HELD, "a connector call held for the user's approval"),
    "policy_denied": ({kind.value for kind in ErrorKind}, "a refusal every tool can give"),
    "read_files": (hook, "a returned task's status and outcome: the files to read"),
    "request_text": (notices.REQUESTS.text, "a document work request's instruction"),
    "job_lost": (jobs, "why wait_jobs ended: a job's attempt was lost"),
    "limit_reached": (get_args(Ended), "how a delegated run ended"),
    "already_satisfied": ({o.value for o in ProvisionOutcome}, "a provisioning outcome"),
    "awaiting_permission": ({o.value for o in ProvisionOutcome}, "a provisioning outcome"),
    "needs_recovery": ({o.value for o in ProvisionOutcome}, "a provisioning outcome"),
    "untrusted_context": (annotations, "a document work request's quoted context"),
    "job_notices": (notices, "the job notices a tool's result carries"),
    "delegation_notices": (notices, "the delegation notices a tool's result carries"),
    "notices_unread": (notices, "the notices a run could not be shown"),
    "plan_open": (plan_tools, "why a run went on past a reply with no tool call"),
    "answer_held": (plan_tools, "why a closing answer was held once"),
    "next_steps": (plan_tools, "the steps a run that went on can work"),
    "with_children": (plan_tools, "the steps delegated runs hold"),
    "step_cursor": (plan_tools, "the counter a step's next record names"),
    "plan_reread_required": (REREAD, "the refusal of an effect while the plan is unread"),
    "description_by": (discovery, "who wrote a discovered skill's description"),
    "relied_on_by": (proposals, "what a fold proposal's entry is relied on by"),
    "question_id": (question_tool, "the question ask_user's answer names"),
    "recheck_ended": (review_notices, "a review notice's word that a finding's re-checks ran out"),
    "$PROJECT_SHARED": (SHARED_IN_CODE, "the project's shared area in code"),
    "$RUN_WORK": (processes_text(False), "a delegated run's write area in code"),
    "$SESSION_WORKSPACE": (processes_text(False), "the session's files in a child's code"),
}
"""The names the platform gives in results, notices and code's environment rather than in
a schema, each with what gives it."""
CONNECTOR: Final[dict[str, str]] = {
    "fetch_paper": "library-mcp_fetch_paper",
    "get_eprint": "e-print-mcp_get_eprint",
    "paper_card": "library-mcp_paper_card",
    "read_paper": "library-mcp_read_paper",
    "search_in_paper": "library-mcp_search_in_paper",
    "start_page": "library-mcp_read_paper's parameter",
    "page_count": "library-mcp_read_paper's parameter",
}
"""The crypto deployment's connector names the literature skill says in its prose, each
with the server's tool it is, which the skill's server list names: the connectors list
their own tools and schemas when a run starts, so no harness schema holds them."""


def _holds(source: object, name: str) -> bool:
    if isinstance(source, ModuleType):
        return f'"{name}"' in inspect.getsource(source)
    if isinstance(source, str):
        return name in source
    return name in {str(item) for item in cast(Iterable[object], source)}


def test_each_name_the_platform_gives_outside_a_schema_is_still_given() -> None:
    for name, (source, why) in GIVEN.items():
        assert _holds(source, name.removeprefix("$")), f"{name} ({why}) is no longer given"
        assert all(name.removeprefix("$") not in VOCABULARY[role] for role in ROLES_READING), (
            f"{name} is in a schema now: it needs no entry"
        )
    servers = " ".join(_fences(_body("literature-search"), "text"))
    for name, tool in CONNECTOR.items():
        assert tool.split("'", 1)[0] in servers, f"{name}: the skill's server list lacks {tool}"


# --- The texts each role reads ----------------------------------------------------------


@dataclass(frozen=True)
class Text:
    label: str
    roles: tuple[Role, ...]
    """The roles that read it: a name is checked against what any of them is offered."""
    text: str


def _body(skill: str) -> str:
    return (PACK / skill / "SKILL.md").read_text(encoding="utf-8").partition("\n---\n")[2]


def _tokens(body: str) -> list[Any]:
    return MarkdownIt("commonmark").enable("table").parse(body)


def _prose(body: str) -> str:
    """A skill's text outside fenced code: its prose and inline code."""
    parts: list[str] = []
    for token in _tokens(body):
        if token.type == "inline":
            parts += [c.content for c in token.children or () if c.type in ("text", "code_inline")]
    return " ".join(parts)


def _fences(body: str, info: str) -> Iterator[str]:
    for token in _tokens(body):
        if token.type == "fence" and token.info.strip() == info:
            yield token.content


def _skill_roles(skill: str) -> tuple[Role, ...]:
    roles = ROLES[skill]
    delegated = ("task",) if skill in DELEGATING else ("task", "check")
    return (*(("main",) if "main" in roles else ()), *(delegated if "delegated" in roles else ()))


BRIEFS: Final = (
    processes_text(False),
    processes_text(True),
    write_area_text("work/d"),
    write_area_text("work/d", own_environment=True),
    task_text(
        "Tabulate the residues.",
        "The field is GF(17).",
        ["table.py"],
        track="analysis",
        issue="I-1",
        delegate=True,
        references=True,
        deliverables=[("d1", "The table", "file", "A CSV of residues")],
    ),
)
TEXTS: Final = (
    Text("main prompt", ("main",), SYSTEM_PROMPT),
    Text("planning guidance", ("main",), GUIDANCE),
    Text("main no-connectors note", ("main",), NO_CONNECTORS.text),
    Text("task prompt", ("task",), TASK_PROMPT),
    Text("check prompt", ("check",), CHECK_PROMPT),
    Text("delegated no-connectors note", ("task", "check"), DELEGATED_NO_CONNECTORS.text),
    Text("task brief", ("task",), "\n\n".join(BRIEFS)),
    Text(
        "check brief",
        ("check",),
        brief_text(check_task("C-1", 1), ["entry C-1 r1 (ledger_read)"], "A note.", ["F-1"]),
    ),
    *(Text(f"{skill} skill", _skill_roles(skill), _prose(_body(skill))) for skill in sorted(ROLES)),
    # Each framing reaches the runs its notices go to: checked against any role's tools.
    *(Text(f"{framing.id} framing", ROLES_READING, framing.text) for framing in FRAMINGS),
    Text(
        "plan notices and refusals",
        ("main",),
        " ".join((PLAN_OPEN, ANSWER_HELD, REREAD, REOPENED, UNREAD, MORE_CHANGED, COMPACT)),
    ),
    Text(
        "kernel cell texts",
        ROLES_READING,
        " ".join((LOST_STATE, OVERRUN, RESTARTED_BEFORE, STOPPED_WHILE, *STOPPED_WITH.values())),
    ),
)


def unknown(text: Text) -> list[str]:
    """The names ``text`` mentions that none of its roles is offered or given."""
    offered = set().union(*(VOCABULARY[role] for role in text.roles))
    described = " ".join(DESCRIBED[role] for role in text.roles)
    found: list[str] = []
    for name in dict.fromkeys(NAME.findall(text.text)):
        if name not in offered and name not in GIVEN and name not in CONNECTOR:
            found.append(name)
    for variable in dict.fromkeys(VARIABLE.findall(text.text)):
        bare = variable.removeprefix("$")
        if bare not in described and f"${bare}" not in GIVEN:
            found.append(variable)
    return found


@pytest.mark.parametrize("text", TEXTS, ids=[text.label for text in TEXTS])
def test_every_name_a_text_mentions_is_one_its_reader_is_offered(text: Text) -> None:
    assert unknown(text) == [], f"the {text.label} names what its readers are not offered"


def test_a_renamed_parameter_fails_naming_the_text_and_the_name() -> None:
    """The check is not vacuous: a parameter the plan tools no longer have fails it."""
    renamed = Text("planning guidance", ("main",), GUIDANCE.replace("remaining_work", "work_left"))
    assert unknown(renamed) == ["work_left"]


# --- Example calls and values in prose ------------------------------------------------------


def _spec(role: Role, tool: str) -> ToolSpec:
    (found,) = [spec for spec in SPECS[role] if spec.name == tool]
    return found


@dataclass(frozen=True)
class Example:
    """A fenced JSON example of a built-in skill: the ``number``-th of its JSON fences, a
    call of ``tool`` or, with ``path``, one item at that property path of such a call."""

    skill: str
    number: int
    tool: str | None
    path: tuple[str, ...] = ()
    why: str = ""
    """Why an example with no tool is not a call."""


EXAMPLES: Final = (
    Example("delegating-work", 0, "delegate"),
    Example("delegating-work", 1, "delegate"),
    Example("delegating-work", 2, "ledger_change", ("changes", "evidence")),
    Example("environment-setup", 0, "provision"),
    Example("environment-setup", 1, "provision"),
    Example("figures", 0, None, why="a Vega-Lite chart's specification, a file's content"),
    Example("literature-search", 0, "ledger_change", ("changes",)),
    Example("literature-search", 1, "ledger_change", ("changes", "evidence")),
    Example("literature-search", 2, "ledger_change", ("changes", "evidence")),
    Example("pdf-reading", 0, "ledger_change", ("changes", "evidence")),
    Example("recording-results", 0, "ledger_change", ("changes", "evidence")),
    Example("recording-results", 1, "ledger_change"),
    Example("writing-documents", 0, "document_patch"),
)


def test_every_json_example_of_a_skill_is_accounted_for() -> None:
    listed = {(example.skill, example.number) for example in EXAMPLES}
    found = {
        (skill, number) for skill in ROLES for number, _ in enumerate(_fences(_body(skill), "json"))
    }
    assert found == listed
    assert all(example.tool or example.why for example in EXAMPLES)


@pytest.mark.parametrize(
    "example", [e for e in EXAMPLES if e.tool], ids=lambda e: f"{e.skill}-{e.number}"
)
def test_each_example_call_is_one_the_offered_schema_takes(example: Example) -> None:
    assert example.tool is not None
    value = json.loads(list(_fences(_body(example.skill), "json"))[example.number])
    found: list[str] = []
    readers = [
        r for r in _skill_roles(example.skill) if any(s.name == example.tool for s in SPECS[r])
    ]
    assert readers, f"no role that reads {example.skill} is offered {example.tool}"
    for role in readers:
        schema = _spec(role, example.tool).parameters
        if example.path:
            found += problems(value, at_path(schema, *example.path), schema.get("$defs", {}))
        else:
            found += problems({FIELD: PURPOSE, **value}, schema)
    assert found == [], f"{example.skill}'s example {example.number}: {found}"


def test_an_example_the_schema_does_not_take_fails_saying_where() -> None:
    """The check is not vacuous: a brief with a field ``delegate`` lacks, or a value its
    enum lacks, fails with the path to it."""
    schema = _spec("main", "delegate").parameters
    wrong = {FIELD: PURPOSE, "task": "Count.", "environment": "elsewhere", "budget": 3}
    assert problems(wrong, schema) == [
        "$.environment: 'elsewhere' is none of ['shared', 'own']",
        "$: no property budget",
    ]


def _example_after(prompt: str, marker: str) -> dict[str, Any]:
    text = prompt.rsplit(marker, 1)[1].removesuffix(".")
    return cast(dict[str, Any], json.loads(text))


def test_the_delegated_prompts_example_results_are_ones_submit_result_takes() -> None:
    """Each delegated prompt's example result fits the schema its run is offered: a task
    with no deliverables, and a check of the entry and revision it names."""
    task = offered(ToolSpec(SUBMIT, DESCRIPTION, task_schema(())))
    example = _example_after(TASK_PROMPT, "submits ")
    assert problems({FIELD: PURPOSE, **example}, task.parameters) == []
    check = offered(ToolSpec(SUBMIT, DESCRIPTION, check_schema(Target("ent-4", "C-4", 3))))
    example = _example_after(CHECK_PROMPT, "submits ")
    assert problems({FIELD: PURPOSE, **example}, check.parameters) == []


def test_the_purpose_the_prompts_give_as_an_example_is_one_a_call_may_name() -> None:
    (good,) = re.findall(r'such as "([^"]+)"', PURPOSE_GUIDANCE)
    schema = _spec("main", "python").parameters
    assert problems(good, schema["properties"][FIELD]) == []


@dataclass(frozen=True)
class Setting:
    """A value a text gives a parameter in prose."""

    text: str
    phrase: str
    role: Role
    tool: str
    path: tuple[str, ...]
    value: object


SETTINGS: Final = (
    Setting(SYSTEM_PROMPT, "(environment: shared)", "main", "delegate", ("environment",), "shared"),
    Setting(
        SYSTEM_PROMPT,
        "with basis user_quoted",
        "main",
        "ledger_change",
        ("changes", "basis"),
        "user_quoted",
    ),
    Setting(
        SYSTEM_PROMPT,
        '(fields.session "this"',
        "main",
        "ledger_change",
        ("changes", "fields", "session"),
        "this",
    ),
    *(
        Setting(
            prompt,
            "as a work record ending limit",
            role,
            "ledger_change",
            ("work", "ending"),
            "limit",
        )
        for prompt, role in ((SYSTEM_PROMPT, "main"), (TASK_PROMPT, "task"))
    ),
    Setting(GUIDANCE, 'with detail "full"', "main", "plan_read", ("detail",), "full"),
    Setting(
        GUIDANCE, "(plan_finish status abandoned", "main", "plan_finish", ("status",), "abandoned"
    ),
    Setting(
        GUIDANCE,
        "carried: true",
        "main",
        "plan_finish",
        ("outcome", "remaining_work", "carried"),
        True,
    ),
    *(
        Setting(text, phrase, "main", tool, (parameter,), value)
        for text in (SYSTEM_PROMPT, _prose(_body("delegating-work")))
        for phrase, tool, parameter, value in (
            ("scope session", "delegation_status", "scope", "session"),
            ("take_over: true", "message_child", "take_over", True),
        )
    ),
    *(
        Setting(
            prompt, "settled_by: brief", role, "track_progress", ("tried", "settled_by"), "brief"
        )
        for prompt, role in ((TASK_PROMPT, "task"), (CHECK_PROMPT, "check"))
    ),
    Setting(_prose(_body("computation")), "restart: true", "main", "start_job", ("restart",), True),
    Setting(
        _prose(_body("delegating-work")), "delegate: true", "main", "delegate", ("delegate",), True
    ),
)
"""Each parameter value the texts give in prose, where the schema that takes it is."""


@pytest.mark.parametrize("setting", SETTINGS, ids=[s.phrase for s in SETTINGS])
def test_each_value_a_text_gives_a_parameter_is_one_its_schema_takes(setting: Setting) -> None:
    assert setting.phrase in " ".join(setting.text.split())
    schema = _spec(setting.role, setting.tool).parameters
    target = at_path(schema, *setting.path)
    assert problems(setting.value, target, schema.get("$defs", {})) == []
