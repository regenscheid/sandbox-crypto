# SPDX-License-Identifier: MIT
"""The HTTPS requests of a managed ``oauth`` server's auth jobs
(docs/specs/managed-connectors-and-skills.md, MC-52, MC-53): what an auth sandbox runs in
Kubernetes, as ``python -I -c TEXT HOST ...``, and what the registrar's job process on a
host imports. It imports nothing but Python's own modules, since the runtime manager hands
its text to the sandbox's Python.

Each request is one JSON line on standard input, ``{"method": "GET" | "POST", "url",
"headers", "body", "limit", "timeout"}``, and each answer one JSON line on standard output:
``{"status", "type", "challenge", "body"}``, or ``{"error"}`` saying why there is none.
Only ``GET`` and ``POST`` to ``https://`` URLs on port 443 of the hosts named on its
command line are made; no redirect is followed (a 3xx is the answer); at most ``limit``
bytes of a body are read, the whole request within ``timeout`` seconds (at most
``TIMEOUT``). Nothing is printed but the answers, and an error says no more than the kind
of trouble: what a request or answer holds, a code, a verifier or a token, is never in it.

On a host, where the registrar's job makes its requests itself, each host's addresses are
resolved and checked first (``checked``): one that resolves to an address that is not
public (loopback, private, link-local, reserved, or an IPv6 form that carries such an IPv4
address: mapped, compatible, NAT64's or 6to4's) is refused, unless the operator listed it
as one that may (``private``), and the request goes to the address checked, so that no
answer of a resolver between the check and the connection sends it elsewhere. Such a
request goes straight there whatever proxy the environment names (``https_proxy``): a
proxy would resolve the host and connect itself, out of the check's reach. Only a host
the operator listed in ``private``, whose addresses are not checked, goes through such a
proxy; so a host whose network reaches the internet through a proxy alone reaches an
authorization server only once the operator lists it there. In an auth sandbox the
sandbox's own proxy, OpenShell's, resolves the host, and its policy decides.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, cast

TIMEOUT = 30.0
PORT = 443
"""The one port a request goes to (``allowed``)."""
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


def fetch(
    asked: object,
    hosts: frozenset[str],
    *,
    checked: bool = False,
    private: frozenset[str] = frozenset(),
) -> dict[str, object]:
    """One request's answer, or why there is none; with ``checked``, its host's addresses
    checked first (the module's docstring)."""
    if not isinstance(asked, dict):
        return {"error": "not a request"}
    given = cast(dict[str, object], asked)
    method, url = given.get("method"), given.get("url")
    headers: object = given.get("headers") or {}
    body, limit = given.get("body"), given.get("limit", LIMIT)
    timeout = given.get("timeout", TIMEOUT)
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
    if not isinstance(timeout, int | float) or not 0 < timeout <= TIMEOUT:
        timeout = TIMEOUT
    deadline = time.monotonic() + float(timeout)
    data = body.encode("utf-8") if body is not None else None
    fields = {str(k): str(v) for k, v in named.items()}
    if checked and (_host(str(url)) not in private or not _proxied(str(url))):
        return _direct(str(method), str(url), fields, data, limit, deadline, private)
    request = urllib.request.Request(  # noqa: S310 - an https URL, checked above
        str(url), data=data, method=str(method), headers=fields
    )
    opener = urllib.request.build_opener(_Kept())
    try:
        with opener.open(request, timeout=float(timeout)) as response:
            return _answer(response.status, response.headers, response, limit, deadline)
    except urllib.error.HTTPError as error:
        with error:
            return _answer(error.code, error.headers, error, limit, deadline)
    except urllib.error.URLError as error:
        return {"error": f"the host could not be reached ({type(error.reason).__name__})"}
    except (OSError, http.client.HTTPException, ValueError) as error:
        return {"error": f"the request failed ({type(error).__name__})"}


def _host(url: str) -> str:
    return urllib.parse.urlsplit(url).hostname or ""


def _proxied(url: str) -> bool:
    """Whether a proxy of this process's environment would take ``url``'s request."""
    return "https" in urllib.request.getproxies() and not urllib.request.proxy_bypass(_host(url))


_NAT64 = ipaddress.ip_network("64:ff9b::/96")
"""NAT64's well-known prefix (RFC 6052), whose addresses carry an IPv4 one in their last
32 bits; its local-use prefix, ``64:ff9b:1::/48``, is not global to begin with."""
_COMPATIBLE = ipaddress.ip_network("::/96")
"""IPv4-compatible addresses (RFC 4291, 2.5.5.1, deprecated), ``::a.b.c.d``."""


def public(address: str) -> bool:
    """Whether ``address`` is one on the public internet: not loopback, private,
    link-local, reserved, multicast or unspecified, in any of its forms, an IPv6 address
    that carries an IPv4 one judged by the IPv4 one it carries."""
    try:
        found = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(found, ipaddress.IPv6Address):
        found = _carried(found) or found
    return found.is_global and not found.is_multicast


def _carried(address: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    """The IPv4 address an IPv6 one carries: IPv4-mapped, 6to4, NAT64's well-known prefix or
    IPv4-compatible; none otherwise."""
    if address.ipv4_mapped is not None:
        return address.ipv4_mapped
    if address.sixtofour is not None:
        return address.sixtofour
    if address in _NAT64 or address in _COMPATIBLE:
        return ipaddress.IPv4Address(address.packed[12:])
    return None


class _Pinned(http.client.HTTPSConnection):
    """A TLS connection to ``address``, verified for its host name."""

    def __init__(self, host: str, address: str, timeout: float) -> None:
        super().__init__(host, PORT, timeout=timeout, context=ssl.create_default_context())
        self._address = address

    def connect(self) -> None:
        raw = socket.create_connection((self._address, PORT), self.timeout)
        context = cast(Any, self)._context
        self.sock = context.wrap_socket(raw, server_hostname=self.host)


def _direct(
    method: str,
    url: str,
    headers: dict[str, str],
    data: bytes | None,
    limit: int,
    deadline: float,
    private: frozenset[str],
) -> dict[str, object]:
    """``url``'s request made to an address of its host checked to be public, or one the
    operator listed in ``private``."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    try:
        found = socket.getaddrinfo(host, PORT, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return {"error": "the host could not be resolved"}
    addresses = list(dict.fromkeys(str(item[4][0]) for item in found))
    if not addresses:
        return {"error": "the host could not be resolved"}
    if host not in private and not all(public(address) for address in addresses):
        return {"error": "the host resolves to an address that is not public"}
    path = parts.path or "/"
    target = f"{path}?{parts.query}" if parts.query else path
    connection = _Pinned(host, addresses[0], max(deadline - time.monotonic(), 0.1))
    try:
        connection.request(method, target, body=data, headers=headers)
        response = connection.getresponse()
        return _answer(response.status, response.headers, response, limit, deadline)
    except (OSError, http.client.HTTPException, ValueError) as error:
        return {"error": f"the request failed ({type(error).__name__})"}
    finally:
        connection.close()


def _answer(
    status: int, headers: object, stream: object, limit: int, deadline: float
) -> dict[str, object]:
    data = _read(stream, limit, deadline)
    if data is None:
        return {"error": "its answer did not come in time"}
    if len(data) > limit:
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


def _read(stream: object, limit: int, deadline: float) -> bytes | None:
    """At most ``limit + 1`` bytes of ``stream``, a chunk at a time, or None once
    ``deadline`` passed: no answer that trickles takes longer than its request's bound."""
    read = getattr(stream, "read1", None) or getattr(stream, "read", None)
    if not callable(read):
        return b""
    data = bytearray()
    while len(data) <= limit:
        if time.monotonic() > deadline:
            return None
        chunk = read(min(16384, limit + 1 - len(data)))
        if not isinstance(chunk, bytes) or not chunk:
            break
        data += chunk
    return bytes(data)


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
