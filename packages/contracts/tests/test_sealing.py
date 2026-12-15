# SPDX-License-Identifier: MIT
"""Sealed credentials (docs/specs/managed-connectors-and-skills.md, MC-19, fixture F4): an
envelope opens only with the registrar's key, only for the deployment, server, write,
provider and headers it was sealed for, and only unaltered; it holds no value in clear."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from sandbox_science.contracts import sealing
from sandbox_science.contracts.sealing import Bound, Envelope, SealingError

VALUE = "test-secret-sealed-0123456789"
DEPLOYMENT = "research/atlas-test"


@pytest.fixture(scope="module")
def key() -> sealing.RegistrarKey:
    return sealing.generate(DEPLOYMENT)


def bound(**changes: object) -> Bound:
    fields: dict[str, object] = {
        "deployment": DEPLOYMENT,
        "server": "papers",
        "write": "0" * 31 + "1",
        "provider": "ss-mcp-papers",
        "headers": {"CF-Access-Client-Id": "CLIENT_ID", "CF-Access-Client-Secret": "SECRET"},
    }
    return Bound.model_validate(fields | changes)


def sealed(key: sealing.RegistrarKey, **changes: object) -> Envelope:
    return sealing.seal(sealing.public(key), bound(**changes), {"CLIENT_ID": "id", "SECRET": VALUE})


def test_an_envelope_opens_with_the_registrars_key_for_what_it_was_sealed_for(key):
    envelope = sealed(key)
    assert sealing.unseal(key, envelope, bound()) == {"CLIENT_ID": "id", "SECRET": VALUE}
    assert envelope.key == sealing.public(key).id
    assert VALUE not in envelope.model_dump_json()
    assert envelope.digest() != sealed(key).digest()  # a key and a nonce of its own each time


@pytest.mark.parametrize(
    "changed",
    [
        {"server": "notes"},
        {"write": "0" * 31 + "2"},
        {"provider": "crypto-research-mcp"},
        {"headers": {"CF-Access-Client-Id": "SECRET", "CF-Access-Client-Secret": "CLIENT_ID"}},
        {"scheme": "Bearer"},
        {"deployment": "research/another"},
    ],
)
def test_an_envelope_moved_to_another_server_or_write_does_not_open(key, changed):
    """MC-19: the associated data binds the deployment, the server, the write ID, the
    provider and the headers: substituted for another, or replayed as another write, it
    does not open."""
    envelope = sealed(key)
    with pytest.raises(SealingError):
        sealing.unseal(
            key,
            envelope.model_copy(update={"write": changed.get("write", envelope.write)}),
            bound(**changed),
        )


def test_an_altered_envelope_or_another_key_does_not_open(key):
    envelope = sealed(key)
    raw = sealing.decoded(envelope.sealed)
    flipped = envelope.model_copy(
        update={"sealed": sealing.encoded(raw[:-1] + bytes([raw[-1] ^ 1]))}
    )
    with pytest.raises(SealingError, match="does not open"):
        sealing.unseal(key, flipped, bound())
    other = sealing.generate(DEPLOYMENT)
    with pytest.raises(SealingError, match="another key"):
        sealing.unseal(other, envelope, bound())
    # Its key's ID said as another's does not let another key try it.
    with pytest.raises(SealingError, match="does not open"):
        sealing.unseal(
            other, envelope.model_copy(update={"key": sealing.public(other).id}), bound()
        )


def test_only_the_keys_of_the_headers_are_sealed_each_a_printable_value(key):
    public = sealing.public(key)
    for values in (
        {"CLIENT_ID": "id"},
        {"CLIENT_ID": "id", "SECRET": VALUE, "OTHER": "x"},
        {"CLIENT_ID": "id", "SECRET": "line\nbreak"},
        {"CLIENT_ID": "", "SECRET": VALUE},
    ):
        with pytest.raises(SealingError) as refused:
            sealing.seal(public, bound(), values)
        assert VALUE not in str(refused.value)
        assert "break" not in str(refused.value)


def test_an_envelopes_fields_are_bounded_and_checked():
    with pytest.raises(ValidationError):
        Envelope.model_validate(
            {
                "key": "0" * 64,
                "write": "0" * 32,
                "ephemeral": "AA",
                "nonce": "A" * 16,
                "sealed": "A",
            }
        )
    with pytest.raises(ValidationError):
        sealing.SealingKey(deployment="Upper/Case", key="A" * 87)


def test_the_associated_data_is_the_documented_canonical_json(key):
    """The form the browser's WebCrypto sealing (lane M6) reproduces byte for byte."""
    found = bound(scheme=None).associated_data("ab" * 32)
    assert found == (
        b'{"deployment":"research/atlas-test","headers":[["CF-Access-Client-Id","CLIENT_ID"],'
        b'["CF-Access-Client-Secret","SECRET"]],"key":"' + b"ab" * 32 + b'","provider":'
        b'"ss-mcp-papers","scheme":null,"server":"papers","version":1,"write":"'
        + b"0" * 31
        + b'1"}'
    )
    assert json.loads(found)["version"] == sealing.VERSION


def test_a_key_file_that_is_no_p256_key_is_refused():
    with pytest.raises(SealingError, match="no private key"):
        sealing.public(sealing.RegistrarKey(deployment=DEPLOYMENT, private_key="not a key"))
