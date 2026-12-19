"""Expose the opt-in raw capture through small authenticated HTTPS reads."""

import asyncio
import re
from functools import partial

from .reports import _tool

_CAPTURE = {"description": "Exact capture ID from get_solver_capture.", "maxLength": 64}
_CHUNK = {
    "description": "Zero-based decimal chunk number from the export manifest.",
    "maxLength": 3,
}
_SHA = {"description": "Exact SHA-256 from the export manifest.", "maxLength": 64}

EXPORT_TOOLS = (
    _tool(
        "get_solver_capture_export",
        "Get the exact capture manifest when administrator-enabled solver sharing is available.",
        {"capture_id": _CAPTURE},
        required=("capture_id",),
    ),
    _tool(
        "read_solver_capture_chunk",
        "Read one base64 chunk of a shared local solver capture.",
        {"capture_id": _CAPTURE, "sha256": _SHA, "index": _CHUNK},
        required=("capture_id", "sha256", "index"),
    ),
)


async def _authorized_read(shared_capture, export_checks, capture_id, **options):
    """Check store access off-loop and gate serialization on current in-memory authorization."""
    authorize_export, current_export = export_checks
    output = await asyncio.to_thread(shared_capture.read, authorize_export, capture_id, **options)
    if output["status"] in {"available", "chunk"} and current_export() is not True:
        return {"status": "disabled"}
    return output


async def _manifest(shared_capture, export_checks, *, capture_id):
    """Return a manifest only for the current authorized capture."""
    return await _authorized_read(shared_capture, export_checks, capture_id)


async def _read_chunk(shared_capture, export_checks, *, capture_id, sha256, index):
    """Read one bounded slice through the same gate as the manifest."""
    if not re.fullmatch(r"[0-9]{1,3}", index) or not re.fullmatch(r"[a-f0-9]{64}", sha256):
        return {"status": "invalid_chunk"}
    return await _authorized_read(
        shared_capture, export_checks, capture_id, sha256=sha256, index=int(index)
    )


def export_handlers(shared_capture, export_checks):
    """Bind server-owned grant rechecks independent of caller-supplied arguments."""
    return {
        "get_solver_capture_export": partial(_manifest, shared_capture, export_checks),
        "read_solver_capture_chunk": partial(_read_chunk, shared_capture, export_checks),
    }
