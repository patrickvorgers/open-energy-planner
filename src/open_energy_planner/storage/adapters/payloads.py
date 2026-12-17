"""Encode current archive JSON as original bytes or one bounded zlib member."""

import zlib
from enum import IntEnum

MAX_COMPRESSED_JSON_BYTES = 64 * 1024 * 1024


def _inflate_single_member(compressed: bytes, *, wbits: int = zlib.MAX_WBITS) -> bytes:
    """Read one complete compressed member within the archive's uncompressed byte bound."""
    inflater = zlib.decompressobj(wbits=wbits)
    original = inflater.decompress(compressed, MAX_COMPRESSED_JSON_BYTES + 1)
    if len(original) > MAX_COMPRESSED_JSON_BYTES:
        raise ValueError
    if not inflater.eof or inflater.unused_data or inflater.unconsumed_tail:
        raise ValueError
    return original


class PayloadEncoding(IntEnum):
    """Persisted encoding values shared by OEP's compact archive columns."""

    RAW = 0
    ZLIB = 1


ZLIB_COMPRESSION_LEVEL = 6
BINARY_COMPRESSION_MIN_BYTES = 128


def pack_binary_payload(original: bytes) -> tuple[PayloadEncoding, bytes]:
    """Return original bytes or one bounded zlib member at the standard compression level."""
    if BINARY_COMPRESSION_MIN_BYTES <= len(original) <= MAX_COMPRESSED_JSON_BYTES:
        compressed = zlib.compress(original, level=ZLIB_COMPRESSION_LEVEL)
        if len(compressed) < len(original):
            return PayloadEncoding.ZLIB, compressed
    return PayloadEncoding.RAW, original


def unpack_binary_payload(encoding: int, payload: bytes) -> bytes:
    """Decode the explicit format, rejecting corrupt, excessive and trailing compressed data."""
    if encoding == PayloadEncoding.RAW:
        return payload
    if encoding != PayloadEncoding.ZLIB:
        raise ValueError("Invalid archive payload encoding")
    try:
        return _inflate_single_member(payload)
    except (ValueError, zlib.error):
        raise ValueError("Invalid compressed archive payload") from None


def binary_payload_fields(text: str, *, name: str = "payload") -> dict[str, int | bytes]:
    """Bind the encoding and intentionally paired binary field in one SQL write."""
    encoding, payload = pack_binary_payload(text.encode("utf-8"))
    return {name: payload, "encoding" if name == "payload" else f"{name}_encoding": encoding}
