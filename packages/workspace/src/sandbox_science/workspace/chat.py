# SPDX-License-Identifier: MIT
"""Chat with a session's main agent: the user's messages and a run's events.

The workspace writes and reads the run service's records in the control store
(docs/specs/run-service.md, RS-2, RS-15); it starts no run itself. Routes:

- ``POST …/sessions/{session}/messages`` with ``{"message_id", "text", "question_id"}``
  queues a message for the session's run (RS-4). The same ID with the same text answers
  the message already written, so a retried write is safe. While the run that holds the
  session waits for the user's answer to a question, the message answers the oldest such
  question in the user's own words instead, and the answer names the question rather
  than a message (PD-23). The message's author is the request's user, as the workspace
  names its logins (identity.py); the run reads it as the user's, whoever sent it.
  ``question_id`` is the question the page showed the message
  would answer, or null (or left out) when it showed none: another is a conflict
  (``question_changed``), and nothing is written.
- ``GET …/sessions/{session}/messages?after=N`` lists the session's messages with their
  state, the run that holds the session, if one does, and whether the run service is
  running (RS-3): without it, a message waits. While a message is queued, no run holds
  the session and the service is running, the listing also says what the worker's record
  of the session's environment is, since the first run of a project waits for its sandbox
  to be made (``creating``), which takes a minute or more. It also lists the session's
  work requests held for the user (``requests``), as its held messages are.
- ``POST …/sessions/{session}/messages/{message}/resend`` with ``{}`` sends a held message
  again, once, as fresh input: the user's message once more, not one to finish.
  ``…/discard`` with ``{}`` drops it instead, so that nothing sends it, and also drops a
  queued message that waits for the model service. Each is for a held message that the
  session's Resume would not send now: a Stop's hold, a hold no research work was offered
  (``release`` ``send_again``), or one whose unfinished research the Resume would not
  continue now, which either stops (``stops_research``). One the Resume sends
  (``tree_resume``) is refused, a conflict with the reason ``tree_resume``, and so is one a
  response consumed. Asking again answers the message as it is (RS-11, RS-12).
- ``POST …/sessions/{session}/requests/{request}/resend`` and ``…/discard`` with ``{}`` do
  the same for a held work request (RS-6b, RS-12).
- ``POST …/sessions/{session}/resume`` with ``{}`` resumes unfinished research work, or,
  when none waits, queues the held messages again and sends the held work requests again,
  a stopped tree's among them, but never what unfinished work was offered, which only its
  tree's Resume sends (RS-12). Optional ``root`` selects its tree;
  ``reasoning_effort`` plus an explicit operator ``reason`` audits effort changes, with the
  request's user as their operator, for new attempts only, preserving aliases, API kinds
  and original blueprints.
- ``POST …/sessions/{session}/runs/{run}/cancel`` with ``{}`` asks the run service to
  cancel the run (RS-11).
- ``POST …/sessions/{session}/stop`` with ``{}`` stops the session's research, which always
  ends its retries (D100, the owner's decision of 2026-12-15): it cancels the run that
  holds the session, blocks a queued Resume, the user's or automatic recovery's, and stops
  the current unfinished tree, so that no automatic retry starts it again, whether one is
  queued or waits for its backoff, with every tree that waits for the model service and
  every tree a Resume was refused for good. Input waiting to be retried is held for the
  user, and only the user sends it again: a new message is answered on its own (RS-11).
  The answer says what it did (``SessionStop``). A run started from the command line is
  not ended by it: it stops where it runs.
- ``POST …/sessions/{session}/research/{root}/stop`` with ``{}`` stops that research alone,
  as the recovery card offers it once its latest Resume failed: its unfinished works, a
  queued Resume of it, and the queued input its runs were offered, which is held for the
  user. It cancels no run and stops no other research; while a run of it holds the
  session, it is refused (409, ``running``).
- ``GET …/sessions/{session}/runs/{run}/events?after=N&limit=M`` reads a run's events by
  cursor, with the run's state: ``active`` while it holds the session, ``ended`` once its
  ``stopped`` event is written, and ``interrupted`` otherwise (RS-12).
- ``GET …/sessions/{session}/questions`` lists the session's latest questions to the
  user, open and closed, oldest first, with the run that holds the session (PD-26);
  with ``?state=open``, its open questions only.
- ``POST …/sessions/{session}/questions/{question}/answer`` with ``{"kind", "picked",
  "text"}`` answers an open question: options picked, the user's own words, the agent to
  decide, or a cancel (PD-23). The same answer again is the answer already given. An
  answer to an open question whose run no longer holds the session is refused, a
  conflict with the reason ``run_ended``: no one would read it, and it can be sent as a
  chat message instead.
"""

from __future__ import annotations

import asyncio
from typing import Final, Literal, cast

from aiohttp import web
from pydantic import Field, TypeAdapter, ValidationError

from sandbox_science.contracts import Contract, EnvironmentState, ErrorKind, Identifier
from sandbox_science.orchestrator.continuity.effort import ResumeRequest
from sandbox_science.orchestrator.continuity.records import WorkRecords
from sandbox_science.orchestrator.documents.annotations import (
    Annotations,
    HeldRequest,
    SettledRequest,
)
from sandbox_science.orchestrator.projects import ProjectError
from sandbox_science.orchestrator.questions import MAX_ANSWER, Answer, Question, Questions
from sandbox_science.orchestrator.runstate import (
    LEASE_SECONDS,
    PAGE,
    ChatMessage,
    RunEvent,
    RunLease,
    RunState,
)
from sandbox_science.orchestrator.runtree import RunTrees
from sandbox_science.orchestrator.worker_client import WorkerAPIError

from . import recovery_controls, uploads
from .context import (
    CONTEXT,
    WorkspaceContext,
    identifier,
    json_answer,
    json_body,
    session_record,
)
from .identity import operator
from .requests import dumps

PATH: Final = "/api/v0/projects/{project}/sessions/{session}"
MAX_HELD_REQUESTS: Final = 100
"""The most held work requests a message listing carries."""
_IDENTIFIER: Final = TypeAdapter[str](Identifier)


class MessageAnswer(Contract):
    """A message as written, or the question it answered, and the run that holds the
    session, if one does."""

    message: ChatMessage | None
    question: Question | None = None
    """The question the message answered, instead of being queued."""
    run: RunLease | None


class QuestionListing(Contract):
    """A session's latest questions to the user, oldest first, and the run that holds
    the session: a message the user writes answers its oldest open question."""

    questions: list[Question]
    run: RunLease | None


class QuestionAnswer(Contract):
    question: Question


class MessageListing(Contract):
    messages: list[ChatMessage]
    run: RunLease | None
    service: bool
    """Whether the run service is running: without it, messages wait."""
    environment: EnvironmentState | None = None
    """The worker's record of the session's environment, read only while a message is
    queued, no run holds the session and the service is running: what the message waits
    on before its run starts. ``None`` otherwise, and when the worker does not say."""
    requests: list[HeldRequest] = Field(default_factory=list[HeldRequest])
    """The session's work requests held for the user, as its held messages are: at most
    ``MAX_HELD_REQUESTS``, oldest first (RS-6b, RS-12)."""


class Requested(Contract):
    """A resume or a cancel, written for the run service."""

    requested: bool
    resume_request: str | None = None
    resumed: int = 0
    """The held messages queued again, and held work requests sent again, for a resume."""


class EventPage(Contract):
    """A page of a run's events, and the run's state now."""

    state: Literal["active", "ended", "interrupted"]
    events: list[RunEvent]


def add_routes(app: web.Application) -> None:
    recovery_controls.add_routes(app)
    app.router.add_get(PATH + "/messages", listed)
    app.router.add_post(PATH + "/messages", post)
    app.router.add_post(PATH + "/messages/{message}/resend", resend)
    app.router.add_post(PATH + "/messages/{message}/discard", discard)
    app.router.add_post(PATH + "/requests/{request}/resend", resend_request)
    app.router.add_post(PATH + "/requests/{request}/discard", discard_request)
    app.router.add_get(PATH + "/runs/{run}/events", events)
    app.router.add_post(PATH + "/resume", resume)
    app.router.add_post(PATH + "/runs/{run}/cancel", cancel)
    app.router.add_post(PATH + "/stop", stop)
    app.router.add_post(PATH + "/research/{root}/stop", stop_research)
    app.router.add_get(PATH + "/questions", questions)
    app.router.add_post(PATH + "/questions/{question}/answer", answer)


def _scope(request: web.Request) -> tuple[str, str]:
    project, session = identifier(request, "project"), identifier(request, "session")
    return project, session


def _cursor(
    request: web.Request, name: str, default: int, top: int, *, most: str | None = None
) -> int:
    """A query number from 0 to ``top``; a refusal says the largest it accepts, and with
    ``most``, what that bound is."""
    raw = request.query.get(name)
    if raw is None:
        return default
    if not raw.isdigit() or not 0 <= int(raw) <= top:
        bound = f"; {top} is the most {most}" if most is not None else ""
        raise ProjectError(
            ErrorKind.INVALID_REQUEST,
            f"{name} is a whole number from 0 to {top}, got {raw[:20]!r}{bound}",
        )
    return int(raw)


async def post(request: web.Request) -> web.Response:
    project, session = _scope(request)
    body = await json_body(request, "message")
    fields = cast(dict[str, object], body) if isinstance(body, dict) else {}
    if (
        not {"message_id", "text"}
        <= set(fields)
        <= {"message_id", "text", "question_id", "attachments"}
    ):
        raise ProjectError(
            ErrorKind.INVALID_REQUEST, "a message is {message_id, text, question_id}"
        )
    message_id, text = fields["message_id"], fields["text"]
    answers = fields.get("question_id")
    if answers is not None:
        try:
            answers = _IDENTIFIER.validate_python(answers, strict=True)
        except ValidationError:
            raise ProjectError(ErrorKind.INVALID_REQUEST, "invalid question_id") from None
    try:
        message_id = _IDENTIFIER.validate_python(message_id, strict=True)
    except ValidationError:
        raise ProjectError(ErrorKind.INVALID_REQUEST, "invalid message_id") from None
    if not isinstance(text, str):
        raise ProjectError(ErrorKind.INVALID_REQUEST, "a message's text is a string")
    context = request.app[CONTEXT]
    files = await asyncio.to_thread(
        uploads.attachments, context, project, session, fields.get("attachments", [])
    )
    text = uploads.message_text(text, files)
    if len(text.encode()) > 65536:
        raise ProjectError(
            ErrorKind.INVALID_REQUEST, "message and attachment manifest exceed 64 KiB"
        )
    if answers is not None and len(text.strip()) > MAX_ANSWER:
        raise ProjectError(
            ErrorKind.INVALID_REQUEST, "answer and attachments exceed 16000 characters"
        )
    replay = await asyncio.to_thread(
        RunState(context.writer).replay_message, project, session, message_id, text
    )
    if replay is None:
        await uploads.deliver(context, project, session, files)

    def write() -> str:
        session_record(context.projects, project, session)
        state = RunState(context.writer)
        found = state.say(
            project, session, message_id, text, author=operator(request), answers=answers
        )
        written = MessageAnswer(
            message=found if isinstance(found, ChatMessage) else None,
            question=found if isinstance(found, Question) else None,
            run=state.lease(project, session),
        )
        return dumps(written.model_dump(mode="json"))

    return json_answer(await asyncio.to_thread(write))


async def resend(request: web.Request) -> web.Response:
    """The user's Send again of a held message (RS-11, RS-12)."""
    return await _settle(request, "resend")


async def discard(request: web.Request) -> web.Response:
    """The user's Discard of a held message (RS-11, RS-12)."""
    return await _settle(request, "discard")


async def _settle(request: web.Request, action: Literal["resend", "discard"]) -> web.Response:
    project, session = _scope(request)
    message_id = identifier(request, "message")
    await _empty(request, action)
    context = request.app[CONTEXT]

    def write() -> str:
        session_record(context.projects, project, session)
        state = RunState(context.writer)
        settle = state.send_again if action == "resend" else state.discard
        found = settle(project, session, message_id)
        written = MessageAnswer(message=found, run=state.lease(project, session))
        return dumps(written.model_dump(mode="json"))

    return json_answer(await asyncio.to_thread(write))


async def resend_request(request: web.Request) -> web.Response:
    """The user's Send again of a held work request (RS-6b, RS-12)."""
    return await _settle_request(request, "resend")


async def discard_request(request: web.Request) -> web.Response:
    """The user's Discard of a held work request (RS-6b, RS-12)."""
    return await _settle_request(request, "discard")


async def _settle_request(
    request: web.Request, action: Literal["resend", "discard"]
) -> web.Response:
    project, session = _scope(request)
    request_id = identifier(request, "request")
    await _empty(request, action)
    context = request.app[CONTEXT]

    def write() -> str:
        session_record(context.projects, project, session)
        found: SettledRequest = Annotations(context.writer).settle(
            project, session, request_id, action
        )
        return dumps(found.model_dump(mode="json"))

    return json_answer(await asyncio.to_thread(write))


async def listed(request: web.Request) -> web.Response:
    project, session = _scope(request)
    after = _cursor(request, "after", 0, 2**62)
    context = request.app[CONTEXT]

    def read() -> tuple[MessageListing, str]:
        found = session_record(context.projects, project, session)
        state = RunState(context.documents)
        listing = MessageListing(
            messages=state.messages(project, session, after=after),
            run=state.lease(project, session),
            service=state.service_running(),
            requests=Annotations(context.documents).held(project, session)[:MAX_HELD_REQUESTS],
        )
        # Read only: a held item a response consumed is listed with no release, which the
        # chat shows as answered; the run service's looks deliver it (RS-9).
        return listing, found.environment_id

    listing, environment = await asyncio.to_thread(read)
    if (
        listing.service
        and listing.run is None
        and any(message.state == "queued" for message in listing.messages)
    ):
        state = await _environment_state(context, environment)
        listing = listing.model_copy(update={"environment": state})
    return json_answer(dumps(listing.model_dump(mode="json")))


async def _environment_state(
    context: WorkspaceContext, environment: str
) -> EnvironmentState | None:
    """The worker's record of ``environment``, which only reads it: no sandbox is started.
    The chat asks at every poll while a message waits, so a worker that does not answer in
    a moment, or at all, leaves the state unknown and the chat unhurried."""
    if context.worker is None:
        return None
    try:
        async with asyncio.timeout(context.timeouts.environment):
            return (await context.worker.environment(environment)).state
    except (WorkerAPIError, TimeoutError):
        return None


async def events(request: web.Request) -> web.Response:
    project, session = _scope(request)
    run = _run_name(request)
    after = _cursor(request, "after", 0, 999999999)
    limit = _cursor(
        request,
        "limit",
        PAGE,
        PAGE,
        most="events one read returns: read on with after set to the last event's seq",
    )
    context = request.app[CONTEXT]

    def read() -> str:
        session_record(context.projects, project, session)
        state = RunState(context.documents)
        if not state.known(project, session, run):
            raise ProjectError(ErrorKind.NOT_FOUND, f"session {session!r} has no run {run!r}")
        found = state.events(project, session, run, after=after, limit=limit)
        # A delegated run holds no lease: it is active while its root holds the session.
        now = RunTrees(context.documents).state(project, session, run)
        status: Literal["active", "ended", "interrupted"] = "active" if now == "running" else now
        return dumps(EventPage(state=status, events=found).model_dump(mode="json"))

    return json_answer(await asyncio.to_thread(read))


async def _empty(request: web.Request, what: str) -> None:
    if await json_body(request, what) != {}:
        raise ProjectError(ErrorKind.INVALID_REQUEST, f"a {what} is an empty object")


def _run_name(request: web.Request) -> str:
    run = request.match_info["run"]
    if not 1 <= len(run.encode()) <= 256:
        raise ProjectError(ErrorKind.INVALID_REQUEST, "invalid run name")
    return run


async def resume(request: web.Request) -> web.Response:
    project, session = _scope(request)
    try:
        body = ResumeRequest.model_validate(await json_body(request, "resume"))
    except ValidationError as error:
        raise ProjectError(ErrorKind.INVALID_REQUEST, error.errors()[0]["msg"][:300]) from None
    context = request.app[CONTEXT]

    def write() -> str:
        session_record(context.projects, project, session)
        recovery = WorkRecords(context.writer).request(
            project, session, body.root, effort=body.effort(), operator=operator(request)
        )
        # Durable tree claims admit only their own inputs atomically. Global legacy
        # requeue here could release another tree's or a stopped branch's messages.
        resumed = (
            RunState(context.writer).resume(project, session)
            + Annotations(context.writer).resume(project, session)
            if recovery is None
            else 0
        )
        return dumps(
            Requested(requested=True, resumed=resumed, resume_request=recovery).model_dump(
                mode="json"
            )
        )

    return json_answer(await asyncio.to_thread(write))


async def cancel(request: web.Request) -> web.Response:
    project, session = _scope(request)
    run = _run_name(request)
    await _empty(request, "cancel")
    context = request.app[CONTEXT]

    def write() -> str:
        session_record(context.projects, project, session)
        RunState(context.writer).cancel(project, session, run)
        return dumps(Requested(requested=True).model_dump(mode="json"))

    return json_answer(await asyncio.to_thread(write))


async def stop(request: web.Request) -> web.Response:
    project, session = _scope(request)
    await _empty(request, "stop")
    context = request.app[CONTEXT]

    def write() -> str:
        session_record(context.projects, project, session)
        stopped = WorkRecords(context.writer).stop_session(project, session)
        return dumps(stopped.model_dump(mode="json"))

    return json_answer(await asyncio.to_thread(write))


async def stop_research(request: web.Request) -> web.Response:
    """The user's Stop of one research of the session alone (RS-11, RS-12)."""
    project, session = _scope(request)
    root = request.match_info["root"]
    if not 1 <= len(root.encode()) <= 256:
        raise ProjectError(ErrorKind.INVALID_REQUEST, "invalid research root")
    await _empty(request, "stop")
    context = request.app[CONTEXT]

    def write() -> str:
        session_record(context.projects, project, session)
        stopped = WorkRecords(context.writer).stop_research(
            project, session, root, lease_seconds=LEASE_SECONDS
        )
        return dumps(stopped.model_dump(mode="json"))

    return json_answer(await asyncio.to_thread(write))


async def questions(request: web.Request) -> web.Response:
    project, session = _scope(request)
    state = request.query.get("state")
    if state not in (None, "open"):
        raise ProjectError(ErrorKind.INVALID_REQUEST, "state is open, or left out")
    context = request.app[CONTEXT]

    def read() -> str:
        session_record(context.projects, project, session)
        store = Questions(context.documents)
        listing = QuestionListing(
            questions=store.open(project, session)
            if state == "open"
            else store.listed(project, session),
            run=RunState(context.documents).lease(project, session),
        )
        return dumps(listing.model_dump(mode="json"))

    return json_answer(await asyncio.to_thread(read))


async def answer(request: web.Request) -> web.Response:
    project, session = _scope(request)
    question_id = identifier(request, "question")
    body = await json_body(request, "answer")
    try:
        given = Answer.model_validate(body)
    except ValidationError:
        raise ProjectError(
            ErrorKind.INVALID_REQUEST,
            'an answer is {"kind", "picked", "text"}: kind picked, free, decide or cancel',
        ) from None
    context = request.app[CONTEXT]

    def write() -> str:
        session_record(context.projects, project, session)
        live_after = RunState(context.writer).live_after()
        answered = Questions(context.writer).answer(
            project, session, question_id, given, live_after=live_after
        )
        return dumps(QuestionAnswer(question=answered).model_dump(mode="json"))

    return json_answer(await asyncio.to_thread(write))
