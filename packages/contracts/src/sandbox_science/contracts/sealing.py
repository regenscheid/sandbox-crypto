# SPDX-License-Identifier: MIT
r"""Sealed credentials (docs/specs/managed-connectors-and-skills.md, MC-18 to MC-22): a
server's credential values sealed where they are entered, to the registrar's public key,
so that only the registrar opens them, and only for the write they were sealed for.

An envelope is ECDH on P-256 with a key made for it alone, HKDF-SHA-256 and AES-256-GCM,
which WebCrypto offers as well as the ``cryptography`` package:

- ``shared`` = ECDH(the envelope's own private key, the registrar's public key);
- the AES key = HKDF-SHA-256(``shared``, salt = the envelope's public point then the
  registrar's, each 65 bytes uncompressed, info = ``LABEL``), 32 bytes;
- ``sealed`` = AES-256-GCM(the key, ``nonce``, 12 random bytes, the plaintext, the
  associated data), its 16-byte tag at its end;
- the plaintext is the JSON object of each provider key and its value, with no spaces, as
  UTF-8, at most ``MAX_PLAINTEXT`` bytes: the bytes JavaScript's ``JSON.stringify`` and
  ``TextEncoder`` make of it, which the registrar counts again when it opens one (the order
  of its keys does not matter);
- the associated data (``Bound.associated_data``) is ``{"deployment", "headers", "key",
  "provider", "scheme", "sealed_at", "server", "version", "write"}`` as JSON with its keys
  sorted, no spaces and ASCII only, ``headers`` the list of ``[header, key]`` pairs sorted
  by header, ``sealed_at`` the integer the envelope carries. So an envelope opens only for
  the deployment, the sealing key, the server, the credential's write ID and the time it
  was sealed, the provider and the headers it was sealed for: moved to another server, or
  offered as another write or as one sealed at another time, it does not open; and the
  registrar applies no envelope of a server sealed no later than the last it took for that
  server, so that an older value is not put back.

For the browser's WebCrypto (lane M6), which must make the same bytes (a test pins them):
the associated data's keys in exactly this sorted order, ``"scheme": null`` when there is
none (never left out), ``sealed_at`` as ``Date.now()``, an integer that ``JSON.stringify``
writes as its digits, kept later than the page's last (``max(Date.now(), last + 1)``, as
``sealed_now`` does), since ``Date.now()`` can repeat within a millisecond and a server's
two settings sealed at one time keep no order, the headers sorted by code unit
(JavaScript's default ``sort()``,
never ``localeCompare``; header names are ASCII), and the sealing key's ID computed as the
SHA-256 of the decoded point, never taken from the ``id`` the workspace serves with it. A
value must be printable as Python's ``str.isprintable`` has it, which the registrar checks
again: no character of Unicode's categories C (control, format such as ZWJ U+200D,
unassigned) or Z (separators, such as NBSP U+00A0) but the space U+0020, by Python's own
Unicode database, which may know fewer characters than the browser's; JavaScript's
``/^(?:[^\p{C}\p{Z}]| )+$/u`` is the same test but for characters that database lacks,
which the registrar refuses, naming the key.

Every binary field is base64url without padding. The registrar's key pair is made by
``generate``: the private half is the registrar's alone (``RegistrarKey``, a file), the
public half (``SealingKey``) control's, which it gives the CLI and the web app to seal to.

The models here are plain data; the functions that seal, open and make keys import the
``cryptography`` package when called (this member's ``sealing`` extra), so that a process
that only reads envelopes, such as control, needs none.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import threading
import time
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Annotated, Final, Literal, cast

from pydantic import AfterValidator, Field, StringConstraints

from .managed_connectors import (
    HeaderName,
    ProviderKey,
    ProviderName,
    ServerName,
    distinct_headers,
)
from .model import Contract

if TYPE_CHECKING:
    from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePrivateKey

VERSION: Final = 1
LABEL: Final = b"sandbox-science managed credential v1"
"""HKDF's ``info``."""
MAX_VALUE: Final = 8192
"""A credential value's characters, at most."""
MAX_KEYS: Final = 16
MAX_PLAINTEXT: Final = 32 * 1024
"""The plaintext's bytes, at most: the values with their keys as UTF-8 JSON, together."""
MAX_SEALED: Final = -(-(MAX_PLAINTEXT + 16) * 4 // 3)
"""An envelope's ``sealed`` field, base64url characters at most: the largest plaintext and
its 16-byte tag."""
_POINT: Final = 65
"""An uncompressed P-256 point's bytes."""

KeyId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
"""A sealing key's ID: the SHA-256 of its uncompressed point."""
WriteId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
"""A credential's write ID, 128 random bits the sealer chooses: control takes each once."""
SealedAt = Annotated[int, Field(strict=True, ge=0, lt=2**53)]
"""When an envelope was sealed, by the sealer's clock: milliseconds since the Unix epoch, an
integer JavaScript holds exactly, and nothing else (no string, number with a fraction or
boolean). The registrar applies no envelope of a server sealed no later than the last one
it took for that server (``registrar.Written``)."""
Deployment = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9.:/-]{0,126}$")]
"""A deployment's name, as its key pair was made for it: ``<namespace>/<name>`` for a
Kubernetes site, ``host-<16 hex>`` on a host."""
Scheme = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9-]{0,31}$")]


class SealingError(ValueError):
    """An envelope that cannot be sealed or opened as asked. Its message names no value."""


def _encoded(size: int | None = None, most: int | None = None) -> AfterValidator:
    def check(value: str) -> str:
        found = decoded(value)
        if (size is not None and len(found) != size) or (most is not None and len(found) > most):
            raise ValueError("not of the bytes its field holds")
        return value

    return AfterValidator(check)


_B64: Final = StringConstraints(pattern=r"^[A-Za-z0-9_-]+$")
Point = Annotated[str, _B64, _encoded(size=_POINT)]
Nonce = Annotated[str, _B64, _encoded(size=12)]
Sealed = Annotated[str, _B64, StringConstraints(max_length=MAX_SEALED), _encoded()]


def encoded(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def decoded(text: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError):
        raise ValueError("not base64url") from None


class SealingKey(Contract):
    """The registrar's public key, as control keeps it and ``managed key`` prints it."""

    deployment: Deployment
    key: Point
    """The uncompressed P-256 point."""

    @property
    def id(self) -> str:
        return hashlib.sha256(decoded(self.key)).hexdigest()


class RegistrarKey(Contract):
    """The registrar's private key, a file only the registrar reads (MC-19)."""

    deployment: Deployment
    private_key: str = Field(min_length=1, max_length=4096, repr=False)
    """The P-256 private key, as PKCS #8 PEM."""


class Envelope(Contract):
    """Sealed values (MC-19): never echoed by a route, a command or a page (MC-22)."""

    version: Literal[1] = VERSION
    key: KeyId
    """The sealing key's ID it was sealed to."""
    write: WriteId
    sealed_at: SealedAt
    """When it was sealed, which its associated data binds, so that control can neither
    change it nor give an older envelope for a newer one."""
    ephemeral: Point
    nonce: Nonce
    sealed: Sealed

    def digest(self) -> str:
        """Its SHA-256, which the credential's record keeps."""
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()


_SEALED: Final = [0]
_SEALED_LOCK: Final = threading.Lock()


def sealed_now() -> int:
    """The time of a sealing now, in milliseconds since the Unix epoch: later than any this
    process gave before, so that two settings it seals within a millisecond keep their
    order."""
    with _SEALED_LOCK:
        _SEALED[0] = max(time.time_ns() // 1_000_000, _SEALED[0] + 1)
        return _SEALED[0]


class Bound(Contract):
    """What an envelope is sealed for, its associated data: the deployment, the server,
    the write and when it was sealed, the provider the registrar puts it into and each
    header with the provider key it takes, and a ``bearer`` server's scheme."""

    deployment: Deployment
    server: ServerName
    write: WriteId
    sealed_at: SealedAt = Field(default_factory=sealed_now)
    provider: ProviderName
    headers: Annotated[
        dict[HeaderName, ProviderKey],
        AfterValidator(distinct_headers),
        Field(min_length=1, max_length=MAX_KEYS),
    ]
    scheme: Scheme | None = None

    def keys(self) -> tuple[str, ...]:
        """The provider keys the plaintext holds."""
        return tuple(sorted(set(self.headers.values())))

    def associated_data(self, key: str) -> bytes:
        """The AEAD's associated data for the sealing key ``key`` (its ID)."""
        document = {
            "deployment": self.deployment,
            "headers": [[header, self.headers[header]] for header in sorted(self.headers)],
            "key": key,
            "provider": self.provider,
            "scheme": self.scheme,
            "sealed_at": self.sealed_at,
            "server": self.server,
            "version": VERSION,
            "write": self.write,
        }
        return json.dumps(document, sort_keys=True, separators=(",", ":")).encode("ascii")


def new_write() -> str:
    """A fresh write ID."""
    return os.urandom(16).hex()


def checked_values(values: Mapping[str, object], keys: tuple[str, ...]) -> dict[str, str]:
    """``values``, once each of ``keys`` has one and nothing else does, each printable and
    of at most ``MAX_VALUE`` characters, and all of them, as ``plaintext`` makes them, at
    most ``MAX_PLAINTEXT`` bytes."""
    if sorted(values) != list(keys):
        raise SealingError(f"the values are not exactly those of {', '.join(keys)}")
    found: dict[str, str] = {}
    for key, value in values.items():
        if not isinstance(value, str) or not value or len(value) > MAX_VALUE:
            raise SealingError(f"{key}'s value is not 1 to {MAX_VALUE} characters")
        if not value.isprintable():
            raise SealingError(
                f"{key}'s value has a character that is not printable: a control, format, "
                "unassigned or separator character other than the space, such as NBSP"
            )
        found[key] = value
    if len(plaintext(found)) > MAX_PLAINTEXT:
        raise SealingError(f"the values are over {MAX_PLAINTEXT} bytes together, as UTF-8 JSON")
    return found


def plaintext(values: Mapping[str, str]) -> bytes:
    """What is sealed: the values by key as JSON with no spaces, its keys sorted, as UTF-8
    (a character outside ASCII as its own bytes, not escaped), as the browser's
    ``JSON.stringify`` makes it, so that a plaintext the browser bounds opens here."""
    found = json.dumps(values, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return found.encode("utf-8")


def generate(deployment: str) -> RegistrarKey:
    """A new key pair for ``deployment``: its private half."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    private = ec.generate_private_key(ec.SECP256R1())
    pem = private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return RegistrarKey(deployment=deployment, private_key=pem.decode("ascii"))


def public(key: RegistrarKey) -> SealingKey:
    """The public half of ``key``."""
    from cryptography.hazmat.primitives import serialization

    point = (
        _private(key)
        .public_key()
        .public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    )
    return SealingKey(deployment=key.deployment, key=encoded(point))


def seal(key: SealingKey, bound: Bound, values: Mapping[str, str]) -> Envelope:
    """``values`` sealed to ``key`` for ``bound`` (MC-19)."""
    if key.deployment != bound.deployment:
        raise SealingError(f"the key is {key.deployment}'s, not {bound.deployment}'s")
    sealed_values = plaintext(checked_values(values, bound.keys()))
    return seal_bytes(
        key,
        sealed_values,
        bound.associated_data(key.id),
        label=LABEL,
        write=bound.write,
        sealed_at=bound.sealed_at,
    )


def seal_bytes(
    key: SealingKey,
    data: bytes,
    associated: bytes,
    *,
    label: bytes,
    write: str,
    sealed_at: int,
) -> Envelope:
    """``data`` sealed to ``key`` under ``associated`` and the HKDF ``label``, as the
    envelope of ``write`` sealed at ``sealed_at``: the one construction of everything sealed
    to the registrar, each kind under a label of its own, so that an envelope of one kind
    never opens as another (``oauth`` seals a connection's verifier, code and client secret
    so)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    recipient = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), decoded(key.key))
    own = ec.generate_private_key(ec.SECP256R1())
    point = own.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    aes = _key(own.exchange(ec.ECDH(), recipient), point, decoded(key.key), label)
    nonce = os.urandom(12)
    sealed = AESGCM(aes).encrypt(nonce, data, associated)
    return Envelope(
        key=key.id,
        write=write,
        sealed_at=sealed_at,
        ephemeral=encoded(point),
        nonce=encoded(nonce),
        sealed=encoded(sealed),
    )


def unseal(key: RegistrarKey, envelope: Envelope, bound: Bound) -> dict[str, str]:
    """The values ``envelope`` holds, once it opens with ``key`` for ``bound``: sealed to
    this key, for this write, server, provider and headers, unaltered (MC-19)."""
    other = "it was sealed to another key: enter the credential again"
    if envelope.key != public(key).id:
        raise SealingError(other)
    if (
        envelope.write != bound.write
        or envelope.sealed_at != bound.sealed_at
        or key.deployment != bound.deployment
    ):
        raise SealingError("it was not sealed for this write")
    opened = open_bytes(
        key,
        envelope,
        bound.associated_data,
        label=LABEL,
        refused="it does not open for this deployment, server, write, provider and headers",
        other_key=other,
    )
    try:
        found = json.loads(opened)
    except ValueError:
        raise SealingError("what it holds is not a JSON object") from None
    if not isinstance(found, dict):
        raise SealingError("what it holds is not a JSON object")
    return checked_values(cast(dict[str, object], found), bound.keys())


def open_bytes(
    key: RegistrarKey,
    envelope: Envelope,
    associated: Callable[[str], bytes],
    *,
    label: bytes,
    refused: str,
    other_key: str,
) -> bytes:
    """What ``envelope`` holds, once it opens with ``key`` under the associated data
    ``associated`` makes of the key's ID, and the HKDF ``label``: a ``SealingError`` saying
    ``other_key`` when it was sealed to another key, and ``refused`` when it does not open;
    neither names what it holds."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    mine = public(key)
    if envelope.key != mine.id:
        raise SealingError(other_key)
    try:
        sender = ec.EllipticCurvePublicKey.from_encoded_point(
            ec.SECP256R1(), decoded(envelope.ephemeral)
        )
    except ValueError:
        raise SealingError("its key is not a point of P-256") from None
    shared = _private(key).exchange(ec.ECDH(), sender)
    aes = _key(shared, decoded(envelope.ephemeral), decoded(mine.key), label)
    try:
        return AESGCM(aes).decrypt(
            decoded(envelope.nonce), decoded(envelope.sealed), associated(mine.id)
        )
    except InvalidTag:
        raise SealingError(refused) from None


def _key(shared: bytes, sender: bytes, recipient: bytes, label: bytes) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return HKDF(hashes.SHA256(), 32, salt=sender + recipient, info=label).derive(shared)


def _private(key: RegistrarKey) -> EllipticCurvePrivateKey:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    try:
        found = serialization.load_pem_private_key(key.private_key.encode("ascii"), None)
    except (ValueError, TypeError, UnicodeError):
        raise SealingError("the registrar's key file holds no private key") from None
    if not isinstance(found, ec.EllipticCurvePrivateKey) or found.curve.name != "secp256r1":
        raise SealingError("the registrar's key is not a P-256 key")
    return found


# What control and the registrar exchange (MC-20): control's manager listener in
# Kubernetes, its own listener with the launcher's fence token on a host.

MAX_PENDING: Final = 64
"""Credentials one answer names: one for each server, at most."""


class PendingCredential(Contract):
    """A credential's envelope pending, as control gives it to the registrar (``GET
    /managed/credentials``), with what the server's record says it is for. The registrar
    takes none of it on control's word alone: the envelope opens only if all of it is
    what it was sealed for (``Bound``)."""

    server: ServerName
    write: WriteId
    provider: ProviderName
    headers: Annotated[
        dict[HeaderName, ProviderKey],
        AfterValidator(distinct_headers),
        Field(min_length=1, max_length=MAX_KEYS),
    ]
    scheme: Scheme | None = None
    envelope: Envelope

    def bound(self, deployment: str) -> Bound:
        return Bound(
            deployment=deployment,
            server=self.server,
            write=self.write,
            sealed_at=self.envelope.sealed_at,
            provider=self.provider,
            headers=self.headers,
            scheme=self.scheme,
        )


class RemovedProvider(Contract):
    """A provider of the registrar's, ``ss-mcp-<server>``, that may hold a value and that
    no server uses now: its credential withdrawn, removed with its server, or the server
    moved to an adopted provider. Deleted once no connector sandbox attaches it (MC-45)."""

    server: ServerName
    provider: ProviderName


class ManagedCredentials(Contract):
    """``GET /managed/credentials``: what the registrar has to do."""

    pending: tuple[PendingCredential, ...] = Field(default=(), max_length=MAX_PENDING)
    removed: tuple[RemovedProvider, ...] = Field(default=(), max_length=MAX_PENDING)


class CredentialReport(Contract):
    """``POST /managed/credentials/{server}``: the registrar's outcome (MC-20). ``applied``
    and ``failed`` name the write they are of, and ``waiting`` a write not applied yet and
    why; ``deleted`` the provider of the registrar's that no server uses now. A reason names
    no value (MC-22)."""

    state: Literal["applied", "failed", "waiting", "deleted"]
    provider: ProviderName
    write: WriteId | None = None
    revision: Annotated[str, StringConstraints(pattern=r"^[\x21-\x7e]{1,128}$")] | None = None
    reason: Annotated[str, StringConstraints(max_length=2000)] = ""
