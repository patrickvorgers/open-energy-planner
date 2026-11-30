"""Both weather caches verify shared immutable value blocks while retaining their own receipts."""

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import event

from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.series import SeriesArchive
from open_energy_planner.weather.history_cache import HistoricalWeatherCache
from open_energy_planner.weather.model import WeatherHour
from open_energy_planner.weather.provider import ARCHIVE_URL, forecast_weather_query
from open_energy_planner.weather.run import ForecastWeatherRun
from open_energy_planner.weather.run_cache import ForecastWeatherCache
from tests.app.solar.support import SITE


def weather_hours(start, count, received):
    """Produce normalized hourly values whose physical identity does not depend on retrieval."""
    rows = []
    for offset in range(count):
        instant = start + timedelta(hours=offset)
        radiation = 400 if 6 <= instant.hour < 18 else 0
        rows.append(WeatherHour(instant, radiation, radiation, 0, 14, 2, received))
    return tuple(rows)


@pytest.mark.parametrize("forecast_first", [False, True])
def test_historical_and_frozen_weather_share_blocks_with_independent_receipts(
    settlement, forecast_first
):
    """Both publication orders reuse two complete common days and reject tampered shared evidence."""
    _runtime, _store, _maintenance, engine, _plans = settlement
    documents = SqlDocuments(engine, "weather")
    archive = SeriesArchive(documents)
    month, original = HistoricalWeatherCache(archive), ForecastWeatherCache(archive)
    initialized = datetime(2026, 3, 1, tzinfo=UTC)
    first, last = date(2026, 3, 1), date(2026, 3, 3)
    query = forecast_weather_query(SITE, initialized)
    params = {"latitude": 52, "longitude": 6, "timezone": "UTC"}
    historical_receipt = initialized + timedelta(days=31)
    run_receipt = initialized + timedelta(hours=3)
    history = weather_hours(initialized - timedelta(hours=1), 72, historical_receipt)
    run = ForecastWeatherRun(
        initialized_at=initialized,
        received_at=run_receipt,
        location_version=query["location_version"],
        hours=weather_hours(initialized, 95, run_receipt),
    )

    if forecast_first:
        original.write(query, run)
    month.write(ARCHIVE_URL, params, first, last, history)
    if not forecast_first:
        original.write(query, run)

    [historical_manifest] = list(documents.iter_prefix("weather-cache-data-"))
    [run_manifest] = list(documents.iter_prefix("forecast-weather-data-"))
    historical_blocks = {row["day"]: row["block"] for row in historical_manifest["blocks"]}
    run_blocks = {row["day"]: row["block"] for row in run_manifest["blocks"]}
    shared = set(historical_blocks.values()) & set(run_blocks.values())
    assert shared == {historical_blocks["2026-03-01"], historical_blocks["2026-03-02"]}
    assert all(
        not row["receipts"] for row in historical_manifest["blocks"] + run_manifest["blocks"]
    )
    assert len(list(documents.iter_prefix("block-"))) == 6
    reopened = SeriesArchive(SqlDocuments(engine, "weather"))
    month, original = HistoricalWeatherCache(reopened), ForecastWeatherCache(reopened)
    assert month.read(ARCHIVE_URL, params, first) == (history, last)
    assert original.read(query) == run

    shared_name = f"block-{historical_blocks['2026-03-01']}.json"
    damaged = documents.read(shared_name)
    damaged["hours"][10]["ghi"] += 1
    documents.write(shared_name, damaged)

    with pytest.raises(ValueError, match="Invalid historical weather cache block"):
        month.read(ARCHIVE_URL, params, first)
    with pytest.raises(ValueError, match="Invalid frozen solar forecast block"):
        original.read(query)
    assert documents.read(shared_name) == damaged
    documents.delete(shared_name)
    with pytest.raises(FileNotFoundError, match="Archived document is missing"):
        month.read(ARCHIVE_URL, params, first)
    with pytest.raises(FileNotFoundError, match="Archived document is missing"):
        original.read(query)
    assert not documents.exists(shared_name)


@pytest.mark.parametrize("cache_kind", ["historical", "original"])
def test_weather_archive_reopens_all_daily_blocks_with_one_lookup(settlement, cache_kind):
    """One SQL read retrieves the bounded block set without changing its order or receipts."""
    _runtime, _store, _maintenance, engine, _plans = settlement
    documents = SqlDocuments(engine, "weather")
    archive = SeriesArchive(documents)
    initialized = datetime(2026, 3, 1, 12, tzinfo=UTC)
    received = initialized + timedelta(days=31)
    first, last = date(2026, 3, 1), date(2026, 3, 31)
    month = HistoricalWeatherCache(archive)
    original = ForecastWeatherCache(archive)
    if cache_kind == "historical":
        start = initialized.replace(hour=0) - timedelta(hours=1)
        rows = weather_hours(start, 31 * 24, received)
        params = {"latitude": 52, "longitude": 6, "timezone": "UTC"}
        month.write(ARCHIVE_URL, params, first, last, rows)
        read, args, expected = month.read, (ARCHIVE_URL, params, first), (rows, last)
    else:
        query = forecast_weather_query(SITE, initialized)
        run = ForecastWeatherRun(
            initialized_at=initialized,
            received_at=received,
            location_version=query["location_version"],
            hours=weather_hours(initialized, 95, received),
        )
        original.write(query, run)
        read, args, expected = original.read, (query,), run

    statements = []

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        """Record real queries from the shared SQL document adapter."""
        statements.append(statement.lstrip().split()[0].upper())

    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert read(*args) == expected
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert statements == ["SELECT"] * 5
