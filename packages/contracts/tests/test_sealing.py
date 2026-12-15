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
SEALED_AT = 1_765_790_000_000
"""2025-12-15T09:13:20Z, in milliseconds."""


@pytest.fixture(scope="module")
def key() -> sealing.RegistrarKey:
    return sealing.generate(DEPLOYMENT)


def bound(**changes: object) -> Bound:
    fields: dict[str, object] = {
        "deployment": DEPLOYMENT,
        "server": "papers",
        "write": "0" * 31 + "1",
        "sealed_at": SEALED_AT,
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
        {"sealed_at": SEALED_AT + 1},
        {"provider": "crypto-research-mcp"},
        {"headers": {"CF-Access-Client-Id": "SECRET", "CF-Access-Client-Secret": "CLIENT_ID"}},
        {"scheme": "Bearer"},
        {"deployment": "research/another"},
    ],
)
def test_an_envelope_moved_to_another_server_or_write_does_not_open(key, changed):
    """MC-19: the associated data binds the deployment, the server, the write ID and when
    it was sealed, the provider and the headers: substituted for another, or replayed as
    another write or a later one, it does not open, even with the envelope's own clear
    fields changed to match."""
    envelope = sealed(key)
    update = {
        "write": changed.get("write", envelope.write),
        "sealed_at": changed.get("sealed_at", envelope.sealed_at),
    }
    with pytest.raises(SealingError):
        sealing.unseal(key, envelope.model_copy(update=update), bound(**changed))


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
        b'"ss-mcp-papers","scheme":null,"sealed_at":1765790000000,"server":"papers",'
        b'"version":1,"write":"' + b"0" * 31 + b'1"}'
    )
    assert json.loads(found)["version"] == sealing.VERSION


def test_a_key_file_that_is_no_p256_key_is_refused():
    with pytest.raises(SealingError, match="no private key"):
        sealing.public(sealing.RegistrarKey(deployment=DEPLOYMENT, private_key="not a key"))


def test_the_values_are_bounded_together_as_the_envelope_is(key):
    """L3 of the review of M3: what the keys and values allow one by one need not fit an
    envelope, so the plaintext is bounded as a whole, as UTF-8 JSON, a ``SealingError``
    past it, never a validation error of the envelope's; a character outside ASCII counts
    its own bytes, not an escape's twelve."""
    headers = {f"X-H{index}": f"K{index}" for index in range(sealing.MAX_KEYS)}
    wide = bound(headers=headers)
    values = {f"K{index}": "a" * sealing.MAX_VALUE for index in range(sealing.MAX_KEYS)}
    with pytest.raises(SealingError, match="together"):
        sealing.seal(sealing.public(key), wide, values)
    astral = "\U0001f511" * 8000  # 32,000 bytes as UTF-8; 96,000 as JSON escapes
    two = {"CLIENT_ID": "id", "SECRET": astral}
    envelope = sealing.seal(sealing.public(key), bound(), two)
    assert len(sealing.plaintext(two)) == 4 * 8000 + len(b'{"CLIENT_ID":"id","SECRET":""}')
    assert sealing.unseal(key, envelope, bound()) == two
    # JSON.stringify's bytes, no spaces: a plaintext of exactly MAX_PLAINTEXT bytes, as the
    # browser counts it, is sealed and opens, the registrar counting the same.
    full = {"CLIENT_ID": "id", "SECRET": "\U0001f511" * 8184 + "\u00e9"}
    assert len(sealing.plaintext(full)) == sealing.MAX_PLAINTEXT
    assert sealing.unseal(key, sealing.seal(sealing.public(key), bound(), full), bound()) == full
    largest = {"CLIENT_ID": "i" * sealing.MAX_VALUE, "SECRET": "s" * sealing.MAX_VALUE}
    sealed = sealing.seal(sealing.public(key), bound(), largest)
    assert len(sealed.sealed) <= sealing.MAX_SEALED


def test_a_provider_key_that_changes_how_a_program_runs_is_no_key(key):
    """A note of the review of M3: the registrar gives each value to a command as a
    variable of its key's name, so no key names one that changes how a program runs, as
    the records and the configurations take keys."""
    for name in ("LD_PRELOAD", "SSLKEYLOGFILE", "HTTPS_PROXY", "MIMALLOC_VERBOSE", "PATH",
                 "OTEL_EXPORTER_OTLP_ENDPOINT", "RUST_LOG", "XDG_CONFIG_HOME", "TERMINFO",
                 "SHELLOPTS", "GOTRACEBACK", "SSH_AUTH_SOCK", "NODE_OPTIONS", "BASH_ENV", "ENV",
                 "PERL5OPT", "PERL5LIB", "RUBYOPT", "JAVA_TOOL_OPTIONS", "PYTHONSTARTUP",
                 "DYLD_INSERT_LIBRARIES", "GIT_SSH_COMMAND", "GCONV_PATH", "LOCPATH", "NLSPATH",
                 "HOSTALIASES", "RES_OPTIONS", "LOCALDOMAIN", "TZDIR", "CURL_CA_BUNDLE",
                 "GRPC_PROXY", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "HOME", "IFS", "PS4",
                 "MALLOC_ARENA_MAX", "GLIBC_TUNABLES", "SOCKS_PROXY", "AWS_CA_BUNDLE", "PROXY",
                 "HTTPPROXY", "WSS_PROXY_URL", "MY_PROXY_URL"):  # fmt: skip
        with pytest.raises(ValidationError, match="changes how a program runs"):
            bound(headers={"X-Key": name})
    for name in ("CF_ACCESS_CLIENT_ID", "LANGFUSE_SECRET_KEY", "PATHWAY_TOKEN", "USER_TOKEN",
                 "GITHUB_TOKEN", "GOOGLE_API_KEY", "TERMS_TOKEN"):  # fmt: skip
        assert bound(headers={"X-Key": name}).keys() == (name,)


def test_the_sealings_of_one_process_keep_their_order():
    """L1 of the re-check of M3: the registrar orders a server's writes by when they were
    sealed, so two settings one process seals within a millisecond still get two times, in
    their order."""
    times = [sealing.sealed_now() for _ in range(2000)]
    assert times == sorted(set(times))


def test_an_envelopes_time_is_an_integer_and_nothing_else(key):
    """A note of the final check of M3: ``sealed_at`` is parsed strictly, as the associated
    data binds the integer itself: no string, number with a fraction or boolean is taken for
    one, as a lax parse would, sealing one time and opening another's."""
    raw = json.loads(sealed(key).model_dump_json())
    assert Envelope.model_validate_json(json.dumps(raw)).sealed_at == SEALED_AT
    for wrong in (str(SEALED_AT), float(SEALED_AT), True, SEALED_AT + 0.5):
        with pytest.raises(ValidationError):
            Envelope.model_validate_json(json.dumps(raw | {"sealed_at": wrong}))
