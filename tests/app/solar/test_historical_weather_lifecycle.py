"""Trace original forecast evidence from the live installation owner into Solar training."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

from aiohttp import web

from open_energy_planner.background_work import BackgroundWork
from open_energy_planner.solar.runtime import SolarRuntime
from open_energy_planner.solar.storage import SolarStore
from open_energy_planner.weather import service
from open_energy_planner.weather.provider import OpenMeteoWeatherSource
from tests.app.solar.support import SITE, plant, weather
from tests.app.solar.test_forecast_weather import INITIALIZED, FrozenRunSession
from tests.database.support.archive import make_store


def test_new_site_import_accepts_eligible_originals_after_measurement_boundary_changes(
    tmp_path, monkeypatch, caplog
):
    """Discard obsolete-site failures, then publish new eligible originals to the current Solar runtime."""

    async def scenario():
        """Control service polls while using the real provider parser, cache and consumer binding."""
        now = INITIALIZED + timedelta(hours=8)
        oldest_original = INITIALIZED - timedelta(days=3)
        new_site = replace(SITE, longitude=SITE.longitude + 1)
        live = SimpleNamespace(
            report=SimpleNamespace(location=SITE), background_work=BackgroundWork()
        )
        first = [oldest_original]
        clock = [now]
        polls, advances = asyncio.Queue(), asyncio.Queue()
        idle = asyncio.Event()
        store = make_store(tmp_path, SolarStore)
        runtime = SolarRuntime(store)
        runtime.configure(plant())

        class Clock(datetime):
            """Expose an explicit current time for both Weather lifecycle tasks."""

            @classmethod
            def now(cls, tz=None):
                """Return the chosen instant in the time zone the lifecycle requests."""
                return clock[0].astimezone(tz) if tz else clock[0]

        class RetargetingSession(FrozenRunSession):
            """Move Home Assistant to its new site while the obsolete original run fails."""

            def get(self, url, **kwargs):
                """Interrupt the old-site request, then return valid current-site originals."""
                if kwargs["params"]["longitude"] == SITE.longitude:
                    live.report.location = new_site
                    raise OSError("Old synthetic weather request failed")
                return super().get(url, **kwargs)

        async def pause(_delay):
            """Advance the original-run lifecycle only between completed provider attempts."""
            if asyncio.current_task().get_coro().__name__ == "update_original_runs":
                polls.put_nowait(None)
                await advances.get()
            else:
                await idle.wait()

        source = OpenMeteoWeatherSource(RetargetingSession(), store, history_start=lambda: first[0])

        @asynccontextmanager
        async def provider():
            """Expose the actual bounded provider with synthetic transport only."""
            yield source

        async def receive(location, runs):
            """Publish complete original runs through the Solar-owned cohort admission."""
            runtime.set_forecast_runs(location, runs, authoritative=False)

        async def advance(instant):
            """Release one import poll after changing the owner's clock."""
            clock[0] = instant
            advances.put_nowait(None)
            await asyncio.wait_for(polls.get(), 15)

        monkeypatch.setattr(service, "datetime", Clock)
        monkeypatch.setattr(
            service,
            "asyncio",
            SimpleNamespace(
                create_task=asyncio.create_task,
                current_task=asyncio.current_task,
                sleep=pause,
                CancelledError=asyncio.CancelledError,
            ),
        )
        app = web.Application()
        service.register(
            app,
            live,
            asyncio.Lock(),
            store,
            service.WeatherPolling(
                factory=provider, oldest_history=lambda: first[0], poll_seconds=5
            ),
            service.LiveWeatherRecipients(
                needs_live=lambda: False,
                receive_live=lambda _location, _publication: None,
                needs_original_runs=lambda: True,
                receive_original_runs=receive,
            ),
        )
        lifecycle = app.cleanup_ctx[0](app)
        await anext(lifecycle)
        try:
            await asyncio.wait_for(polls.get(), 15)
            assert live.report.location == new_site
            assert not any(
                "Historical weather run import failed" in row.message for row in caplog.records
            )
            runtime.set_weather(new_site, weather(now))
            await advance(now)
            assert [run.initialized_at for run in runtime.forecast_runs] == [oldest_original]

            await advance(now + timedelta(days=6))
            assert len(runtime.forecast_runs) == 5
            first[0] = oldest_original + timedelta(days=7)
            newest_receipt = now + timedelta(days=7)
            await advance(newest_receipt)
            original = runtime.forecast_runs[-1]
            assert original.initialized_at == first[0]
            assert original.received_at == newest_receipt
            assert original.available_at is None

            first[0] = oldest_original
            await advance(newest_receipt + timedelta(minutes=5))
            assert len(runtime.forecast_runs) == 8
            assert runtime.forecast_runs[-1] == original
        finally:
            await lifecycle.aclose()

    asyncio.run(scenario())
