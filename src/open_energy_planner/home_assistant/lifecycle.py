"""Accept advisory Home Assistant lifecycle events independently of command authority."""

from datetime import UTC, datetime, timedelta

from aiohttp import web

from open_energy_planner.notifications.model import NoticeText, Notification, Severity

HINT_LIFETIME = timedelta(minutes=5)
SENSOR_STARTUP_GRACE = timedelta(minutes=5)
SHUTDOWN_TITLES = {
    "restarting": "Home Assistant is restarting",
    "stopping": "Home Assistant is stopping",
}


class HomeAssistantLifecycle:
    """Track advisory shutdown and startup independently of plan authority."""

    def __init__(self, clock=None):
        """Keep the diagnostic hint process-local."""
        self._clock = clock or (lambda: datetime.now(UTC))
        self._shutdown = None
        self._sensor_grace_until = None

    def register(self, app, mark_command_free):
        """Accept lifecycle hints through the existing authenticated app and peer routes."""

        async def update(request):
            """Change only the lifecycle diagnostic, with no plan or settings mutations."""
            mark_command_free(request)
            try:
                body = await request.json()
            except ValueError:
                raise web.HTTPBadRequest(text="Invalid Home Assistant lifecycle hint") from None
            state = body.get("state") if isinstance(body, dict) else None
            if not isinstance(state, str) or state not in (*SHUTDOWN_TITLES, "started"):
                raise web.HTTPBadRequest(text="Invalid Home Assistant lifecycle hint")
            if state == "started":
                self._started(core_started=body.get("core_started") is True)
            else:
                self._shutdown = state, self._clock()
                self._sensor_grace_until = None
            return web.json_response({"accepted": True})

        app.router.add_post("/v1/ha/lifecycle", update)

    def _started(self, *, core_started):
        """Recognize a Core event or a recently observed shutdown and startup pair."""
        now = self._clock()
        recent_shutdown = self._shutdown is not None and now < self._shutdown[1] + HINT_LIFETIME
        if (core_started or recent_shutdown) and not self.sensor_grace_active():
            self._sensor_grace_until = now + SENSOR_STARTUP_GRACE
        self._shutdown = None

    def sensor_grace_active(self):
        """Defer new sensor outages while Core integrations restore their readings."""
        return self._sensor_grace_until is not None and self._clock() < self._sensor_grace_until

    def notice(self):
        """Expire the inference if there is no fresh startup signal."""
        if self._shutdown is None:
            return None
        state, since = self._shutdown
        if self._clock() >= since + HINT_LIFETIME:
            return None
        return Notification(
            "home-assistant:lifecycle",
            f"home_assistant_{state}",
            NoticeText(
                SHUTDOWN_TITLES[state],
                "Planning waits for current measurements when Home Assistant comes back.",
                level=Severity.INFO,
            ),
            since=since,
        )
