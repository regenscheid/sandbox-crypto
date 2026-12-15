# SPDX-License-Identifier: MIT
"""Sealed credentials (docs/specs/managed-connectors-and-skills.md, MC-18 to MC-22): a
server's credential values sealed where they are entered, to the registrar's public key,
so that only the registrar opens them, and only for the write they were sealed for.

An envelope is ECDH on P-256 with a key made for it alone, HKDF-SHA-256 and AES-256-GCM,
which WebCrypto offers as well as the ``cryptography`` package:

- ``shared`` = ECDH(the envelope's own private key, the registrar's public key);
- the AES key = HKDF-SHA-256(``shared``, salt = the envelope's public point then the
  registrar's, each 65 bytes uncompressed, info = ``LABEL``), 32 bytes;
- ``sealed`` = AES-256-GCM(the key, ``nonce``, 12 random bytes, the plaintext, the
  associated data), its 16-byte tag at its end;
- the plaintext is the JSON object of each provider key and its value;
- the associated data (``Bound.associated_data``) is ``{"deployment", "headers", "key",
  "provider", "scheme", "server", "version", "write"}`` as JSON with its keys sorted, no
  spaces and ASCII only, ``headers`` the list of ``[header, key]`` pairs sorted by header.
  So an envelope opens only for the deployment, the sealing key, the server, the
  credential's write ID, the provider and the headers it was sealed for: moved to another
  server, or offered as another write, it does not open.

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
from collections.abc import Mapping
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
MAX_SEALED: Final = 48 * 1024
"""An envelope's ``sealed`` field, base64url characters at most: 16 values, their keys and
the JSON around them, sealed, fit within it."""
_POINT: Final = 65
"""An uncompressed P-256 point's bytes."""

KeyId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
"""A sealing key's ID: the SHA-256 of its uncompressed point."""
WriteId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
"""A credential's write ID, 128 random bits the sealer chooses: control takes each once."""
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
    ephemeral: Point
    nonce: Nonce
    sealed: Sealed

    def digest(self) -> str:
        """Its SHA-256, which the credential's record keeps."""
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()


class Bound(Contract):
    """What an envelope is sealed for, its associated data: the deployment, the server,
    the write, the provider the registrar puts it into and each header with the provider
    key it takes, and a ``bearer`` server's scheme."""

    deployment: Deployment
    server: ServerName
    write: WriteId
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
    of at most ``MAX_VALUE`` characters."""
    if sorted(values) != list(keys):
        raise SealingError(f"the values are not exactly those of {', '.join(keys)}")
    found: dict[str, str] = {}
    for key, value in values.items():
        if not isinstance(value, str) or not value or len(value) > MAX_VALUE:
            raise SealingError(f"{key}'s value is not 1 to {MAX_VALUE} characters")
        if not value.isprintable():
            raise SealingError(f"{key}'s value has a control character")
        found[key] = value
    return found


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
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if key.deployment != bound.deployment:
        raise SealingError(f"the key is {key.deployment}'s, not {bound.deployment}'s")
    plaintext = json.dumps(checked_values(values, bound.keys()), sort_keys=True).encode()
    recipient = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), decoded(key.key))
    own = ec.generate_private_key(ec.SECP256R1())
    point = own.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    aes = _key(own.exchange(ec.ECDH(), recipient), point, decoded(key.key))
    nonce = os.urandom(12)
    sealed = AESGCM(aes).encrypt(nonce, plaintext, bound.associated_data(key.id))
    return Envelope(
        key=key.id,
        write=bound.write,
        ephemeral=encoded(point),
        nonce=encoded(nonce),
        sealed=encoded(sealed),
    )


def unseal(key: RegistrarKey, envelope: Envelope, bound: Bound) -> dict[str, str]:
    """The values ``envelope`` holds, once it opens with ``key`` for ``bound``: sealed to
    this key, for this write, server, provider and headers, unaltered (MC-19)."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    mine = public(key)
    if envelope.key != mine.id:
        raise SealingError("it was sealed to another key: enter the credential again")
    if envelope.write != bound.write or key.deployment != bound.deployment:
        raise SealingError("it was not sealed for this write")
    try:
        sender = ec.EllipticCurvePublicKey.from_encoded_point(
            ec.SECP256R1(), decoded(envelope.ephemeral)
        )
    except ValueError:
        raise SealingError("its key is not a point of P-256") from None
    shared = _private(key).exchange(ec.ECDH(), sender)
    aes = _key(shared, decoded(envelope.ephemeral), decoded(mine.key))
    try:
        plaintext = AESGCM(aes).decrypt(
            decoded(envelope.nonce), decoded(envelope.sealed), bound.associated_data(mine.id)
        )
    except InvalidTag:
        raise SealingError(
            "it does not open for this deployment, server, write, provider and headers"
        ) from None
    try:
        found = json.loads(plaintext)
    except ValueError:
        raise SealingError("what it holds is not a JSON object") from None
    if not isinstance(found, dict):
        raise SealingError("what it holds is not a JSON object")
    return checked_values(cast(dict[str, object], found), bound.keys())


def _key(shared: bytes, sender: bytes, recipient: bytes) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return HKDF(hashes.SHA256(), 32, salt=sender + recipient, info=LABEL).derive(shared)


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
            provider=self.provider,
            headers=self.headers,
            scheme=self.scheme,
        )


class RemovedProvider(Contract):
    """A provider the registrar put a value into whose credential is gone, withdrawn or
    removed with its server: deleted once no connector sandbox attaches it (MC-45)."""

    server: ServerName
    provider: ProviderName


class ManagedCredentials(Contract):
    """``GET /managed/credentials``: what the registrar has to do."""

    pending: tuple[PendingCredential, ...] = Field(default=(), max_length=MAX_PENDING)
    removed: tuple[RemovedProvider, ...] = Field(default=(), max_length=MAX_PENDING)


class CredentialReport(Contract):
    """``POST /managed/credentials/{server}``: the registrar's outcome (MC-20). ``applied``
    and ``failed`` name the write they are of; ``deleted`` the provider of a credential
    that is gone. A reason names no value (MC-22)."""

    state: Literal["applied", "failed", "deleted"]
    provider: ProviderName
    write: WriteId | None = None
    revision: Annotated[str, StringConstraints(pattern=r"^[\x21-\x7e]{1,128}$")] | None = None
    reason: Annotated[str, StringConstraints(max_length=2000)] = ""
