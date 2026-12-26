"""Accept measured quarter evidence from the authenticated Home Assistant peer."""

from datetime import UTC, datetime

from aiohttp import web

from open_energy_planner.storage.writes import complete_write


def register_peak_history(request):
    """Expose the optional recorder handoff on the normal authenticated peer connection."""
    history = request.store.monthly_peak.recorded
    history.catalogue = request.membership

    async def receive_peak_history(http_request):
        """Reject expired windows and store evidence off loop without holding the HTTP read open."""
        async with request.lock:
            now = datetime.now(UTC)
            live_report = request.live.report if request.live else None
            if live_report is None or live_report.location is None:
                raise web.HTTPConflict(text="Grid peak history request is unavailable")
            expected = history.request(request.store.current, now, live_report.location.timezone)
            if expected is None:
                raise web.HTTPConflict(text="Grid peak history request changed")
            try:
                cancellation = await complete_write(
                    history.accept, expected, await http_request.json()
                )
            except (TypeError, KeyError, ValueError):
                raise web.HTTPBadRequest(text="Invalid grid peak history") from None
            if cancellation is not None:
                raise cancellation
        return web.json_response({"accepted": True})

    request.app.router.add_post("/v1/ha/monthly-peak", receive_peak_history)
