# SPDX-License-Identifier: MIT
"""The research sandboxes the worker made for the launcher's projects.

The launcher asks the worker about them with a client token of its own, which the
worker limits to the config's projects. It never sees or stops another project's
sandbox, or one the worker did not make.

``down``, and Ctrl-C or SIGTERM to ``up``, suspend them before the worker stops, through
the worker's own suspension (``POST /v1/environments/{id}/suspend``, the same steps as
``suspend_after``). A suspended sandbox keeps its files and installed tools, and the
next use starts it again. One in use, such as one running a background job, keeps
running, and the launcher says so.

The launcher keeps the last list it got in ``sandboxes.json``. It refreshes the list
while it runs, so that ``status`` can name the sandboxes when the worker is down, and
ask OpenShell whether each one runs; ``status`` itself never writes it. Every
environment listed is asked to suspend, even one listed as suspended: the worker
records ``stopped`` before the stop runs, and answers from the sandbox's real phase.

The client sends and checks the worker API's protocol version, as the harness's does
(docs/COMPATIBILITY.md).
"""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import json
import ssl
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from concurrent.futures import Executor
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from pydantic import ValidationError

from sandbox_science.contracts.classifications import RuntimeClassifications
from sandbox_science.contracts.worker import PROTOCOL_HEADER, PROTOCOL_VERSION

from .config import LauncherConfig, LauncherError
from .mcp import OpenShell
from .state import Layout, write_private

SUSPEND_TIMEOUT = 180.0
"""Seconds one sandbox's suspension may take before it counts as failed."""
LIST_TIMEOUT = 30.0
BIND_TIMEOUT = 30.0
REFRESH = 30.0
"""Seconds between the lists ``up`` keeps while it runs."""
SHOWN = {"ready": "running", "stopped": "suspended", "creating": "being created"}
PHASES = {"Ready": "running", "Stopped": "suspended"}


@dataclass(frozen=True)
class Sandbox:
    environment: str
    project: str
    sandbox: str
    state: str
    """As the worker or OpenShell last said: running, suspended, being created or gone."""


class WorkerNotFoundError(LauncherError):
    """The worker answered 404: it has no such object for this client."""


class WorkerUnreachableError(LauncherError):
    """The worker did not answer, or its answer was cut short: it is away, not refusing."""


class WorkerApi:
    """The worker's environment routes, with the launcher's own client token."""

    def __init__(
        self,
        url: str,
        token_file: Path,
        ca_file: Path | None = None,
        *,
        executor: Executor | None = None,
    ) -> None:
        self.url = url
        self.token_file = token_file
        self.executor = executor
        """The threads its calls run in: the event loop's default ones unless given."""
        # The worker is on loopback, or a cluster Service: never through a proxy the
        # environment names. Over TLS it is verified against the deployment's own CA.
        handlers: list[urllib.request.BaseHandler] = [urllib.request.ProxyHandler({})]
        if ca_file is not None:
            context = ssl.create_default_context(cafile=str(ca_file))
            handlers.append(urllib.request.HTTPSHandler(context=context))
        self._opener = urllib.request.build_opener(*handlers)

    def _call(
        self, method: str, path: str, timeout: float, body: dict[str, str] | None = None
    ) -> dict[str, Any]:
        try:
            token = self.token_file.read_text(encoding="utf-8").strip()
            headers = {"Authorization": f"Bearer {token}", PROTOCOL_HEADER: str(PROTOCOL_VERSION)}
            if body is not None:
                headers["Content-Type"] = "application/json"
            request = urllib.request.Request(  # noqa: S310 - the worker's own http(s) URL
                self.url + path,
                method=method,
                data=json.dumps(body).encode()
                if body is not None
                else (b"" if method == "POST" else None),
                headers=headers,
            )
            with self._opener.open(request, timeout=timeout) as response:
                spoken = response.headers.get(PROTOCOL_HEADER)
                if spoken != str(PROTOCOL_VERSION):
                    raise LauncherError(
                        f"version mismatch: the worker reports protocol {spoken!r}, the "
                        f"launcher speaks protocol {PROTOCOL_VERSION}; upgrade them together"
                    )
                return cast(dict[str, Any], json.loads(response.read()))
        except urllib.error.HTTPError as error:
            try:
                said = json.loads(error.read())["error"]["message"]
            except (ValueError, KeyError, TypeError):
                said = f"status {error.code}"
            refusal = WorkerNotFoundError if error.code == 404 else LauncherError
            raise refusal(f"the worker refused {method} {path}: {said}") from None
        except (OSError, ValueError) as error:
            reason = getattr(error, "reason", error)
            raise WorkerUnreachableError(
                f"the worker did not answer {method} {path}: {reason}"
            ) from None
        except http.client.HTTPException as error:
            # An answer cut short, or none parsed (IncompleteRead, RemoteDisconnected...).
            raise WorkerUnreachableError(
                f"the worker did not answer {method} {path}: {type(error).__name__}: {error}"
            ) from None

    async def _run(self, call: Callable[..., dict[str, Any]], *args: Any) -> dict[str, Any]:
        if self.executor is None:
            return await asyncio.to_thread(call, *args)
        return await asyncio.get_running_loop().run_in_executor(self.executor, call, *args)

    async def sandboxes(self) -> list[Sandbox]:
        listed = await self._run(self._call, "GET", "/v1/environments", LIST_TIMEOUT)
        return [_sandbox(item) for item in cast(list[dict[str, Any]], listed["environments"])]

    async def suspend(self, environment: str) -> tuple[bool, Sandbox]:
        """Whether the environment's sandbox is stopped now, and what the worker says of it."""
        path = f"/v1/environments/{environment}/suspend"
        result = await self._run(self._call, "POST", path, SUSPEND_TIMEOUT)
        return result["suspended"] is True, _sandbox(cast(dict[str, Any], result["environment"]))

    async def bind_connector(self, project: str, sandbox_id: str, policy: str) -> str:
        """Bind a project's connector sandbox to ``policy``, the revision its fence was
        compiled from, which the worker refuses (``conflict``) when it is no longer the
        project's revision in force (docs/specs/connector-sandboxes.md, CS-5)."""
        bound = await self._run(
            self._call,
            "POST",
            "/v1/runtime-sandboxes",
            BIND_TIMEOUT,
            {
                "project_id": project,
                "sandbox_id": sandbox_id,
                "kind": "connector",
                "policy": policy,
            },
        )
        if bound.get("policy") != policy:
            raise LauncherError(f"the worker bound {sandbox_id} to another revision than {policy}")
        return policy

    async def bind_runtime(self, project: str, sandbox_id: str) -> str:
        """Bind the agent runtime's sandbox to the project's policy revision; the revision."""
        bound = await self._run(
            self._call,
            "POST",
            "/v1/runtime-sandboxes",
            BIND_TIMEOUT,
            {"project_id": project, "sandbox_id": sandbox_id},
        )
        return str(bound["policy"])

    async def runtime_classifications(
        self, project: str, servers: Sequence[str]
    ) -> RuntimeClassifications:
        """The project's classification revisions in force for ``servers``, each file as
        stored, which the runtime's fence is compiled with."""
        query = urllib.parse.urlencode([("project", project), *(("server", s) for s in servers)])
        found = await self._run(
            self._call, "GET", f"/v1/runtime-classifications?{query}", BIND_TIMEOUT
        )
        try:
            return RuntimeClassifications.model_validate(found)
        except ValidationError as exc:
            raise LauncherError(f"the worker's classifications are malformed: {exc}") from None

    async def unbind_runtime(self, sandbox_id: str) -> bool:
        """Remove a deleted runtime sandbox's binding; whether it had one."""
        path = f"/v1/runtime-sandboxes/{sandbox_id}"
        result = await self._run(self._call, "DELETE", path, BIND_TIMEOUT)
        return result["unbound"] is True


def _sandbox(info: dict[str, Any]) -> Sandbox:
    state = str(info["state"])
    return Sandbox(
        environment=str(info["environment_id"]),
        project=str(info["project_id"]),
        sandbox=str(info["sandbox"]),
        state=SHOWN.get(state, state),
    )


def remember(layout: Layout, sandboxes: list[Sandbox]) -> None:
    listed = {
        "listed_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "sandboxes": [asdict(sandbox) for sandbox in sandboxes],
    }
    write_private(layout.sandboxes, json.dumps(listed, indent=2) + "\n")


def remembered(layout: Layout) -> tuple[str, list[Sandbox]] | None:
    """When the launcher last listed the sandboxes, and what it found; None if it never did."""
    try:
        raw = cast(dict[str, Any], json.loads(layout.sandboxes.read_text(encoding="utf-8")))
        found = [Sandbox(**item) for item in cast(list[dict[str, str]], raw["sandboxes"])]
        return str(raw["listed_at"]), found
    except (OSError, ValueError, KeyError, TypeError):
        return None


async def keep_listing(api: WorkerApi, layout: Layout) -> None:
    """Refresh the remembered list until cancelled; a list that fails waits for the next."""
    while True:
        with contextlib.suppress(LauncherError):
            remember(layout, await api.sandboxes())
        await asyncio.sleep(REFRESH)


async def suspend_all(api: WorkerApi, layout: Layout) -> tuple[list[Sandbox], list[Sandbox]]:
    """Ask every listed sandbox to suspend; those it suspended that were running, and those
    that may still run."""
    listed = await api.sandboxes()

    async def one(sandbox: Sandbox) -> tuple[bool, Sandbox, Sandbox]:
        try:
            done, found = await api.suspend(sandbox.environment)
        except LauncherError:
            return False, sandbox, sandbox
        return done, sandbox, found

    outcomes = await asyncio.gather(*(one(sandbox) for sandbox in listed))
    suspended = [
        replace(found, state="suspended")
        for done, before, found in outcomes
        if done and before.state != "suspended"
    ]
    still = [replace(found, state="running") for done, _, found in outcomes if not done]
    after = {
        found.environment: replace(found, state="suspended" if done else "running")
        for done, _, found in outcomes
    }
    remember(layout, list(after.values()))
    return suspended, still


async def checked(config: LauncherConfig, known: list[Sandbox]) -> list[Sandbox]:
    """The known sandboxes, each as OpenShell says it is now; LauncherError if it cannot say."""
    openshell = OpenShell(config)

    async def one(sandbox: Sandbox) -> Sandbox:
        found = await openshell.sandbox(sandbox.sandbox)
        if found is None:
            return replace(sandbox, state="gone")
        phase = str(found.get("phase"))
        return replace(sandbox, state=PHASES.get(phase, phase.lower()))

    return list(await asyncio.gather(*(one(sandbox) for sandbox in known)))


def describe(sandboxes: list[Sandbox]) -> str:
    return ", ".join(f"{sandbox.sandbox} ({sandbox.environment})" for sandbox in sandboxes)


@dataclass
class Outcome:
    """What stopping did to the research sandboxes, for ``up`` and ``down`` to say."""

    tried: bool = False
    """An explicit stop, which suspends them."""
    kept: bool = False
    """``down --keep-sandboxes``."""
    suspended: list[Sandbox] = field(default_factory=list[Sandbox])
    running: list[Sandbox] | None = None
    """Those that may still run; None when that is not known."""
    reason: str | None = None
    """Why it is not known."""

    def dumps(self) -> str:
        running = None if self.running is None else [asdict(item) for item in self.running]
        return json.dumps(
            {
                "tried": self.tried,
                "kept": self.kept,
                "suspended": [asdict(item) for item in self.suspended],
                "running": running,
                "reason": self.reason,
            }
        )

    @staticmethod
    def read(path: Path) -> Outcome | None:
        try:
            raw = cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))
            running = raw["running"]
            return Outcome(
                tried=bool(raw["tried"]),
                kept=bool(raw["kept"]),
                suspended=[Sandbox(**item) for item in raw["suspended"]],
                running=None if running is None else [Sandbox(**item) for item in running],
                reason=None if raw.get("reason") is None else str(raw["reason"]),
            )
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def report(self) -> int:
        """Say what happened; 1 when an explicit stop left a sandbox that may still run."""
        if self.suspended:
            print(f"suspended the research sandboxes {describe(self.suspended)}", flush=True)
        if self.running is None:
            why = self.reason or "nothing listed them"
            print(
                f"the research sandboxes were not checked, and may still be running ({why}): "
                "sandbox-science status shows them, and sandbox-science down stops them",
                flush=True,
            )
        elif self.running and self.kept:
            print(f"kept the research sandboxes {describe(self.running)} running", flush=True)
        elif self.running and self.tried:
            print(
                f"these research sandboxes may still be running: {describe(self.running)}. One "
                "in use, such as one running a background job, keeps running",
                flush=True,
            )
        elif self.running:
            print(
                f"the research sandboxes {describe(self.running)} are still running: "
                "sandbox-science down stops them",
                flush=True,
            )
        return 1 if self.tried and (self.running is None or self.running) else 0


async def at_stop(
    api: WorkerApi, layout: Layout, outcome: Outcome, hurry: asyncio.Event | None = None
) -> None:
    """Before the worker stops: suspend the sandboxes on an explicit stop, else list them.
    ``hurry`` set (a second Ctrl-C) stops waiting for the suspension."""
    if outcome.tried:
        print("suspending the research sandboxes", flush=True)
        work = asyncio.ensure_future(suspend_all(api, layout))
        waits: set[asyncio.Future[Any]] = {work}
        if hurry is not None:
            waits.add(asyncio.ensure_future(hurry.wait()))
        done, pending = await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        for waiting in pending:
            waiting.cancel()
        if work not in done:
            outcome.reason = "the launcher stopped waiting for the suspension"
            return
        try:
            outcome.suspended, outcome.running = work.result()
        except LauncherError as exc:
            outcome.reason = str(exc)
        return
    try:
        listed = await api.sandboxes()
    except LauncherError as exc:
        outcome.reason = str(exc)
        return
    remember(layout, listed)
    outcome.running = [sandbox for sandbox in listed if sandbox.state != "suspended"]


def lines(
    config: LauncherConfig, layout: Layout, listed: list[Sandbox] | None
) -> tuple[list[str], bool]:
    """``status``'s lines, from the worker's list when it gave one, else from OpenShell's
    word on the last list the launcher kept; and whether one may be running."""
    if listed is not None:
        found = listed  # status writes nothing: up's own list stays as up keeps it
        source = "as the worker says"
    else:
        known = remembered(layout)
        if known is None:
            return ["  research sandboxes: none known; the launcher has not listed any yet"], False
        try:
            found = asyncio.run(checked(config, known[1]))
        except LauncherError as exc:
            shown = (
                f"  the research sandboxes could not be checked ({exc}); as last listed, at "
                f"{known[0]}: " + (describe(known[1]) or "none")
            )
            return [shown], bool(known[1])
        source = f"as OpenShell says, of those listed at {known[0]}"
    if not found:
        return ["  research sandboxes: none"], False
    shown = [f"  research sandboxes, {source}:"] + [
        f"    {item.sandbox} ({item.environment}, project {item.project}): {item.state}"
        for item in found
    ]
    return shown, any(item.state not in ("suspended", "gone") for item in found)
