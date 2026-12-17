"""Encode large retained JSON losslessly while keeping original plain-text archives readable."""

import base64
import binascii
import gzip
import zlib
from enum import IntEnum

COMPRESSED_PREFIX = "oep:gzip:1:"
COMPRESSION_MIN_BYTES = 4096
MAX_COMPRESSED_JSON_BYTES = 64 * 1024 * 1024
COMPRESSION_LEVEL = 1


def encode_payload(payload: str) -> str:
    """Compress only profitable JSON blocks within the bounded decoder's byte allowance.

    Input is already serialized JSON. Hashing and numerical representation remain
    owned by the caller and always refer to the original uncompressed content.
    Base64 keeps the envelope portable across the existing SQL text columns.
    Oversized or small originals remain plain text without introducing a new
    limit on existing readable archives.
    """
    original = payload.encode("utf-8")
    if not COMPRESSION_MIN_BYTES <= len(original) <= MAX_COMPRESSED_JSON_BYTES:
        return payload
    encoded = COMPRESSED_PREFIX + base64.b64encode(
        gzip.compress(original, compresslevel=COMPRESSION_LEVEL, mtime=0)
    ).decode("ascii")
    return encoded if len(encoded) < len(original) else payload


def decode_payload(payload: str) -> str:
    """Restore exact JSON text or reject a corrupt, oversized or unsupported compression envelope.

    Decompression is bounded before allocating the complete output. Gzip checksum,
    end marker and trailing data are verified. Arbitrary retained contents never
    become an exception explanation. Plain historical JSON is returned unchanged.
    """
    if not payload.startswith("oep:gzip:"):
        return payload
    try:
        if not payload.startswith(COMPRESSED_PREFIX) or len(payload) > MAX_COMPRESSED_JSON_BYTES:
            raise ValueError
        compressed = base64.b64decode(payload[len(COMPRESSED_PREFIX) :], validate=True)
        return _inflate_single_member(compressed).decode("utf-8")
    except (ValueError, UnicodeError, binascii.Error, zlib.error):
        raise ValueError(
            "Stored JSON compression is invalid or exceeds its decoding bound"
        ) from None


def _inflate_single_member(compressed: bytes, *, wbits: int = 31) -> bytes:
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
        return _inflate_single_member(payload, wbits=zlib.MAX_WBITS)
    except (ValueError, zlib.error):
        raise ValueError("Invalid compressed archive payload") from None


def binary_payload_fields(text: str, *, name: str = "payload") -> dict[str, int | bytes]:
    """Bind the encoding and intentionally paired binary field in one SQL write."""
    encoding, payload = pack_binary_payload(text.encode("utf-8"))
    return {name: payload, "encoding" if name == "payload" else f"{name}_encoding": encoding}
