"""Large JSON blocks retain exact numerical evidence across portable bounded compression."""

import json
import zlib
from random import Random

import pytest

from open_energy_planner.storage.adapters import payloads


def test_large_payload_is_lossless_deterministic_and_smaller():
    """Repeated interval fields compress while original Unicode, float precision and timestamps remain exact."""
    original = json.dumps(
        {
            "intervals": [
                {"kwh": 0.30000000000000004, "start": "2026-10-25T01:00:00Z", "name": "Zón"}
            ]
            * 200
        },
        ensure_ascii=False,
    )
    raw = original.encode("utf-8")
    encoding, compressed = payloads.pack_binary_payload(raw)
    assert len(compressed) < len(raw) / 4
    assert encoding == payloads.PayloadEncoding.ZLIB
    assert payloads.pack_binary_payload(raw) == (encoding, compressed)
    assert payloads.unpack_binary_payload(encoding, compressed) == raw
    assert json.loads(payloads.unpack_binary_payload(encoding, compressed))["intervals"][0] == {
        "kwh": 0.30000000000000004,
        "start": "2026-10-25T01:00:00Z",
        "name": "Zón",
    }


def test_original_plain_json_and_small_values_remain_readable():
    """Old archives and literal strings resembling an envelope preserve their exact original bytes."""
    for original in ["null", '{"soc":0.30000000000000004}', '"oep:gzip:1:literal"']:
        raw = original.encode("utf-8")
        assert payloads.pack_binary_payload(raw) == (payloads.PayloadEncoding.RAW, raw)
        assert payloads.unpack_binary_payload(payloads.PayloadEncoding.RAW, raw) == raw


def test_unprofitable_payload_is_not_expanded():
    """The binary representation never grows when zlib cannot reduce it."""
    random = Random(17)
    original = random.randbytes(4096)
    assert payloads.pack_binary_payload(original) == (payloads.PayloadEncoding.RAW, original)


def test_compressed_json_at_the_utf8_byte_limit_remains_readable(monkeypatch):
    """An exact-boundary zlib document preserves its original Unicode bytes."""
    original = json.dumps("Z\u00f6n" * 64, ensure_ascii=False).encode("utf-8")
    monkeypatch.setattr(payloads, "MAX_COMPRESSED_JSON_BYTES", len(original))
    assert (
        payloads.unpack_binary_payload(payloads.PayloadEncoding.ZLIB, zlib.compress(original))
        == original
    )


@pytest.mark.parametrize("kind", ["truncated", "checksum", "trailing"])
def test_corrupt_payload_never_exposes_retained_values(kind):
    """Malformed compressed data is rejected without echoing any stored content."""
    compressed = zlib.compress(b'{"private-marker":"private-retained-value"}')
    if kind == "truncated":
        compressed = compressed[:-3]
    elif kind == "checksum":
        compressed = compressed[:-4] + b"oops"
    else:
        compressed += zlib.compress(b"second member")
    with pytest.raises(ValueError) as caught:
        payloads.unpack_binary_payload(payloads.PayloadEncoding.ZLIB, compressed)
    assert str(caught.value) == "Invalid compressed archive payload"
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


def test_compressed_expansion_is_bounded_without_limiting_old_plain_archives(monkeypatch):
    """Reject excessive decompression while keeping a larger raw record readable."""
    monkeypatch.setattr(payloads, "MAX_COMPRESSED_JSON_BYTES", 512)
    original = json.dumps({"intervals": [0] * 1000}).encode("utf-8")
    with pytest.raises(ValueError, match="Invalid compressed archive payload"):
        payloads.unpack_binary_payload(payloads.PayloadEncoding.ZLIB, zlib.compress(original))
    assert payloads.unpack_binary_payload(payloads.PayloadEncoding.RAW, original) == original
    assert payloads.pack_binary_payload(original) == (payloads.PayloadEncoding.RAW, original)


def test_binary_codec_uses_explicit_encoding_for_small_and_large_payloads():
    """Small values stay raw and profitable large values use a reversible zlib member."""
    from open_energy_planner.storage.adapters.payloads import (
        PayloadEncoding,
        pack_binary_payload,
        unpack_binary_payload,
    )

    small = b'{"ok":true}'
    large = b'["' + b"x" * 2048 + b'"]'
    assert pack_binary_payload(small) == (PayloadEncoding.RAW, small)
    encoding, compressed = pack_binary_payload(large)
    assert encoding == PayloadEncoding.ZLIB and len(compressed) < len(large)
    assert unpack_binary_payload(encoding, compressed) == large


def test_binary_codec_rejects_bad_encoding_and_trailing_or_truncated_members():
    """Reject inconsistent or malformed binary encodings without trying another representation."""
    from open_energy_planner.storage.adapters.payloads import (
        pack_binary_payload,
        unpack_binary_payload,
    )

    encoding, compressed = pack_binary_payload(b"x" * 2048)
    with pytest.raises(ValueError, match="encoding"):
        unpack_binary_payload(2, compressed)
    for malformed in (compressed[:-1], compressed + b"trailing", b"uncompressed"):
        with pytest.raises(ValueError, match="Invalid compressed archive payload"):
            unpack_binary_payload(encoding, malformed)
