# SPDX-License-Identifier: MIT
"""The HTTPS requests of a managed ``oauth`` server's auth jobs
(docs/specs/managed-connectors-and-skills.md, MC-52, MC-53): what an auth sandbox runs in
Kubernetes, as ``python -I -c TEXT HOST ...``, and what the registrar's job process on a
host imports. It imports nothing but Python's own modules, since the runtime manager hands
its text to the sandbox's Python.

Each request is one JSON line on standard input, ``{"method": "GET" | "POST", "url",
"headers", "body", "limit"}``, and each answer one JSON line on standard output:
``{"status", "type", "challenge", "body"}``, or ``{"error"}`` saying why there is none.
Only ``GET`` and ``POST`` to ``https://`` URLs on port 443 of the hosts named on its
command line are made; no redirect is followed (a 3xx is the answer); at most ``limit``
bytes of a body are read, within ``TIMEOUT`` seconds. Nothing is printed but the answers,
and an error says no more than the kind of trouble: what a request or answer holds, a code,
a verifier or a token, is never in it.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import cast

TIMEOUT = 30.0
LIMIT = 256 * 1024
"""The most bytes of an answer's body read: metadata, a registration and tokens fit."""


class _Kept(urllib.request.HTTPRedirectHandler):
    """Follows no redirect: a 3xx is the answer, which the job refuses."""

    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


def allowed(url: object, hosts: frozenset[str]) -> bool:
    """Whether ``url`` is an ``https://`` URL on port 443 of one of ``hosts``, a name and not
    an IP address, with no user name, fragment or space."""
    if not isinstance(url, str) or not url.isascii() or not url.isprintable() or " " in url:
        return False
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    host = parts.hostname or ""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return False
    return (
        parts.scheme == "https"
        and host in hosts
        and port in (None, 443)
        and "@" not in parts.netloc
        and "#" not in url
    )


def fetch(asked: object, hosts: frozenset[str]) -> dict[str, object]:
    """One request's answer, or why there is none."""
    if not isinstance(asked, dict):
        return {"error": "not a request"}
    given = cast(dict[str, object], asked)
    method, url = given.get("method"), given.get("url")
    headers: object = given.get("headers") or {}
    body, limit = given.get("body"), given.get("limit", LIMIT)
    if method not in ("GET", "POST") or not allowed(url, hosts):
        return {"error": "not a GET or POST of an https URL on port 443 of a listed host"}
    if not isinstance(headers, dict):
        return {"error": "its headers are not names and text"}
    named = cast(dict[object, object], headers)
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in named.items()):
        return {"error": "its headers are not names and text"}
    if body is not None and not isinstance(body, str):
        return {"error": "its body is not text"}
    if not isinstance(limit, int) or not 0 < limit <= LIMIT:
        limit = LIMIT
    request = urllib.request.Request(  # noqa: S310 - an https URL, checked above
        str(url),
        data=body.encode("utf-8") if body is not None else None,
        method=str(method),
        headers={str(k): str(v) for k, v in named.items()},
    )
    opener = urllib.request.build_opener(_Kept())
    try:
        with opener.open(request, timeout=TIMEOUT) as response:
            return _answer(response.status, response.headers, response, limit)
    except urllib.error.HTTPError as error:
        with error:
            return _answer(error.code, error.headers, error, limit)
    except urllib.error.URLError as error:
        return {"error": f"the host could not be reached ({type(error.reason).__name__})"}
    except (OSError, http.client.HTTPException, ValueError) as error:
        return {"error": f"the request failed ({type(error).__name__})"}


def _answer(status: int, headers: object, stream: object, limit: int) -> dict[str, object]:
    read = getattr(stream, "read", None)
    data: object = read(limit + 1) if callable(read) else b""
    if not isinstance(data, bytes) or len(data) > limit:
        return {"error": f"its answer is over {limit} bytes"}
    get = getattr(headers, "get", None)
    kind = get("Content-Type", "") if callable(get) else ""
    asked = get("WWW-Authenticate", "") if callable(get) else ""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return {"error": "its answer is not UTF-8 text"}
    return {
        "status": status,
        "type": str(kind)[:200],
        "challenge": str(asked)[:8192],
        "body": text,
    }


def main() -> None:
    hosts = frozenset(host.lower() for host in sys.argv[1:])
    for line in sys.stdin:
        try:
            asked = json.loads(line)
        except ValueError:
            asked = None
        sys.stdout.write(json.dumps(fetch(asked, hosts)) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
