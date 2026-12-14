# SPDX-License-Identifier: MIT
"""The Kubernetes API as the runtime manager reaches it from its own Pod, for its runtime's
workspace volumes (``volumes``).

It calls as the Pod's service account, whose projected token it rereads at every call (the
kubelet rotates it), over HTTPS verified against the cluster's CA, follows no redirect and
reads at most ``MAX_ANSWER`` bytes of an answer. It reads objects and lists, a list ``PAGE``
items at a time and at most ``MAX_ITEMS`` in all, and it sends only the changes of a volume's
deletion (``kubernetes_operations.Change``), the ones the operator's cleanup sends through
``kubectl``, for real or as a dry run. What the service account may do is the bundle's RBAC
and admission policy; this client asks for nothing else.
"""

from __future__ import annotations

import http.client
import json
import re
import ssl
import stat
from pathlib import Path
from typing import Protocol, cast
from urllib.parse import quote, urlsplit

from sandbox_science.launcher.config import LauncherError
from sandbox_science.launcher.kubernetes_operations import Change

MAX_ANSWER = 32 * 1024 * 1024
"""The most bytes of one answer the client reads: a page of ``PAGE`` volumes is far less."""
PAGE = 500
"""Items asked for in one page of a list."""
MAX_ITEMS = 5000
"""The most items of one list the client reads; a longer list is refused."""
MAX_DEPTH = 64
"""The deepest an answer's JSON may nest; a Kubernetes object nests far less."""
_TOKEN_BYTES = 16 * 1024
_PATH = re.compile(r"/(?:api|apis)(?:/[A-Za-z0-9][A-Za-z0-9._-]{0,252})+")


class ClusterError(LauncherError):
    """The Kubernetes API could not be reached, refused a call, or answered what the
    manager cannot use."""


class Cluster(Protocol):
    """What the volume rules read from the cluster and send to it."""

    def get(self, path: str) -> dict[str, object] | None:
        """The object at ``path``; None when the API answers that there is none."""
        ...

    def items(self, path: str) -> list[dict[str, object]]:
        """Every item of the list at ``path``."""
        ...

    def version(self, group: str) -> str | None:
        """The served version of an API group that the cluster prefers; None when it
        serves no such group."""
        ...

    def send(self, change: Change) -> None:
        """Make one change; any refusal raises."""
        ...

    def dry_run(self, change: Change) -> tuple[int, str]:
        """What the API server answers ``change`` as a dry run (``dryRun=All``: admission
        decides it, nothing is changed): its HTTP status and the API's message, whole, for
        the caller to match; it shortens what it shows. Only a call that gets no answer
        raises."""
        ...


def _token(path: Path) -> str:
    try:
        found = path.stat()
        if not stat.S_ISREG(found.st_mode) or found.st_size > _TOKEN_BYTES:
            raise ClusterError("the service account token is not a small regular file")
        token = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ClusterError(f"cannot read the service account token: {exc.strerror}") from None
    if not token or any(not 33 <= ord(char) <= 126 for char in token):
        raise ClusterError("the service account token has an invalid shape")
    return token


def _parse(data: bytes) -> object:
    """``data`` as JSON, None when it is none. Refused when it nests deeper than ``MAX_DEPTH``:
    the parser recurses, and an answer nested far enough would end the manager's serve loop."""
    depth = 0
    quoted = escaped = False
    for byte in data:
        if quoted:
            if escaped:
                escaped = False
            elif byte == 0x5C:  # a backslash escapes the next byte
                escaped = True
            elif byte == 0x22:
                quoted = False
        elif byte == 0x22:
            quoted = True
        elif byte in (0x5B, 0x7B):
            depth += 1
            if depth > MAX_DEPTH:
                raise ClusterError(f"the Kubernetes API's answer is nested over {MAX_DEPTH} deep")
        elif byte in (0x5D, 0x7D):
            depth -= 1
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        return None


def _message(data: bytes) -> str:
    """The API's own message in an answer (a ``Status`` object's), whole; empty without one."""
    try:
        value = _parse(data)
    except ClusterError:
        return ""
    message = cast(dict[str, object], value).get("message") if isinstance(value, dict) else None
    return message if isinstance(message, str) else ""


def _said(data: bytes) -> str:
    """The API's own message in a refusal, on one line and shortened, for an error."""
    message = " ".join(_message(data).split())[:300]
    return f": {message}" if message else ""


class KubernetesApi:
    """The API server at ``url`` (``https://kubernetes.default.svc:443`` in a Pod)."""

    def __init__(self, url: str, *, token_file: Path, ca_file: Path, timeout: float = 10) -> None:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname is None:
            raise LauncherError("the Kubernetes API needs an https URL")
        self.host, self.port = parsed.hostname, parsed.port
        self.token_file, self.ca_file, self.timeout = token_file, ca_file, timeout

    def _call(
        self, method: str, path: str, body: bytes | None = None, kind: str | None = None
    ) -> tuple[int, bytes]:
        if not _PATH.fullmatch(path.partition("?")[0]):
            raise ClusterError(f"not a Kubernetes API path: {path[:200]}")
        headers = {
            "Accept": "application/json",
            "Authorization": "Bearer " + _token(self.token_file),
        }
        if body is not None and kind is not None:
            headers["Content-Type"] = kind
        try:
            tls = ssl.create_default_context(cafile=str(self.ca_file))
        except (OSError, ssl.SSLError) as exc:
            raise ClusterError(f"cannot read the cluster's CA: {exc}") from None
        connection = http.client.HTTPSConnection(
            self.host, self.port, timeout=self.timeout, context=tls
        )
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            data = response.read(MAX_ANSWER + 1)
        except (OSError, http.client.HTTPException) as exc:
            raise ClusterError(f"the Kubernetes API is unreachable: {exc}") from None
        finally:
            connection.close()
        if len(data) > MAX_ANSWER:
            raise ClusterError(f"the Kubernetes API's answer to {path[:200]} exceeded its bound")
        return response.status, data

    def get(self, path: str) -> dict[str, object] | None:
        status, data = self._call("GET", path)
        if status == 404:
            return None
        if status != 200:
            raise ClusterError(f"GET {path[:200]} answered HTTP {status}{_said(data)}")
        value = _parse(data)
        if not isinstance(value, dict):
            raise ClusterError(f"GET {path[:200]} answered no object")
        return cast(dict[str, object], value)

    def items(self, path: str) -> list[dict[str, object]]:
        found: list[dict[str, object]] = []
        token = ""
        while True:
            query = f"?limit={PAGE}" + (f"&continue={quote(token, safe='')}" if token else "")
            page = self.get(path + query)
            items = page.get("items") if page is not None else None
            if page is None or not isinstance(items, list):
                raise ClusterError(f"GET {path[:200]} answered no list")
            found.extend(
                cast(dict[str, object], item)
                for item in cast(list[object], items)
                if isinstance(item, dict)
            )
            if len(found) > MAX_ITEMS:
                raise ClusterError(f"{path[:200]} lists more than {MAX_ITEMS} items")
            metadata = page.get("metadata")
            following = (
                cast(dict[str, object], metadata).get("continue")
                if isinstance(metadata, dict)
                else None
            )
            if not isinstance(following, str) or not following:
                return found
            token = following

    def version(self, group: str) -> str | None:
        found = self.get(f"/apis/{group}")
        preferred = found.get("preferredVersion") if found is not None else None
        version = (
            cast(dict[str, object], preferred).get("version")
            if isinstance(preferred, dict)
            else None
        )
        return version if isinstance(version, str) and version else None

    def send(self, change: Change) -> None:
        status, data = self._call(change.method, change.path, change.body, _kind(change))
        if status not in (200, 202):
            raise ClusterError(f"{change.method} {change.path} answered HTTP {status}{_said(data)}")

    def dry_run(self, change: Change) -> tuple[int, str]:
        path = change.path + "?dryRun=All"
        status, data = self._call(change.method, path, change.body, _kind(change))
        return status, _message(data)


def _kind(change: Change) -> str:
    return "application/json-patch+json" if change.method == "PATCH" else "application/json"
