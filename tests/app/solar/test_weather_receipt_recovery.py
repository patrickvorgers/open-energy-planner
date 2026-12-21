"""Recover the live provider schedule from a verified frozen receipt after restarting."""

import asyncio
import logging
from contextlib import asynccontextmanager, closing
from datetime import timedelta
from types import SimpleNamespace

from aiohttp import web

from open_energy_planner.background_work import BackgroundWork
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
from open_energy_planner.storage.series import SeriesArchive
from open_energy_planner.weather import service as weather_service
from open_energy_planner.weather.model import version
from open_energy_planner.weather.provider import OpenMeteoWeatherSource, forecast_weather_query
from tests.app.solar.support import SITE
from tests.app.solar.test_forecast_weather import INITIALIZED, LatestRunSession
from tests.app.solar.test_solar_logging import controlled_poll


def test_metadata_retry_after_restart_reuses_original_provider_receipt(
    tmp_path, monkeypatch, caplog
):
    """Recover at 30 minutes with the first provider receipt while original-run HTTP remains down."""
    caplog.set_level(logging.DEBUG, logger=weather_service.__name__)
    received = INITIALIZED + timedelta(hours=8, minutes=15)
    pointer = f"forecast-weather-index-{version(forecast_weather_query(SITE, INITIALIZED))}.json"

    async def scenario():
        """Seed the frozen provider cache through a real read and reopen its owned SQL archive."""
        with closing(SqlPlanRepository(tmp_path)) as repository:
            documents = SqlDocuments(repository.engine, "weather")
            provider = OpenMeteoWeatherSource(LatestRunSession(), SeriesArchive(documents))
            original = await provider.read(SITE, received)
            original_version = provider.current_run.as_original().version
            first_receipt = documents.read(pointer)
            receipt_name = f"forecast-weather-receipt-{first_receipt}.json"
            first_document = documents.read(receipt_name)
            assert first_document["received_at"] == received.isoformat()

        with closing(SqlPlanRepository(tmp_path)) as repository:
            documents = SqlDocuments(repository.engine, "weather")
            archive = SeriesArchive(documents)
            session = LatestRunSession(damage="failure")
            session.metadata_failure = True
            restarted = OpenMeteoWeatherSource(session, archive)
            offered = []
            clock, sleeps, resume = controlled_poll(monkeypatch)
            start = received + timedelta(hours=1)
            clock[0] = start
            lifecycle = register_recovery_lifecycle(restarted, archive, offered, monkeypatch)
            await anext(lifecycle)
            try:
                assert await asyncio.wait_for(sleeps.get(), timeout=3) == 5
                assert not offered and len(session.calls) == 1
                session.metadata_failure = False
                for elapsed, expected_count in (
                    (timedelta(seconds=1799), 1),
                    (timedelta(minutes=30), 2),
                ):
                    clock[0] = start + elapsed
                    resume.put_nowait(None)
                    assert await asyncio.wait_for(sleeps.get(), timeout=3) == 5
                    assert len(session.calls) == expected_count
                    assert len(offered) == expected_count - 1

                [(location, rows, provenance, until, restored_receipt)] = offered
                assert location == SITE and rows == original
                assert provenance["received_at"] == received.isoformat()
                assert restored_receipt == received and until == INITIALIZED + timedelta(days=1)
                assert restarted.current_run.as_original().version == original_version
                assert documents.read(pointer) == first_receipt
                assert documents.read(receipt_name) == first_document
                assert list(documents.iter_prefix("forecast-weather-receipt-")) == [first_document]
                assert {url for url, _options in session.calls} == {
                    "https://api.open-meteo.com/data/ecmwf_ifs/static/meta.json"
                }
            finally:
                await lifecycle.aclose()

    asyncio.run(scenario())
    messages = [row.message for row in caplog.records if "Live weather refresh" in row.message]
    assert len(messages) == 2
    assert "Retrying in 30 minutes" in messages[0]
    assert "recovered" in messages[1]


def register_recovery_lifecycle(provider, archive, offered, monkeypatch):
    """Register the production live weather worker with historical requests disabled."""
    app = web.Application()
    live = SimpleNamespace(report=SimpleNamespace(location=SITE), background_work=BackgroundWork())
    live_task = None
    sleep = weather_service.asyncio.sleep

    def oldest_history():
        """Identify the live poller by its public history-boundary callback."""
        nonlocal live_task
        live_task = asyncio.current_task()

    async def sleep_live(seconds):
        """Advance live polls only. Park the idle historical worker until lifecycle cleanup."""
        if asyncio.current_task() is live_task:
            await sleep(seconds)
        else:
            await asyncio.Future()

    monkeypatch.setattr(weather_service.asyncio, "sleep", sleep_live)

    @asynccontextmanager
    async def source():
        """Supply the real normalizer with its deterministic metadata-only transport."""
        yield provider

    def receive(location, publication):
        """Capture only usable weather after durable admission."""
        if publication.rows:
            assert archive.documents.exists(f"weather-{publication.reference}.json")
            offered.append(
                (
                    location,
                    publication.rows,
                    publication.service,
                    publication.until,
                    publication.received_at,
                )
            )

    async def unexpected_history(_location, _runs):
        """Fail if the disabled historical importer publishes evidence."""
        raise AssertionError("Historical runs were not requested")

    weather_service.register(
        app,
        live,
        asyncio.Lock(),
        archive,
        weather_service.WeatherPolling(
            factory=source, oldest_history=oldest_history, poll_seconds=5
        ),
        weather_service.LiveWeatherRecipients(
            needs_live=lambda: True,
            receive_live=receive,
            needs_original_runs=lambda: False,
            receive_original_runs=unexpected_history,
        ),
    )
    return app.cleanup_ctx[0](app)
