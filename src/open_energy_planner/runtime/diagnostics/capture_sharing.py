"""Serve a private solver file only under the current administrator export policy."""

import hashlib
import json
import os
import re
from base64 import b64encode
from datetime import UTC, datetime
from threading import Lock

from .capture_summary import capture_identity, open_regular, read_bounded
from .solver_replay import CAPTURE_FILE, MAX_CAPTURE_BYTES

CHUNK_BYTES = 12 * 1024
_BUILD_FIELDS = ("version", "build", "revision", "release_tag")
_BUILD_VALUE = re.compile(r"[A-Za-z0-9._+\-]{1,64}")
_CAPTURE_ID = re.compile(r"(?:[a-f0-9]{32}|[a-f0-9]{64})")


def _signature(metadata):
    """Identify the exact opened file, including edits and atomic replacement."""
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def _private_file(metadata):
    """Demand expected ownership and private permissions on POSIX."""
    return os.name != "posix" or (not metadata.st_mode & 0o077 and metadata.st_uid == os.geteuid())


def _matches_capture(manifest, capture_id, sha256, *, require_checksum):
    """Require the reviewed checksum for chunks and complete downloads."""
    return manifest["capture_id"] == capture_id and (
        not require_checksum or manifest["sha256"] == sha256
    )


def _safe_build(value):
    """Expose the release identifiers without returning arbitrary captured fields."""
    result = {}
    for field in _BUILD_FIELDS:
        item = value.get(field)
        result[field] = item if isinstance(item, str) and _BUILD_VALUE.fullmatch(item) else None
    return result


def _chunk(stream, size, index):
    """Read one fixed-size slice by index without allocating the complete capture."""
    offset = index * CHUNK_BYTES
    if not 0 <= offset < size:
        return {"status": "invalid_chunk"}
    expected = min(CHUNK_BYTES, size - offset)
    stream.seek(offset)
    content = stream.read(expected)
    if len(content) != expected:
        raise ValueError
    return {"status": "chunk", "index": index, "base64": b64encode(content).decode("ascii")}


def _file_manifest(stream, size):
    """Hash the exact bytes once and keep only the resulting manifest in memory."""
    raw = read_bounded(stream, size, MAX_CAPTURE_BYTES)
    record = json.loads(raw)
    return {
        "status": "available",
        "capture_id": capture_identity(record, raw),
        "size_bytes": len(raw),
        "chunk_bytes": CHUNK_BYTES,
        "chunks": (len(raw) + CHUNK_BYTES - 1) // CHUNK_BYTES,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "build": _safe_build(record["build"]),
    }


class SharedCapture:
    """Serve cached metadata and verify the identity of bounded capture reads."""

    def __init__(self, directory):
        """Cache the manifest, never the solver input."""
        self.path = directory / CAPTURE_FILE
        self.lock = Lock()
        self.signature = None
        self.manifest = None

    def _current(self, stream, metadata, signature):
        """Hash a new file version using only the already opened descriptor."""
        with self.lock:
            if signature != self.signature:
                manifest = _file_manifest(stream, metadata.st_size)
                if _signature(os.fstat(stream.fileno())) != signature:
                    raise ValueError
                self.manifest, self.signature = manifest, signature
            return self.manifest

    def _same_path(self, signature):
        """Check that the fixed path still identifies the file that was opened."""
        path_signature = _signature(self.path.lstat())
        # Windows reports creation time on the path and change time on the descriptor.
        if os.name == "nt":
            path_signature, signature = path_signature[:-1], signature[:-1]
        return path_signature == signature

    def status(self):
        """Return the local download identity without decoding unchanged captures."""
        try:
            with open_regular(self.path) as (stream, metadata):
                if not _private_file(metadata):
                    raise PermissionError
                signature = _signature(metadata)
                manifest = self._current(stream, metadata, signature)
                if _signature(os.fstat(stream.fileno())) != signature or not self._same_path(
                    signature
                ):
                    return {"status": "unavailable"}
                return {
                    "status": "available",
                    "capture_id": manifest["capture_id"],
                    "sha256": manifest["sha256"],
                    "recorded_at": datetime.fromtimestamp(metadata.st_mtime, UTC).isoformat(),
                }
        except FileNotFoundError:
            return {"status": "not_captured"}
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            OverflowError,
            RecursionError,
        ):
            return {"status": "unavailable"}

    def _read(self, capture_id, sha256, index, *, download=False):
        """Match exact capture data and reject edits or replacement during a read."""
        with open_regular(self.path) as (stream, metadata):
            if not _private_file(metadata):
                raise PermissionError
            signature = _signature(metadata)
            manifest = self._current(stream, metadata, signature)
            if not _matches_capture(
                manifest, capture_id, sha256, require_checksum=download or index is not None
            ):
                return {"status": "unavailable"}
            if download:
                stream.seek(0)
                output = read_bounded(stream, metadata.st_size, MAX_CAPTURE_BYTES)
                if hashlib.sha256(output).hexdigest() != sha256:
                    return {"status": "unavailable"}
            else:
                output = (
                    dict(manifest) if index is None else _chunk(stream, metadata.st_size, index)
                )
            if _signature(os.fstat(stream.fileno())) != signature:
                return {"status": "unavailable"}
        return output if self._same_path(signature) else {"status": "unavailable"}

    def download(self, capture_id, sha256):
        """Return only the exact bytes reviewed by the administrator."""
        try:
            if _CAPTURE_ID.fullmatch(capture_id) and re.fullmatch(r"[a-f0-9]{64}", sha256):
                result = self._read(capture_id, sha256, None, download=True)
                return result if isinstance(result, bytes) else None
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            return None
        return None

    def read(self, authorize_export, capture_id, *, sha256=None, index=None):
        """Require affirmative current permission before opening and before returning evidence."""
        try:
            if authorize_export() is not True:
                return {"status": "disabled"}
            if not _CAPTURE_ID.fullmatch(capture_id):
                return {"status": "invalid_capture"}
            output = self._read(capture_id, sha256, index)
            return output if authorize_export() is True else {"status": "disabled"}
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            return {"status": "unavailable"}
