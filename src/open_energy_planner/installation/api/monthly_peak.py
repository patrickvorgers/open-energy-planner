"""Accept measured quarter evidence from the authenticated Home Assistant peer."""

from datetime import UTC, datetime

from aiohttp import web

from open_energy_planner.home_assistant.routes import MONTHLY_PEAK_PATH, PEER_AUTHORIZATION
from open_energy_planner.pairing import PAIRING_KEY
from open_energy_planner.storage.writes import complete_write


def authorized_recorder_peer(request):
    """Only accept automatic peak evidence from the confirmed paired HA peer."""
    pairing = request.app.get(PAIRING_KEY)
    return bool(pairing and pairing.authorized(request.headers.get(PEER_AUTHORIZATION, "")))


def register_peak_history(request):
    """Expose the optional recorder handoff on the normal authenticated peer connection."""
    history = request.store.monthly_peak.recorded
    history.catalogue = request.membership

    async def receive_peak_history(http_request):
        """Reject expired windows and store evidence off loop without holding the HTTP read open."""
        if not authorized_recorder_peer(http_request):
            raise web.HTTPForbidden()
        try:
            body = await http_request.json()
        except ValueError:
            raise web.HTTPBadRequest(text="Invalid grid peak history") from None
        async with request.lock:
            if not authorized_recorder_peer(http_request):
                raise web.HTTPForbidden()
            now = datetime.now(UTC)
            live = request.live
            if not (live and live.report and live.report.location):
                raise web.HTTPConflict(text="Grid peak history request is unavailable")
            if live.background_work.planning.is_set():
                raise web.HTTPConflict(text="Grid peak history waits for planning")
            expected = history.request(request.store.current, now, live.report.location.timezone)
            if expected is None:
                raise web.HTTPConflict(text="Grid peak history request changed")
            try:
                cancellation = await complete_write(history.accept, expected, body)
            except (TypeError, KeyError, ValueError):
                raise web.HTTPBadRequest(text="Invalid grid peak history") from None
            if cancellation is not None:
                raise cancellation
        return web.json_response({"accepted": True})

    request.app.router.add_post(MONTHLY_PEAK_PATH, receive_peak_history)
