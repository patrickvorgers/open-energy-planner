"""Manage one private solver recording through administrator-only Home Assistant ingress."""

import asyncio

from aiohttp import web

from open_energy_planner.ingress import administrator
from open_energy_planner.runtime.settings_reads import mark_command_free

from .capture_sharing import SharedCapture
from .capture_summary import capture_summary
from .solver_replay import CAPTURE_FILE

_NO_STORE = {"Cache-Control": "no-store"}
_CAPTURE_PATH = "/v1/solver-capture"


def _authorize(request):
    """Reject callers lacking the administrator identity rewritten by Supervisor."""
    mark_command_free(request)
    if not administrator(request):
        raise web.HTTPForbidden(headers=_NO_STORE)


async def _json(request):
    """Only accept JSON, excluding cross-origin simple form submissions."""
    if request.content_type != "application/json":
        raise web.HTTPBadRequest(headers=_NO_STORE)
    try:
        body = await request.json()
    except (ValueError, RecursionError):
        raise web.HTTPBadRequest(headers=_NO_STORE) from None
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(headers=_NO_STORE)
    return body


def _state(capture):
    """Project only scheduling status and the identity and timestamp of the local file."""
    pending = capture.pending()
    saved = capture_summary(capture.directory)
    return {
        "pending": pending,
        "status": saved["status"],
        "capture_id": saved.get("capture_id"),
        "recorded_at": saved.get("file_modified_at"),
    }


def _update(capture, body):
    """Allow one pending recording and preserve a saved file when cancelling."""
    if body == {"mode": "cancel"}:
        capture.cancel()
    elif body == {"mode": "next"} or body == {"mode": "failure"}:
        if not capture.schedule(body["mode"]):
            raise web.HTTPConflict(headers=_NO_STORE)
    else:
        raise web.HTTPBadRequest(headers=_NO_STORE)


def register(app, capture):
    """Bind the owner of the actual worker capture to the local UI routes."""
    sharing = SharedCapture(capture.directory)

    async def status(request):
        """Read or change capture scheduling without requesting a new solve."""
        _authorize(request)
        try:
            if request.method == "PUT":
                await asyncio.to_thread(_update, capture, await _json(request))
            state = await asyncio.to_thread(_state, capture)
        except OSError:
            raise web.HTTPServiceUnavailable(headers=_NO_STORE) from None
        return web.json_response(state, headers=_NO_STORE)

    async def download(request):
        """Return the reviewed file only following an explicit administrator action."""
        _authorize(request)
        body = await _json(request)
        identity = body.get("capture_id")
        if set(body) != {"capture_id"} or not isinstance(identity, str):
            raise web.HTTPBadRequest(headers=_NO_STORE)
        data = await asyncio.to_thread(sharing.download, identity)
        if data is None:
            raise web.HTTPNotFound(headers=_NO_STORE)
        return web.Response(
            body=data,
            content_type="application/json",
            headers={
                **_NO_STORE,
                "Content-Disposition": f'attachment; filename="{CAPTURE_FILE}"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    app.router.add_get(_CAPTURE_PATH, status)
    app.router.add_put(_CAPTURE_PATH, status)
    app.router.add_post(f"{_CAPTURE_PATH}/download", download)
