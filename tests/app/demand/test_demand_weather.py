"""Bounded replaceable weather-adapter fixtures. Never contact the external provider in tests."""

import asyncio
import json
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from aiohttp import web

from open_energy_planner.activities.api import EVENTS
from open_energy_planner.activities.events import Events
from open_energy_planner.background_work import BackgroundWork
from open_energy_planner.installation.location import SiteLocation
from open_energy_planner.storage.adapters.activities import ActivityStore
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
from open_energy_planner.weather.history import OpenMeteoTemperatureSource, TemperatureHistoryPaused
from open_energy_planner.weather.model import TemperatureHour
from open_energy_planner.weather.service import (
    TemperatureHistoryRecipient,
    WeatherPolling,
    register_history,
)
from tests.app.demand.test_demand import START


@pytest.fixture
def weather_documents(tmp_path):
    """Open the same durable weather namespace used by the historical temperature service."""
    with closing(SqlPlanRepository(tmp_path)) as repository:
        yield SqlDocuments(repository.engine, "weather")


class Response:
    """Provide the narrow async HTTP response contract used by the weather adapter."""

    def __init__(self, body):
        """Bind bytes and expose the streaming body interface without a network."""
        self.raw = body
        self.content = self

    async def __aenter__(self):
        """Return this successful isolated response."""
        return self

    async def __aexit__(self, *_args):
        """Close the fixture context without suppressing validation failures."""

    def raise_for_status(self):
        """Represent a successful HTTP status."""

    async def iter_chunked(self, size):
        """Yield bounded stream parts so response-size protection is exercised."""
        for index in range(0, len(self.raw), size):
            yield self.raw[index : index + size]


class Session:
    """Capture exact provider parameters while returning independent temperature fixtures."""

    def __init__(self, *, unit="°C", oversized=False):
        """Select valid/malformed units or an oversized response."""
        self.calls, self.unit, self.oversized = [], unit, oversized

    def get(self, url, **kwargs):
        """Return two hourly values with an explicit missing temperature, never zero substitution."""
        self.calls.append((url, kwargs))
        raw = json.dumps(
            {
                "hourly_units": {"temperature_2m": self.unit},
                "hourly": {
                    "time": [START.timestamp() - 3600, START.timestamp()],
                    "temperature_2m": [5, None],
                },
            }
        ).encode()
        return Response(b"x" * (2 * 1024 * 1024 + 1) if self.oversized else raw)


class AnnualSession:
    """Return complete synthetic Celsius data within each requested annual interval."""

    def __init__(self):
        """Keep exact requests and one controlled archive failure without external traffic."""
        self.calls = []
        self.failure_start = None
        self.recent_offset = 0
        self.recent_missing = None
        self.recent_unordered = False

    def get(self, url, **kwargs):
        """Serve every requested historical hour with a location-specific Celsius value."""
        params = kwargs["params"]
        self.calls.append((url, dict(params)))
        if self.failure_start and params.get("start_date") == self.failure_start:
            raise OSError("Synthetic archive failure")
        start = datetime.fromisoformat(params.get("start_date", "2026-06-01")).replace(tzinfo=UTC)
        end = datetime.fromisoformat(params.get("end_date", "2026-06-02")).replace(
            tzinfo=UTC
        ) + timedelta(days=1)
        times = [
            int((start + timedelta(hours=index)).timestamp())
            for index in range(int((end - start).total_seconds() / 3600))
        ]
        assert len(times) <= 9000
        temperature = params["latitude"] - 47
        values = [temperature] * len(times)
        if url.endswith("/forecast"):
            values = [
                None if stamp == self.recent_missing else temperature + self.recent_offset
                for stamp in times
            ]
            if self.recent_unordered:
                times[0], times[1] = times[1], times[0]
        return Response(
            json.dumps(
                {
                    "hourly_units": {"temperature_2m": "°C"},
                    "hourly": {
                        "time": times,
                        "temperature_2m": values,
                    },
                }
            ).encode()
        )


def test_weather_adapter_uses_ha_location_units_receipt_time_and_daily_archive_cache(
    weather_documents,
):
    """Use HA coordinates and keep a missing temperature absent on repeated reads."""

    async def scenario():
        """Exercise real adapter normalization with bounded fake HTTP, without external traffic."""
        session = Session()
        source = OpenMeteoTemperatureSource(session, weather_documents)
        location = SiteLocation(52, 6, "Europe/Amsterdam")
        result = await source.read(location, START)
        assert len(result) == 1
        assert result[0].celsius == 5
        assert result[0].known_at == START
        await source.read(location, START)
        assert len(session.calls) == 4
        assert session.calls[0][1]["params"]["latitude"] == 52
        assert session.calls[0][1]["params"]["longitude"] == 6
        assert session.calls[2][1]["params"]["end_date"] == START.date().isoformat()

    asyncio.run(scenario())


def test_historical_temperature_includes_completed_hours_on_the_present_day(weather_documents):
    """A completed midday load sample has weather while the ongoing hour stays excluded."""
    now = START.replace(hour=12, minute=15)
    session = AnnualSession()
    source = OpenMeteoTemperatureSource(session, weather_documents)
    rows = asyncio.run(source.read(SiteLocation(52, 6, "Europe/Amsterdam"), now))
    today = [row.start.hour for row in rows if row.start.date() == now.date()]
    assert today == list(range(12))


@pytest.mark.parametrize("options", [{"unit": "°F"}, {"oversized": True}])
def test_weather_adapter_rejects_wrong_units_and_unbounded_responses(options, weather_documents):
    """Fahrenheit or an oversized provider response cannot silently become usable Celsius model input."""

    async def scenario():
        """Reject malformed provider evidence before it reaches the forecaster."""
        with pytest.raises(ValueError):
            await OpenMeteoTemperatureSource(Session(**options), weather_documents).read(
                SiteLocation(52, 6, "Europe/Amsterdam"), START
            )

    asyncio.run(scenario())


def test_temperature_history_covers_all_loaded_years_with_bounded_cached_queries(weather_documents):
    """Older consumer history extends weather requests without enlarging a response or backdating receipt."""

    async def scenario():
        """Generate one independent real-hour response per query and retain closed years on refresh."""

        session = AnnualSession()
        source = OpenMeteoTemperatureSource(
            session, weather_documents, history_start=lambda: datetime(2022, 3, 1, tzinfo=UTC)
        )
        now = datetime(2026, 6, 1, tzinfo=UTC)
        location = SiteLocation(52, 6, "Europe/Amsterdam")
        hours = await source.read(location, now)
        assert hours[0].start == datetime(2022, 3, 1, tzinfo=UTC)
        assert len(hours) > 3 * 365 * 24
        assert all(hour.known_at == now for hour in hours)
        assert len(session.calls) == 6
        updated = await source.read(location, now + timedelta(days=1))
        assert len(session.calls) == 8
        assert session.calls[-2][1]["start_date"] == "2026-05-25"
        assert session.calls[-2][1]["end_date"] == "2026-05-25"
        assert updated[0] == hours[0]

    asyncio.run(scenario())


def test_temperature_cache_remains_bounded_as_the_daily_lookback_rolls(weather_documents):
    """Rolling historical coverage fetches only newly needed archive days after the first read."""

    async def scenario():
        """Independently check the entire returned time coverage while the previous-year start advances."""
        session = AnnualSession()
        source = OpenMeteoTemperatureSource(session, weather_documents)
        location = SiteLocation(52, 6, "Europe/Amsterdam")
        now = datetime(2026, 6, 1, tzinfo=UTC)
        for offset in range(5):
            current = now + timedelta(days=offset)
            hours = await source.read(location, current)
            first = current - timedelta(days=367)
            end = current
            expected = {
                first + timedelta(hours=index)
                for index in range(int((end - first).total_seconds() / 3600))
            }
            assert {hour.start for hour in hours} == expected
            assert all(hour.celsius == 5 and hour.known_at <= current for hour in hours)
        assert len(session.calls) == 11
        assert all(params["start_date"] == params["end_date"] for _, params in session.calls[3::2])

    asyncio.run(scenario())


def test_temperature_cache_tracks_history_start_and_location_without_losing_annual_reuse(
    weather_documents,
):
    """Extend and shorten historical coverage, reuse unchanged annual requests and isolate site temperatures."""

    async def scenario():
        """Change the existing history callback and HA coordinates while observing actual bounded requests."""
        session = AnnualSession()
        history_start = datetime(2022, 3, 1, tzinfo=UTC)
        source = OpenMeteoTemperatureSource(
            session, weather_documents, history_start=lambda: history_start
        )
        now = datetime(2026, 6, 1, tzinfo=UTC)
        location = SiteLocation(52, 6, "Europe/Amsterdam")
        await source.read(location, now)
        history_start = datetime(2024, 3, 1, tzinfo=UTC)
        calls_before = len(session.calls)
        shortened = await source.read(location, now)
        assert shortened[0].start == history_start
        assert len(session.calls) - calls_before == 1
        history_start = datetime(2022, 3, 1, tzinfo=UTC)
        extended = await source.read(location, now)
        assert extended[0].start == history_start
        changed = await source.read(SiteLocation(53, 6, "Europe/Amsterdam"), now)
        assert {hour.start for hour in changed} == {hour.start for hour in extended}
        assert all(hour.celsius == 6 for hour in changed)
        assert len(session.calls) - calls_before == 8

    asyncio.run(scenario())


def test_temperature_archive_failure_keeps_last_complete_history_and_bounds_partial_retries(
    weather_documents,
):
    """A failed archive refresh preserves accepted history and retries the outstanding days."""

    async def scenario():
        """Fail the current-year fetch after the preceding annual response, then recover the same request."""
        session = AnnualSession()
        source = OpenMeteoTemperatureSource(session, weather_documents)
        now = datetime(2026, 6, 1, tzinfo=UTC)
        location = SiteLocation(52, 6, "Europe/Amsterdam")
        await source.read(location, now)
        accepted, accepted_key = source.past, source.past_key
        session.failure_start = "2026-05-25"
        for offset in (1, 2):
            with pytest.raises(OSError, match="Synthetic archive failure"):
                await source.read(location, now + timedelta(days=offset))
            assert source.past == accepted and source.past_key == accepted_key
        session.failure_start = None
        calls_before = len(session.calls)
        recovered = await source.read(location, now + timedelta(days=2))
        assert len(session.calls) - calls_before == 2
        assert source.past_key != accepted_key
        assert recovered[0].start == now + timedelta(days=2 - 367)
        assert all(hour.celsius == 5 for hour in recovered)
        assert session.calls[-2][1]["start_date"] == "2026-05-25"
        assert session.calls[-2][1]["end_date"] == "2026-05-26"

    asyncio.run(scenario())


def test_cached_training_temperatures_survive_restart_and_refresh_in_place(weather_documents):
    """Restart, a clock correction and a provider gap preserve accepted daily observations."""

    async def scenario():
        """Reload real persisted observations through a separate provider and document reader."""
        first = AnnualSession()
        location = SiteLocation(52, 6, "Europe/Amsterdam")
        now = datetime(2026, 6, 1, 12, tzinfo=UTC)
        original = await OpenMeteoTemperatureSource(first, weather_documents).read(location, now)
        first_count = len(list(weather_documents.iter_prefix("temperature-day-")))
        second = AnnualSession()
        reopened = SqlDocuments(weather_documents.engine, "weather")
        source = OpenMeteoTemperatureSource(second, reopened)
        assert await source.read(location, now) == original
        assert [url.rsplit("/", 1)[-1] for url, _ in second.calls] == ["forecast"]
        assert await source.read(location, now - timedelta(minutes=1)) == original[:-1]
        second.recent_missing = int(original[-1].start.timestamp())
        assert await source.read(location, now + timedelta(minutes=15)) == original
        second.recent_missing = None
        second.recent_offset = 2
        refreshed = await source.read(location, now + timedelta(minutes=30))
        assert refreshed[0] == original[0]
        assert refreshed[-1].celsius == 7
        assert refreshed[-1].known_at == now + timedelta(minutes=30)
        assert len(list(reopened.iter_prefix("temperature-day-"))) == first_count

    asyncio.run(scenario())


def test_invalid_recent_response_leaves_valid_receipts_until_a_corrected_retry(weather_documents):
    """Validate the complete response before updating changed hours and retaining omitted evidence."""

    async def scenario():
        """Exercise normalized HTTP values through mutable SQL days and a fresh reader."""
        session = AnnualSession()
        location = SiteLocation(52, 6, "Europe/Amsterdam")
        now = datetime(2026, 6, 1, 12, tzinfo=UTC)
        source = OpenMeteoTemperatureSource(session, weather_documents)
        original = await source.read(location, now)
        stored = list(weather_documents.iter_prefix("temperature-day-"))

        session.recent_offset = 2
        session.recent_missing = int(original[-1].start.timestamp())
        session.recent_unordered = True
        with pytest.raises(ValueError, match="Unordered weather timestamps"):
            await source.read(location, now + timedelta(minutes=15))
        assert list(weather_documents.iter_prefix("temperature-day-")) == stored

        session.recent_unordered = False
        observed = now + timedelta(minutes=30)
        updated = await source.read(location, observed)
        assert updated[0] == original[0]
        assert updated[-1] == original[-1]
        assert updated[-2].start == original[-2].start
        assert updated[-2].celsius == 7
        assert updated[-2].known_at == observed

        documents = SqlDocuments(weather_documents.engine, "weather")
        reopened = OpenMeteoTemperatureSource(session, documents)
        assert await reopened.read(location, now + timedelta(minutes=45)) == updated

    asyncio.run(scenario())


def test_corrected_temperature_receipts_feed_only_eligible_daily_models(weather_documents):
    """Feed actual provider receipts into the daily model archive and preserve as-of training."""
    from unittest.mock import patch

    from open_energy_planner.demand.calculation.forecasting import RidgeDemandModel
    from open_energy_planner.demand.calculation.model import DemandConfiguration, EnergyTerm
    from open_energy_planner.demand.training import daily_models
    from tests.app.demand.daily_training_support import NOW, samples_before

    async def receipts():
        """Refresh one historical UTC hour while retaining an omitted original."""
        session = AnnualSession()
        location = SiteLocation(52, 6, "Europe/Amsterdam")
        source = OpenMeteoTemperatureSource(session, weather_documents)
        original = await source.read(location, NOW)
        session.recent_offset = 2
        session.recent_missing = int((NOW - timedelta(hours=1)).timestamp())
        corrected = await source.read(location, NOW + timedelta(minutes=30))
        return original, corrected

    original, corrected = asyncio.run(receipts())
    documents = SqlDocuments(weather_documents.engine, "demand")
    configuration = DemandConfiguration("Europe/Amsterdam", 3000, (EnergyTerm("sensor.house", 1),))
    samples = samples_before(NOW)
    options = {"weather_sensitive": True, "include_weather": False}
    changed_hour, omitted_hour = (sample.start for sample in samples[-2:])

    with patch.object(RidgeDemandModel, "fit", wraps=RidgeDemandModel.fit) as fit:
        first = daily_models(
            documents, configuration, samples, NOW, temperatures=original, **options
        )
        (initial_receipt,) = documents.iter_prefix("active-training-")
        assert initial_receipt["complete"] is True
        assert set(first) == {"baseline", "ridge"}
        assert first["ridge"].temperature_enabled is True

        historical = daily_models(
            None, configuration, samples, NOW, temperatures=corrected, **options
        )
        assert historical["ridge"].temperature_enabled is False
        as_of = {hour.start: hour for hour in fit.call_args.kwargs["temperatures"]}
        assert changed_hour not in as_of
        assert as_of[omitted_hour].known_at == NOW

        reopened = SqlDocuments(weather_documents.engine, "demand")
        later = NOW + timedelta(minutes=45)
        cached = daily_models(
            reopened, configuration, samples, later, temperatures=corrected, **options
        )
        assert cached == first
        assert list(reopened.iter_prefix("active-training-")) == [initial_receipt]
        assert fit.call_count == 2

        tomorrow = NOW + timedelta(days=1)
        updated = daily_models(
            reopened, configuration, samples, tomorrow, temperatures=corrected, **options
        )
        assert updated["ridge"].temperature_enabled is True
        assert updated["ridge"] != first["ridge"]
        admitted = {hour.start: hour for hour in fit.call_args.kwargs["temperatures"]}
        assert admitted[changed_hour].celsius == 7
        assert admitted[changed_hour].known_at == NOW + timedelta(minutes=30)
        assert admitted[omitted_hour] == as_of[omitted_hour]
        (receipt,) = reopened.iter_prefix("active-training-")
        assert receipt["binding"] == initial_receipt["binding"]
        assert receipt["input_version"] != initial_receipt["input_version"]
        assert receipt["day"] == tomorrow.date().isoformat()
        assert (
            daily_models(
                documents, configuration, samples, tomorrow, temperatures=corrected, **options
            )
            == updated
        )
        assert fit.call_count == 3


def test_temperature_archive_pauses_between_years_and_reuses_saved_dates(weather_documents):
    """Finish one durable year then defer the next one until planning has released capacity."""
    site = SiteLocation(52, 5, "Europe/Amsterdam")
    session = AnnualSession()
    source = OpenMeteoTemperatureSource(
        session, weather_documents, history_start=lambda: datetime(2024, 12, 30, tzinfo=UTC)
    )
    with pytest.raises(TemperatureHistoryPaused):
        asyncio.run(source.read(site, START, stopping=lambda: bool(session.calls)))
    assert len(session.calls) == 1
    assert session.calls[0][1]["start_date"] == "2024-12-30"
    assert asyncio.run(source.read(site, START))
    assert sum(parameters.get("start_date") == "2024-12-30" for _, parameters in session.calls) == 1


def test_initial_temperature_progress_reopens_on_earlier_recorder_history(
    weather_documents, monkeypatch
):
    """A completed temperature window becomes pending when an older measurement range is discovered."""

    async def verify():
        """Exercise the shared scheduler using a real activity store and a synthetic provider."""
        from open_energy_planner.weather import service as weather_service

        clock = [datetime(2026, 12, 20, 23, 30, tzinfo=UTC)]
        monkeypatch.setattr(
            weather_service, "datetime", SimpleNamespace(now=lambda _zone: clock[0])
        )
        oldest = clock[0] - timedelta(days=100)
        location = SiteLocation(52, 6, "Europe/Amsterdam")
        work = BackgroundWork()
        live = SimpleNamespace(report=SimpleNamespace(location=location), background_work=work)
        reads, received = [], asyncio.Queue()
        polled = asyncio.Event()

        async def poll_checkpoint(delay):
            """Acknowledge the real weather loop reaching its next wait."""
            polled.set()
            await asyncio.sleep(delay)

        monkeypatch.setattr(
            weather_service,
            "asyncio",
            SimpleNamespace(**{**vars(asyncio), "sleep": poll_checkpoint}),
        )

        async def read(site, now):
            """Return a completed temperature response for the requested site."""
            assert site == location
            reads.append(oldest)
            start = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
            return (TemperatureHour(start, 5, now),)

        @asynccontextmanager
        async def factory():
            """Supply only the controlled historical weather provider."""
            yield SimpleNamespace(read=read)

        def receive(rows):
            """Signal actual accepted temperature evidence, ignoring the initial location reset."""
            if rows:
                received.put_nowait(rows)

        app = web.Application()
        app[EVENTS] = Events(ActivityStore(weather_documents.engine))
        register_history(
            app,
            live,
            asyncio.Lock(),
            weather_documents,
            WeatherPolling(factory=factory, oldest_history=lambda: oldest, poll_seconds=0.01),
            TemperatureHistoryRecipient(needs_history=lambda: True, receive_history=receive),
        )
        lifecycle = app.cleanup_ctx[-1](app)
        work.planning.set()
        await anext(lifecycle)
        try:
            await asyncio.wait_for(polled.wait(), 3)
            assert reads == []
            assert not work.progress_for("Historical temperatures").complete
            work.planning.clear()
            await asyncio.wait_for(received.get(), 3)
            assert work.progress_for("Historical temperatures").complete
            polled.clear()
            clock[0] += timedelta(hours=1)
            await asyncio.wait_for(polled.wait(), 3)
            assert len(reads) == 1
            assert work.progress_for("Historical temperatures").complete
            work.planning.set()
            polled.clear()
            oldest -= timedelta(days=700)
            assert not work.progress_for("Historical temperatures").complete
            await asyncio.wait_for(polled.wait(), 3)
            assert len(reads) == 1
            work.planning.clear()
            await asyncio.wait_for(received.get(), 3)
            assert len(reads) == 2 and reads[1] == oldest
            assert work.progress_for("Historical temperatures").complete
        finally:
            await lifecycle.aclose()

    asyncio.run(verify())


def test_temperature_pauses_between_missing_date_groups_in_the_same_year(weather_documents):
    """A gap request is persisted before a foreground plan prevents the next network request."""

    async def verify():
        """Seed one known date so the same annual archive read has two separate missing groups."""
        site = SiteLocation(52, 5, "Europe/Amsterdam")
        session = AnnualSession()
        now = datetime(2026, 6, 1, tzinfo=UTC)
        first = datetime(2025, 5, 30, tzinfo=UTC).date()
        middle = first + timedelta(days=2)
        source = OpenMeteoTemperatureSource(session, weather_documents)
        params = {
            "latitude": site.latitude,
            "longitude": site.longitude,
            "hourly": "temperature_2m",
            "timezone": "UTC",
            "timeformat": "unixtime",
        }
        await source._archive_days(params, middle, middle, now)
        with pytest.raises(TemperatureHistoryPaused):
            await source.read(site, now, stopping=lambda: len(session.calls) >= 2)
        assert len(session.calls) == 2
        assert session.calls[-1][1]["start_date"] == first.isoformat()
        assert session.calls[-1][1]["end_date"] == (middle - timedelta(days=1)).isoformat()
        assert await source.read(site, now)
        assert sum(row["start_date"] == first.isoformat() for _, row in session.calls) == 1

    asyncio.run(verify())
