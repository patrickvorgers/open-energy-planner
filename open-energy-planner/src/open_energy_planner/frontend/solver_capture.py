"""Manage one private solver recording through administrator-only Home Assistant ingress."""

import asyncio

from aiohttp import web

from ..runtime.diagnostics.capture_sharing import SharedCapture

_NO_STORE = {"Cache-Control": "no-store"}
_CAPTURE_PATH = "/v1/solver-capture"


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


def _state(capture, sharing):
    """Project only scheduling status and the reviewed identity of the local file."""
    pending = capture.pending()
    saved = sharing.status()
    return {
        "pending": pending,
        "status": saved["status"],
        "capture_id": saved.get("capture_id"),
        "sha256": saved.get("sha256"),
        "recorded_at": saved.get("recorded_at"),
    }


def _update(capture, body):
    """Allow one pending recording and preserve a saved file when cancelling."""
    if body == {"mode": "cancel"}:
        capture.cancel()
        return
    if body not in ({"mode": "next"}, {"mode": "failure"}):
        raise web.HTTPBadRequest(headers=_NO_STORE)
    if not capture.schedule(body["mode"]):
        raise web.HTTPConflict(headers=_NO_STORE)


def register(app, capture, *, administrator, mark_command_free):
    """Bind the owner of the actual worker capture to the local UI routes."""
    sharing = SharedCapture(capture.directory)

    def authorize(request):
        """Use the app's trusted ingress administrator check before any capture access."""
        mark_command_free(request)
        if not administrator(request):
            raise web.HTTPForbidden(headers=_NO_STORE)

    async def status(request):
        """Read or change capture scheduling without requesting a new solve."""
        authorize(request)
        try:
            if request.method == "PUT":
                await asyncio.to_thread(_update, capture, await _json(request))
            state = await asyncio.to_thread(_state, capture, sharing)
        except OSError:
            raise web.HTTPServiceUnavailable(headers=_NO_STORE) from None
        return web.json_response(state, headers=_NO_STORE)

    async def download(request):
        """Return the reviewed file only following an explicit administrator action."""
        authorize(request)
        body = await _json(request)
        identity = body.get("capture_id")
        digest = body.get("sha256")
        if set(body) != {"capture_id", "sha256"} or not all(
            isinstance(value, str) for value in (identity, digest)
        ):
            raise web.HTTPBadRequest(headers=_NO_STORE)
        reviewed = await asyncio.to_thread(sharing.download, identity, digest)
        if reviewed is None:
            raise web.HTTPNotFound(headers=_NO_STORE)
        filename = f"solver-capture-{reviewed.recorded_at:%Y-%m-%d_%H-%M-%SZ}.json"
        return web.Response(
            body=reviewed.data,
            content_type="application/json",
            headers={
                **_NO_STORE,
                "Content-Disposition": f'attachment; filename="{filename}"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    app.router.add_get(_CAPTURE_PATH, status)
    app.router.add_put(_CAPTURE_PATH, status)
    app.router.add_post(f"{_CAPTURE_PATH}/download", download)
