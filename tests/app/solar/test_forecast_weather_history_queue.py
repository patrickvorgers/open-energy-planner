"""Exercise newly complete original-weather runs after the accepted history range changes."""

import asyncio
from datetime import UTC, datetime, timedelta

from open_energy_planner.solar.storage import SolarStore
from open_energy_planner.weather.provider import OpenMeteoWeatherSource
from tests.app.solar.support import SITE
from tests.app.solar.test_forecast_weather import INITIALIZED, FrozenRunSession
from tests.database.support.archive import make_store


def requested_runs(session):
    """Read the fixed provider initialization on every actual weather request."""
    return [
        datetime.fromisoformat(options["params"]["run"]).replace(tzinfo=UTC)
        for _, options in session.calls
    ]


def test_new_original_weather_is_admitted_ahead_of_out_of_range_pending_runs(tmp_path):
    """Shortening history cannot block newly complete originals or lose recoverable earlier ones."""

    async def scenario():
        """Advance provider time and the accepted measurement boundary independently."""
        now = INITIALIZED + timedelta(hours=8)
        oldest_original = INITIALIZED - timedelta(days=3)
        first_measurement = [oldest_original]
        session = FrozenRunSession()
        source = OpenMeteoWeatherSource(
            session, make_store(tmp_path, SolarStore), history_start=lambda: first_measurement[0]
        )
        initial = await source.import_runs(SITE, now)
        assert [row.initialized_at for row in initial] == [oldest_original]

        await source.import_runs(SITE, now + timedelta(days=6))
        assert requested_runs(session) == [
            oldest_original,
            *(oldest_original + timedelta(days=offset) for offset in range(6, 2, -1)),
        ]

        newest = oldest_original + timedelta(days=7)
        newest_receipt = now + timedelta(days=7)
        first_measurement[0] = newest
        session.calls.clear()
        accepted = await source.import_runs(SITE, newest_receipt)
        assert requested_runs(session) == [newest]
        assert accepted[-1].initialized_at == newest
        assert accepted[-1].received_at == newest_receipt
        assert accepted[-1].available_at is None

        first_measurement[0] = oldest_original
        session.calls.clear()
        recovered = await source.import_runs(SITE, newest_receipt + timedelta(minutes=5))
        assert requested_runs(session) == [
            oldest_original + timedelta(days=2),
            oldest_original + timedelta(days=1),
        ]
        assert recovered[-1] == accepted[-1]
        assert len(recovered) == 8

        reopened_session = FrozenRunSession("failure")
        reopened = OpenMeteoWeatherSource(reopened_session, make_store(tmp_path, SolarStore))
        assert (
            await reopened.read_run(SITE, newest, None, newest_receipt + timedelta(hours=1))
            == accepted[-1]
        )
        assert reopened_session.calls == []

    asyncio.run(scenario())


def test_original_backfill_stops_at_the_run_boundary_and_reuses_the_saved_run(tmp_path):
    """Keep the next run queued when planning takes priority during the current import."""

    async def verify():
        now = INITIALIZED + timedelta(hours=8)
        oldest = INITIALIZED - timedelta(days=6)
        session = FrozenRunSession()
        source = OpenMeteoWeatherSource(
            session, make_store(tmp_path, SolarStore), history_start=lambda: oldest
        )
        first = await source.import_runs(SITE, now, stopping=lambda: bool(session.calls))
        assert len(first) == 1
        assert source.initial_history_progress() == (1, 4)
        result = await source.import_runs(SITE, now)
        assert len(result) == 4
        assert len(set(requested_runs(session))) == len(session.calls) == 4
        assert source.initial_history_progress() == (4, 4)

    asyncio.run(verify())
