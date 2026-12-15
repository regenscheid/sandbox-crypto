# SPDX-License-Identifier: MIT
"""The browser's sealing and this one are the same function (docs/specs/managed-
connectors-and-skills.md, MC-19, lane M6): the vectors in
``web/workspace/src/lib/sealing.fixtures.json`` are what ``sealing.seal`` makes with their
fixed key and nonce, and they open with the registrar's key; ``sealing.test.ts`` makes them
byte for byte with WebCrypto, so an envelope sealed in the browser opens here. Every key in
them is derived from a visibly synthetic seed."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from sandbox_science.contracts import sealing

FIXTURES = Path(__file__).resolve().parents[3] / "web" / "workspace" / "src" / "lib"
FIXTURE: dict[str, Any] = json.loads((FIXTURES / "sealing.fixtures.json").read_text())
ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
"""The order of P-256's group."""


def private(seed: str) -> ec.EllipticCurvePrivateKey:
    """A test key from its seed, which says it is one: never a real key."""
    assert seed.startswith("test-secret-")
    scalar = int.from_bytes(hashlib.sha256(seed.encode()).digest(), "big") % (ORDER - 1) + 1
    return ec.derive_private_key(scalar, ec.SECP256R1())


def jwk(key: ec.EllipticCurvePrivateKey) -> dict[str, str]:
    """The key as WebCrypto imports it."""
    numbers = key.private_numbers()
    return {
        "kty": "EC",
        "crv": "P-256",
        "d": sealing.encoded(numbers.private_value.to_bytes(32, "big")),
        "x": sealing.encoded(numbers.public_numbers.x.to_bytes(32, "big")),
        "y": sealing.encoded(numbers.public_numbers.y.to_bytes(32, "big")),
    }


def registrar() -> sealing.RegistrarKey:
    pem = private(FIXTURE["registrar"]["seed"]).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return sealing.RegistrarKey(deployment=FIXTURE["deployment"], private_key=pem.decode("ascii"))


def made(
    case: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> tuple[sealing.Envelope, sealing.Bound]:
    """What ``sealing.seal`` makes for the case, its key and nonce the case's."""
    bound = sealing.Bound.model_validate(case["bound"])
    nonce = sealing.decoded(case["nonce"])
    urandom: Callable[[int], bytes] = os.urandom
    monkeypatch.setattr(ec, "generate_private_key", lambda curve: private(case["seed"]))
    # The module's own ``os``, which ``sealing.seal`` draws its nonce from.
    monkeypatch.setattr(os, "urandom", lambda size: nonce if size == 12 else urandom(size))
    try:
        return sealing.seal(sealing.public(registrar()), bound, case["values"]), bound
    finally:
        monkeypatch.undo()


def test_the_fixture_is_what_this_implementation_seals(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the case's own key and nonce, ``sealing.seal`` makes the envelope the fixture
    holds, byte for byte: the vectors are this implementation's, not another's guess."""
    public = sealing.public(registrar())
    assert FIXTURE["registrar"]["key"] == {**public.model_dump(mode="json"), "id": public.id}
    assert FIXTURE["registrar"]["jwk"] == jwk(private(FIXTURE["registrar"]["seed"]))
    for case in FIXTURE["cases"]:
        envelope, bound = made(case, monkeypatch)
        assert envelope.model_dump(mode="json") == case["envelope"], case["name"]
        assert case["ephemeral"] == jwk(private(case["seed"])), case["name"]
        assert bound.associated_data(public.id).decode("ascii") == case["associated_data"]
        assert sealing.plaintext(case["values"]).decode("utf-8") == case["plaintext"]


def test_the_vectors_open_with_the_registrars_key_and_for_their_write_alone() -> None:
    """What the browser seals (the same bytes, ``sealing.test.ts``) the registrar opens,
    for the bound it was sealed for and no other."""
    key = registrar()
    for case in FIXTURE["cases"]:
        bound = sealing.Bound.model_validate(case["bound"])
        envelope = sealing.Envelope.model_validate(case["envelope"])
        assert sealing.unseal(key, envelope, bound) == case["values"], case["name"]
        other = bound.model_copy(update={"server": "another"})
        with pytest.raises(sealing.SealingError):
            sealing.unseal(key, envelope, other)


def test_the_headers_are_in_code_unit_order_and_a_missing_scheme_is_null() -> None:
    """The two rules the browser could most easily get wrong: ``sort()``, never
    ``localeCompare``, and ``"scheme": null`` written, never left out."""
    case = next(item for item in FIXTURE["cases"] if "X-Upper" in item["bound"]["headers"])
    assert case["associated_data"].index('"X-Upper"') < case["associated_data"].index('"x-lower"')
    assert '"scheme":null' in case["associated_data"]


def test_printable_is_pythons_isprintable_for_the_browsers_cases() -> None:
    """``/^(?:[^\\p{C}\\p{Z}]| )+$/u`` in the browser, ``str.isprintable`` here: the same
    answer for each case the fixture names, the space allowed, NBSP, ZWJ, a tab, a line
    separator and an unassigned character refused."""
    for case in FIXTURE["printable"]:
        assert case["text"].isprintable() is case["printable"], case["name"]
