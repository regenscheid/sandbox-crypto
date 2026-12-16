# SPDX-License-Identifier: MIT
"""The manager's client for control's manager listener: ``/health`` and credential issue,
the runtime's and each connector project's (docs/specs/connector-sandboxes.md, CS-10), and
the managed connectors the manager follows (``GET /managed/connectors``,
docs/specs/managed-connectors-and-skills.md, MC-25).

It speaks HTTPS verified against the control CA, follows no redirect, sends the
manager's bearer token (reread from its file on every call, so the Secret can rotate),
and reads at most a few KiB of any answer. Control chooses every value it issues; the
client only names a request ID, which the manager journals before calling so that a
retry after a crash replays it (KRB-7, docs/specs/orchestrator-confinement.md).
"""

from __future__ import annotations

import http.client
import json
import re
import ssl
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from pydantic import Field, TypeAdapter, ValidationError

from sandbox_science.contracts.managed_connectors import ManagedConnectors
from sandbox_science.contracts.model import Contract
from sandbox_science.contracts.oauth import (
    CallsAnswer,
    CallsAsked,
    ConnectionReport,
    ManagedConnections,
    Reported,
)
from sandbox_science.contracts.sealing import CredentialReport, ManagedCredentials
from sandbox_science.launcher.config import LauncherError, ReportRefusedError

_ANSWER_BYTES = 4096
_MANAGED_BYTES = 1024 * 1024
"""The managed connectors' answer: 64 servers, 32 projects, well within."""
_REQUEST = re.compile(r"[0-9a-f]{32}")


class ControlError(LauncherError):
    """Control could not be reached, or answered something the manager cannot use."""


class SupersededError(ControlError):
    """410: the request is older than control's latest, or its values are no longer
    current. Only a new request gets credentials."""


class OccupiedError(ControlError):
    """409: control revoked the token, but a runtime is still connected or draining;
    the same request is retried once it has gone."""


class Issued(Contract):
    """A generation and token control minted for one request."""

    generation: str = Field(pattern=r"^runtime-[0-9a-f]{24}$")
    token: str = Field(pattern=r"^[0-9a-f]{64}$", repr=False)


class ConnectorIssued(Contract):
    """A connector project's token control minted for one request; none for a project that
    gets no server, which control registers with none."""

    project: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
    token: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$", repr=False)


class PendingFetch(Contract):
    """An open fetch as control gives it to its owner: the source's origin, ref and path."""

    fetch: int = Field(ge=1)
    source: str = Field(pattern=r"^[a-z0-9-]{1,64}$")
    origin: str = Field(min_length=1, max_length=4096)
    ref: str | None = Field(default=None, max_length=200)
    path: str | None = Field(default=None, max_length=1024)


_PENDING = TypeAdapter(list[PendingFetch])
_FETCHES_BYTES = 1024 * 1024
_CREDENTIALS_BYTES = 4 * 1024 * 1024
"""What the registrar has to do: 64 envelopes, well within."""
_RESULT_WAIT = 300.0
"""Seconds control may take to check and import a fetch's result before it answers."""


class Health(Contract):
    """What the manager reads from control's ``/health``."""

    ready: bool
    runtime_connected: bool
    runtime_ready: bool
    runtime_draining: bool
    control_instance: str | None = Field(default=None, min_length=1, max_length=128)

    @property
    def occupied(self) -> bool:
        return self.runtime_connected or self.runtime_draining


def _token(path: Path) -> str:
    try:
        found = path.stat()
        if not stat.S_ISREG(found.st_mode) or found.st_size > 4096:
            raise ControlError("the manager token is not a small regular file")
        token = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ControlError(f"cannot read the manager token: {exc.strerror}") from None
    if len(token) < 32 or any(not 33 <= ord(char) <= 126 for char in token):
        raise ControlError("the manager token has an invalid shape")
    return token


class ControlClient:
    """Control's manager listener at ``url`` (``https://<control Service>:8444``)."""

    def __init__(self, url: str, *, ca_file: Path, token_file: Path, timeout: float = 10) -> None:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname is None:
            raise LauncherError("control's manager listener needs an https URL")
        self.host, self.port = parsed.hostname, parsed.port
        self.ca_file, self.token_file, self.timeout = ca_file, token_file, timeout

    def _call(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        *,
        kind: str = "application/json",
        answer: int = _ANSWER_BYTES,
        token: bool = False,
        wait: float | None = None,
    ) -> tuple[int, object]:
        tls = ssl.create_default_context(cafile=str(self.ca_file))
        connection = http.client.HTTPSConnection(
            self.host, self.port, timeout=wait or self.timeout, context=tls
        )
        headers = {"Accept": "application/json"}
        if body is not None or token or path.startswith("/managed/"):
            headers["Authorization"] = "Bearer " + _token(self.token_file)
        if body is not None:
            headers["Content-Type"] = kind
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            data = response.read(answer + 1)
        except (OSError, http.client.HTTPException) as exc:
            raise ControlError(f"control's manager listener is unreachable: {exc}") from None
        finally:
            connection.close()
        if len(data) > answer:
            raise ControlError("control's answer exceeded its byte bound")
        try:
            value: object = json.loads(data) if data else None
        except ValueError:
            value = None
        return response.status, value

    def health(self) -> Health:
        """Control's health on the manager listener."""
        status, value = self._call("GET", "/health")
        if status != 200:
            raise ControlError(f"control's health answered HTTP {status}")
        try:
            return Health.model_validate(_known(value, Health.model_fields))
        except ValidationError:
            raise ControlError("control's health is not one the manager understands") from None

    def issue(self, request: str) -> Issued:
        """The generation and token for ``request``, or the refusal as an exception."""
        if not _REQUEST.fullmatch(request):
            raise ValueError("a credentials request ID is 32 lowercase hex digits")
        body = json.dumps({"request": request}).encode()
        status, value = self._call("POST", "/runtime/credentials", body)
        if status == 200:
            try:
                return Issued.model_validate(value)
            except ValidationError:
                raise ControlError("control issued malformed credentials") from None
        said = _message(value)
        if status == 410:
            raise SupersededError("control superseded the credentials request" + said)
        if status == 409:
            raise OccupiedError("a runtime still holds control's connection" + said)
        if status == 404:
            raise ControlError("control refused the manager's token")
        raise ControlError(f"control answered the credentials request with HTTP {status}" + said)

    def managed_connectors(self) -> ManagedConnectors:
        """The managed connectors as control answers them now (MC-25), checked."""
        status, value = self._call("GET", "/managed/connectors", answer=_MANAGED_BYTES)
        if status != 200:
            raise ControlError(f"control answered the managed connectors with HTTP {status}")
        try:
            return ManagedConnectors.model_validate(value)
        except ValidationError:
            raise ControlError(
                "control's managed connectors are not ones the manager reads"
            ) from None

    def issue_connector(
        self,
        request: str,
        project: str,
        servers: tuple[str, ...],
        left_out: Mapping[str, str] | None = None,
        policy: str | None = None,
    ) -> ConnectorIssued:
        """``project``'s connector token for ``request``, registered with ``servers`` and why
        each other server is left out (MC-15), or the refusal as an exception. Never
        refused as occupied: it supersedes the project's last token at once (CS-10)."""
        if not _REQUEST.fullmatch(request):
            raise ValueError("a credentials request ID is 32 lowercase hex digits")
        asked = {
            "request": request,
            "project": project,
            "servers": list(servers),
            "left_out": dict(left_out or {}),
            "policy": policy,
        }
        body = json.dumps(asked)
        status, value = self._call("POST", "/connectors/credentials", body.encode())
        if status == 200:
            try:
                issued = ConnectorIssued.model_validate(value)
            except ValidationError:
                raise ControlError("control issued a malformed connector token") from None
            if issued.project != project or (issued.token is None) != (not servers):
                raise ControlError("control issued a token for another connector")
            return issued
        said = _message(value)
        if status == 410:
            raise SupersededError("control superseded the connector's token request" + said)
        if status == 404:
            raise ControlError("control refused the manager's token, or issues no connector's")
        raise ControlError(
            f"control answered project {project}'s connector token request with HTTP {status}"
            + said
        )

    def unregister_connector(self, request: str, project: str) -> None:
        """``project`` unregistered under ``request``: its registration and token removed at
        once, so that its connector is down until the next issue, never left out by its
        policy (CS-34); or the refusal as an exception."""
        if not _REQUEST.fullmatch(request):
            raise ValueError("a credentials request ID is 32 lowercase hex digits")
        body = json.dumps({"request": request, "project": project})
        status, value = self._call("POST", "/connectors/unregister", body.encode())
        if status == 200:
            if not isinstance(value, dict) or cast(dict[str, object], value).get("project") != (
                project
            ):
                raise ControlError("control unregistered another connector")
            return
        said = _message(value)
        if status == 410:
            raise SupersededError("control superseded the connector's unregister" + said)
        if status == 404:
            raise ControlError("control refused the manager's token, or issues no connector's")
        raise ControlError(
            f"control answered project {project}'s connector unregister with HTTP {status}" + said
        )

    def credentials(self) -> ManagedCredentials:
        """The credentials pending and the providers to delete (MC-20): envelopes only the
        registrar's key opens, never a value."""
        status, value = self._call(
            "GET", "/managed/credentials", answer=_CREDENTIALS_BYTES, token=True
        )
        if status != 200:
            raise ControlError(
                f"control answered the credentials with HTTP {status}" + _message(value)
            )
        try:
            return ManagedCredentials.model_validate(value)
        except ValidationError:
            raise ControlError("control's credentials are not ones the manager reads") from None

    def credential_report(self, server: str, report: CredentialReport) -> None:
        """Tell control the registrar's outcome for ``server``'s credential."""
        body = report.model_dump_json().encode()
        status, value = self._call("POST", f"/managed/credentials/{server}", body)
        if status != 200:
            raise ControlError(
                f"control answered {server}'s credential outcome with HTTP {status}"
                + _message(value)
            )

    def connections(self) -> ManagedConnections:
        """What the registrar has to do of the ``oauth`` connections (MC-52): an exchange's
        verifier and code sealed to the registrar's key, never a value."""
        status, value = self._call(
            "GET", "/managed/connections", answer=_CREDENTIALS_BYTES, token=True
        )
        if status != 200:
            raise ControlError(
                f"control answered the connections with HTTP {status}" + _message(value)
            )
        try:
            return ManagedConnections.model_validate(value)
        except ValidationError:
            raise ControlError("control's connections are not ones the manager reads") from None

    def connection_report(self, server: str, report: ConnectionReport) -> None:
        """Tell control what an auth job or the refresh's watch came to for ``server``."""
        body = Reported(report=report).model_dump_json().encode()
        status, value = self._call("POST", f"/managed/connections/{server}", body)
        if status == 409:
            raise ReportRefusedError(
                f"control refused {server}'s connection report (409)" + _message(value)
            )
        if status != 200:
            raise ControlError(
                f"control answered {server}'s connection report with HTTP {status}"
                + _message(value)
            )

    def calls(self, server: str, asked: CallsAsked) -> CallsAnswer:
        """Pause or resume ``server``'s new calls (MC-57): its requests in flight."""
        body = asked.model_dump_json().encode()
        status, value = self._call("POST", f"/managed/connections/{server}/calls", body)
        if status != 200:
            raise ControlError(f"control answered {server}'s pause with HTTP {status}")
        try:
            return CallsAnswer.model_validate(value)
        except ValidationError:
            raise ControlError("control's answer to a pause is not one taken") from None

    def fetches(self) -> list[PendingFetch]:
        """The open fetches of the managed skill sources, oldest first (MC-36)."""
        status, value = self._call("GET", "/managed/fetches", answer=_FETCHES_BYTES, token=True)
        if status != 200:
            raise ControlError(f"control answered the fetches with HTTP {status}" + _message(value))
        try:
            return _PENDING.validate_python(value)
        except ValidationError:
            raise ControlError("control's fetches are not ones the manager understands") from None

    def fetch_state(self, fetch: int, state: str, reason: str = "") -> None:
        """Tell control a fetch runs, waits for the helper policy, or failed, with why."""
        body = json.dumps({"state": state, "reason": reason[:2000]}).encode()
        status, value = self._call("POST", f"/managed/fetches/{fetch}/state", body)
        if status != 200:
            raise ControlError(
                f"control answered fetch {fetch}'s state with HTTP {status}" + _message(value)
            )

    def fetched(self, fetch: int, result: bytes) -> str:
        """Hand control a fetch sandbox's result, which it checks against the commit before
        it keeps anything (MC-37); the fetch's state then, ``done`` or ``failed``."""
        path = f"/managed/fetches/{fetch}/result"
        status, value = self._call(
            "POST", path, result, kind="application/octet-stream", wait=_RESULT_WAIT
        )
        if status != 200 or not isinstance(value, dict):
            raise ControlError(
                f"control answered fetch {fetch}'s result with HTTP {status}" + _message(value)
            )
        return str(cast(dict[str, object], value).get("state"))


def _known(value: object, fields: object) -> dict[str, object]:
    """``value``'s keys that ``fields`` names; the health carries others the manager
    does not use."""
    if not isinstance(value, dict):
        return {}
    found = cast(dict[str, object], value)
    return {key: found[key] for key in cast(dict[str, object], fields) if key in found}


def _message(value: object) -> str:
    if isinstance(value, dict):
        message = cast(dict[str, object], value).get("message")
        if isinstance(message, str) and message:
            return ": " + message[:200]
    return ""
