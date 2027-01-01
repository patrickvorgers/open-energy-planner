"""Solar availability logs follow accepted evidence and the existing retry/cache schedules."""

import asyncio
import logging
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from aiohttp import web

from open_energy_planner.background_work import BackgroundWork
from open_energy_planner.notifications.api import NOTIFICATIONS
from open_energy_planner.notifications.collection import NotificationCenter
from open_energy_planner.solar import api as solar_api
from open_energy_planner.solar.runtime import SolarRuntime
from open_energy_planner.solar.storage import SolarStore
from open_energy_planner.weather import service as weather_service
from open_energy_planner.weather.provider import OpenMeteoWeatherSource
from tests.app.solar.support import SITE, START, plant, weather
from tests.app.solar.test_solar_weather import Session
from tests.database.support.archive import make_store


def controlled_poll(monkeypatch):
    """Advance only the solar module's clock and poll waits without changing shared asyncio behavior."""
    clock = [START]
    sleeps, resume = asyncio.Queue(), asyncio.Queue()

    class Clock(datetime):
        """Expose independently selected UTC instants to the actual solar lifecycle."""

        @classmethod
        def now(cls, timezone=None):
            """Return the explicit test instant rather than progressing wall time."""
            return clock[0].astimezone(timezone) if timezone else clock[0]

    async def sleep(seconds):
        """Observe each actual requested poll interval and hold the next loop until released."""
        sleeps.put_nowait(seconds)
        await resume.get()

    monkeypatch.setattr(solar_api, "datetime", Clock)
    monkeypatch.setattr(
        solar_api,
        "asyncio",
        SimpleNamespace(
            create_task=asyncio.create_task,
            sleep=sleep,
            CancelledError=asyncio.CancelledError,
        ),
    )
    monkeypatch.setattr(weather_service, "datetime", Clock)
    monkeypatch.setattr(
        weather_service,
        "asyncio",
        SimpleNamespace(
            create_task=asyncio.create_task,
            current_task=asyncio.current_task,
            sleep=sleep,
            CancelledError=asyncio.CancelledError,
        ),
    )
    return clock, sleeps, resume


def solar_app(runtime, *, live=None, weather_factory=None, membership=None):
    """Register the actual solar lifecycle while leaving unrelated HTTP composition inactive."""
    app = web.Application()
    app[NOTIFICATIONS] = NotificationCenter()
    lock = asyncio.Lock()
    solar_api.register(solar_api.SolarApi(app, runtime, live, lock, None, None, membership))

    def configured():
        return bool(runtime.configuration and runtime.configuration.sources)

    def receive(location, publication):
        """Install the admitted physical weather and measurement clock in the solar runtime."""
        runtime.set_weather(
            location,
            publication.rows,
            service=publication.service,
            received_at=publication.received_at,
        )

    async def receive_runs(location, runs):
        runtime.set_forecast_runs(location, runs, authoritative=False)

    weather_service.register(
        app,
        live,
        lock,
        runtime.weather_archive,
        weather_service.WeatherPolling(
            factory=weather_factory,
            oldest_history=lambda: None,
            poll_seconds=solar_api.SOLAR_WORKER_POLL_SECONDS,
        ),
        weather_service.LiveWeatherRecipients(
            needs_live=configured,
            receive_live=receive,
            needs_original_runs=configured,
            receive_original_runs=receive_runs,
        ),
    )
    return app


def test_live_weather_keeps_original_rows_and_tracks_new_receipts(monkeypatch):
    """A repeated value run keeps its original reference and refreshes receipt-based validity."""

    async def scenario():
        """Use the same accepted rows at two receipts, then expire a changed run during its write."""
        clock, _sleeps, _resume = controlled_poll(monkeypatch)
        writes = []

        async def write(_writer, _kind, reference, _evidence):
            """Move the clock past the changed run's deadline before the commit returns."""
            writes.append(reference)
            if len(writes) == 2:
                clock[0] += timedelta(hours=2)

        monkeypatch.setattr(weather_service, "complete_write", write)
        archive = weather_service.LiveWeather(SimpleNamespace(archive_series=None))
        original, _, reference, _, _ = await archive.accept(weather(START), None)
        clock[0] = START + timedelta(hours=1)
        same, _, same_reference, deadline, receipt = await archive.accept(weather(clock[0]), None)
        assert same == original
        assert same_reference == reference
        assert receipt == START + timedelta(hours=1)
        assert deadline == START + timedelta(hours=3)
        assert writes == [reference]
        with pytest.raises(ValueError, match="expired before publication"):
            await archive.accept(weather(clock[0], ghi=650), None)
        assert len(writes) == 2
        assert archive.reference == reference
        assert archive.rows == original

    asyncio.run(scenario())


@pytest.mark.parametrize("surface", ["activity", "notifications"])
def test_configuration_worker_does_not_publish_mixed_solar_status(tmp_path, monkeypatch, surface):
    """Actual HTTP saves cannot expose a new configuration with the previous forecast during restoration."""
    from threading import Event

    from open_energy_planner.activities.events import Events, Outcome
    from open_energy_planner.solar.wire import configuration_document, parse_configuration
    from tests.app.forecast.support.http import configure_forecasts, running_forecasts
    from tests.app.solar.support import fixture_weather

    original_init = SolarRuntime.__init__
    original_restore = SolarRuntime.restore_feedback
    original_finish = Events.finish
    original_usable = solar_api.forecast_usable
    instances, mixed, completed = [], [], []
    release_worker = Event()
    target_version = None

    async def scenario():
        nonlocal target_version
        loop = asyncio.get_running_loop()
        finish_waiting, finish_release, finish_returned, restoring = (
            asyncio.Event() for _ in range(4)
        )
        held = False

        def capture_runtime(current, *arguments, **options):
            original_init(current, *arguments, **options)
            instances.append(current)

        def held_restore(current):
            if current.configuration and current.configuration.version == target_version:
                loop.call_soon_threadsafe(restoring.set)
                assert release_worker.wait(10), "Synthetic configuration barrier was not released"
            return original_restore(current)

        async def held_finish(events, identity, *arguments, **options):
            nonlocal held
            if not held and events.running.get(identity, {}).get("owner") == "solar":
                held = True
                finish_waiting.set()
                await finish_release.wait()
                result = await original_finish(events, identity, *arguments, **options)
                completed.append((arguments[0], options.get("usable")))
                finish_returned.set()
                return result
            return await original_finish(events, identity, *arguments, **options)

        def observed_usable(configuration, forecast, location, now):
            if restoring.is_set() and not release_worker.is_set():
                mixed.append(
                    (configuration.version, forecast.configuration_version if forecast else None)
                )
            return original_usable(configuration, forecast, location, now)

        monkeypatch.setattr(SolarRuntime, "__init__", capture_runtime)
        monkeypatch.setattr(SolarRuntime, "restore_feedback", held_restore)
        monkeypatch.setattr(Events, "finish", held_finish)
        monkeypatch.setattr(solar_api, "forecast_usable", observed_usable)
        monkeypatch.setattr(solar_api, "SOLAR_WORKER_POLL_SECONDS", 0.01)
        async with running_forecasts(tmp_path, weather_factory=fixture_weather) as (session, url):
            initial = configuration_document(plant())
            initial.pop("version")
            configured = await configure_forecasts(session, url, solar_definition=initial)
            pending = None
            try:
                await asyncio.wait_for(finish_waiting.wait(), 15)
                current = instances[0]
                old_forecast = current.forecast
                assert old_forecast is not None
                assert old_forecast.configuration_version == current.configuration.version
                baseline = await session.get(url + "/v1/notifications")
                assert baseline.status == 200
                assert not [
                    row
                    for row in (await baseline.json())["notifications"]
                    if row["owner"] == "solar"
                ]
                definition = configured["solar"]["configuration"]
                body = {
                    **definition,
                    "expected_version": definition["version"],
                    "sources": [{**definition["sources"][0], "capacity_w": 1100}],
                }
                target_version = parse_configuration(body).version
                pending = asyncio.create_task(session.put(url + "/v1/solar", json=body))
                await asyncio.wait_for(restoring.wait(), 5)
                assert current.configuration.version == target_version
                assert current.forecast is old_forecast
                finish_release.set()
                await asyncio.wait_for(finish_returned.wait(), 5)
                await asyncio.sleep(0)
                assert completed == [(Outcome.COMPLETED, True)]
                if surface == "activity":
                    assert mixed == []
                else:
                    response = await asyncio.wait_for(session.get(url + "/v1/notifications"), 2)
                    assert response.status == 200
                    document = await response.json()
                    assert not [row for row in document["notifications"] if row["owner"] == "solar"]
                    assert "solar" in document["unavailable_sources"]
            finally:
                finish_release.set()
                release_worker.set()
                if pending is not None:
                    response = await pending
                    assert response.status == 200, await response.text()
                    assert (await response.json())["configuration"]["version"] == target_version

    try:
        asyncio.run(scenario())
    finally:
        release_worker.set()


def test_notification_guard_retains_active_warning_until_coherent_recovery(tmp_path, monkeypatch):
    """Solar configuration work retains stale notices, but unrelated app work cannot delay recovery."""
    runtime = SolarRuntime(make_store(tmp_path, SolarStore))
    runtime.configure(plant())
    runtime.set_weather(SITE, weather())

    async def scenario():
        controlled_poll(monkeypatch)
        lock = asyncio.Lock()
        app = web.Application()
        center = NotificationCenter()
        app[NOTIFICATIONS] = center
        live = SimpleNamespace(
            report=SimpleNamespace(location=SITE),
            background_work=BackgroundWork(),
            prioritizing_first_plan=False,
        )
        solar_api.register(solar_api.SolarApi(app, runtime, live, lock, None, None, None))
        initial = center.document()
        assert len(initial["notifications"]) == 1
        notice = initial["notifications"][0]
        assert notice["owner"] == "solar" and not notice["stale"]
        result = await asyncio.to_thread(runtime.build, runtime.job(START))
        async with lock:
            with runtime.configuration_lock:
                assert runtime.install(result, START)
                during = center.document()
                assert len(during["notifications"]) == 1
                assert during["notifications"][0] == {**notice, "stale": True}
                assert during["unavailable_sources"] == ["solar"]
            assert center.document() == {"notifications": [], "unavailable_sources": []}
        assert center.document() == {"notifications": [], "unavailable_sources": []}

    asyncio.run(scenario())


@pytest.mark.parametrize("superseded", [False, True])
def test_failed_worker_reports_only_the_backoff_it_actually_recorded(
    superseded, tmp_path, monkeypatch, caplog
):
    """An old job cannot borrow a newer job's five-minute retry or overwrite its current failure state."""
    runtime = SolarRuntime(make_store(tmp_path, SolarStore))
    runtime.configure(plant())
    runtime.set_weather(SITE, weather())
    current_job = [None]

    async def failing_worker(_runtime, job):
        """Optionally replace inputs during the actual worker await, then reject the captured job."""
        if superseded:
            runtime.set_weather(SITE, weather(ghi=650))
            current_job[0] = runtime.job(START)
            assert runtime.failed(current_job[0], START) is True
            assert runtime.failed(job, START) is False
        else:
            current_job[0] = job
        raise OSError("Controlled worker failure")

    async def scenario():
        """Run one real forecast loop and preserve its unchanged current-input backoff state."""
        _clock, sleeps, _resume = controlled_poll(monkeypatch)
        monkeypatch.setattr(solar_api, "worker", failing_worker)
        app = solar_app(runtime)
        lifecycle = app.cleanup_ctx[0](app)
        await anext(lifecycle)
        try:
            assert await asyncio.wait_for(sleeps.get(), 3) == 5
            assert runtime.failed_key == current_job[0][0]
            assert runtime.retry_after == START + timedelta(minutes=5)
            assert runtime.issue == "solar_forecast_unusable"
        finally:
            await lifecycle.aclose()

    with caplog.at_level(logging.DEBUG, logger=solar_api.__name__):
        asyncio.run(scenario())
    failures = [
        record for record in caplog.records if "Solar forecast update failed" in record.message
    ]
    assert len(failures) == 1
    expected_retry = "Retrying in 5 seconds." if superseded else "Retrying in 5 minutes."
    assert expected_retry in failures[0].message


def test_empty_current_weather_never_reports_recovery_and_keeps_hourly_cadence(
    tmp_path, monkeypatch, caplog
):
    """Two valid empty reads remain unavailable. Fresh weather later recovers on the unchanged hourly schedule."""
    runtime = SolarRuntime(make_store(tmp_path, SolarStore))
    runtime.configure(plant())
    calls = []

    class Weather:
        """Return successful empty evidence twice, followed by independently specified physical hours."""

        async def read(self, location, now):
            """Record actual due reads rather than deriving expectations from production constants."""
            assert location == SITE
            calls.append(now)
            return () if len(calls) < 3 else weather(now)

    @asynccontextmanager
    async def factory():
        """Borrow the deterministic source in the actual weather lifecycle."""
        yield Weather()

    async def scenario():
        """Drive real due checks immediately before and at each independently chosen hourly boundary."""
        clock, sleeps, resume = controlled_poll(monkeypatch)
        live = SimpleNamespace(
            report=SimpleNamespace(location=SITE),
            background_work=BackgroundWork(),
            prioritizing_first_plan=False,
        )
        app = solar_app(runtime, live=live, weather_factory=factory)
        lifecycle = app.cleanup_ctx[1](app)
        await anext(lifecycle)
        try:
            assert await asyncio.wait_for(sleeps.get(), 3) == 5
            assert calls == [START]
            assert not runtime.weather
            for elapsed, expected_calls in (
                (timedelta(minutes=59, seconds=59), 1),
                (timedelta(hours=1), 2),
                (timedelta(hours=1, minutes=59, seconds=59), 2),
                (timedelta(hours=2), 3),
            ):
                clock[0] = START + elapsed
                resume.put_nowait(None)
                assert await asyncio.wait_for(sleeps.get(), 3) == 5
                assert len(calls) == expected_calls
            assert runtime.weather == weather(START + timedelta(hours=2))
        finally:
            await lifecycle.aclose()

    with caplog.at_level(logging.DEBUG, logger=weather_service.__name__):
        asyncio.run(scenario())
    records = [record for record in caplog.records if "Live weather refresh" in record.message]
    assert [record.levelno for record in records] == [logging.WARNING, logging.DEBUG, logging.INFO]
    assert "60 minutes" in records[0].message
    assert "ready" not in records[0].message and "recovered" not in records[1].message
    assert "recovered" in records[2].message
    assert calls == [START, START + timedelta(hours=1), START + timedelta(hours=2)]


@pytest.mark.parametrize("empty", [False, True])
def test_failed_live_weather_refresh_retries_without_reissuing_unchanged_evidence(
    tmp_path, monkeypatch, caplog, empty
):
    """Drive one admitted run through provider failure, backoff, and recovery with the same values."""
    from open_energy_planner.activities.api import EVENTS
    from open_energy_planner.activities.events import Events
    from open_energy_planner.storage.adapters.activities import ActivityStore

    caplog.set_level(logging.DEBUG, logger=weather_service.__name__)
    runtime = SolarRuntime(make_store(tmp_path, SolarStore))
    runtime.configure(plant())
    original = weather(START)
    calls = []

    async def read(location, now):
        """Keep one site's physical values constant while refreshing their receipt."""
        assert location == SITE
        calls.append(now)
        if len(calls) in {2, 3}:
            if empty:
                return ()
            raise ValueError("Synthetic invalid provider data")
        return tuple(replace(row, received_at=now) for row in original)

    @asynccontextmanager
    async def factory():
        """Provide a local response source under the actual registered lifecycle."""
        yield SimpleNamespace(read=read)

    async def scenario():
        """Use the real app clock, scheduler and persisted activity/archive adapters."""
        clock, sleeps, resume = controlled_poll(monkeypatch)
        live = SimpleNamespace(
            report=SimpleNamespace(location=SITE),
            background_work=BackgroundWork(),
            prioritizing_first_plan=False,
        )
        app = solar_app(runtime, live=live, weather_factory=factory)
        events = Events(ActivityStore(runtime.store.documents.engine), lambda: clock[0])
        app[EVENTS] = events
        cursor = events.cursor
        lifecycle = app.cleanup_ctx[1](app)
        await anext(lifecycle)

        async def poll_at(instant):
            """Release the worker at one explicit provider time and wait for its next sleep."""
            clock[0] = instant
            resume.put_nowait(None)
            await asyncio.wait_for(sleeps.get(), 3)

        try:
            await asyncio.wait_for(sleeps.get(), 3)
            assert runtime.weather == original and runtime.weather_received_at == START
            revision = runtime.weather_revision
            archived = list(runtime.weather_archive.documents.iter_prefix("weather-"))
            assert archived
            schedule = "solar-weather:weather"
            assert events.schedules[schedule]["due_at"] == (START + timedelta(hours=1)).isoformat()

            failure = START + timedelta(hours=1)
            retry = failure + timedelta(minutes=10)
            await poll_at(failure)
            assert events.health["solar-weather"]["state"] == "degraded"
            assert events.schedules[schedule]["due_at"] == retry.isoformat()
            assert runtime.weather == original and runtime.weather_received_at == START
            assert list(runtime.weather_archive.documents.iter_prefix("weather-")) == archived

            await poll_at(retry - timedelta(seconds=1))
            assert calls == [START, failure]

            await poll_at(retry)
            assert calls == [START, failure, retry]
            retry_again = retry + timedelta(minutes=10)
            assert events.health["solar-weather"]["state"] == "degraded"
            assert events.schedules[schedule]["due_at"] == retry_again.isoformat()
            assert runtime.weather == original and runtime.weather_received_at == START
            assert list(runtime.weather_archive.documents.iter_prefix("weather-")) == archived

            await poll_at(retry_again)
            assert calls == [START, failure, retry, retry_again]
            assert runtime.weather == original and runtime.weather_revision == revision
            assert runtime.weather_received_at == retry_again
            assert list(runtime.weather_archive.documents.iter_prefix("weather-")) == archived
            assert events.health["solar-weather"]["state"] == "available"
            assert (
                events.schedules[schedule]["due_at"]
                == (retry_again + timedelta(hours=1)).isoformat()
            )
            terminal = [
                row["value"]
                for row in events.changes(cursor)["events"]
                if row["topic"] == "activity" and row["value"]["state"] != "running"
            ]
            assert [row["state"] for row in terminal] == [
                "completed",
                "failed",
                "failed",
                "completed",
            ]
            assert terminal[-1]["recovered"] is True
        finally:
            await lifecycle.aclose()
            await events.close()

    asyncio.run(scenario())
    failures = [
        record
        for record in caplog.records
        if record.name == weather_service.__name__ and "Retrying in 10 minutes." in record.message
    ]
    assert [record.levelno for record in failures] == [logging.WARNING, logging.DEBUG]
    assert all(record.exc_info is None for record in failures)
    assert "Synthetic invalid provider data" not in caplog.text


@pytest.mark.parametrize("fails", [False, True])
def test_superseded_live_weather_does_not_publish_health_or_schedule(tmp_path, monkeypatch, fails):
    """The live weather worker discards old-site success and failure alike."""
    from open_energy_planner.activities.api import EVENTS
    from open_energy_planner.activities.events import Events
    from open_energy_planner.storage.adapters.activities import ActivityStore

    runtime = SolarRuntime(make_store(tmp_path, SolarStore))
    runtime.configure(plant())
    current = replace(SITE, longitude=7)
    live = SimpleNamespace(
        report=SimpleNamespace(location=SITE),
        background_work=BackgroundWork(),
        prioritizing_first_plan=False,
    )
    calls = []
    source = SimpleNamespace(service={})

    async def read(location, now):
        """Return site-specific evidence and switch sites during the first provider response."""
        calls.append(location)
        source.service = {
            "model": "ecmwf_ifs",
            "policy": "discarded-site" if location == SITE else "retained-site",
            "initialized_at": now.isoformat(),
            "available_at": now.isoformat(),
            "received_at": now.isoformat(),
        }
        if location == SITE:
            live.report = SimpleNamespace(location=current)
            if fails:
                raise ValueError("Invalid old-site forecast response")
        return weather(now)

    @asynccontextmanager
    async def factory():
        """Provide the retargeting weather double to the real refresh worker."""
        source.read = read
        yield source

    async def scenario():
        """Check discarded-site health and deadlines before the current-site refresh."""
        clock, sleeps, resume = controlled_poll(monkeypatch)
        app = solar_app(runtime, live=live, weather_factory=factory)
        events = Events(ActivityStore(runtime.store.documents.engine), lambda: clock[0])
        app[EVENTS] = events
        lifecycle = app.cleanup_ctx[1](app)
        await anext(lifecycle)
        try:
            assert await asyncio.wait_for(sleeps.get(), 3) == 5
            assert calls == [SITE]
            assert not runtime.weather
            terminal = [
                row["value"]["state"]
                for row in events.replay
                if row["topic"] == "activity" and row["value"]["state"] != "running"
            ]
            assert terminal == ["skipped"]
            assert "solar-weather" not in events.health
            assert "solar-weather:weather" not in events.schedules

            clock[0] += timedelta(seconds=5)
            resume.put_nowait(None)
            assert await asyncio.wait_for(sleeps.get(), 3) == 5
            assert calls == [SITE, current]
            assert runtime.weather == weather(clock[0])
            assert events.health["solar-weather"]["state"] == "available"
            _assert_active_site_solar_evidence(runtime, current, clock[0])
        finally:
            await lifecycle.aclose()
            await events.close()

    asyncio.run(scenario())


def _assert_active_site_solar_evidence(runtime, location, now):
    """Run the actual worker and inspect selected and staged evidence for the current site."""
    from open_energy_planner.solar.calculation.model import version

    job = runtime.job(now)
    assert job is not None, runtime.issue
    result = runtime.build(job)
    assert runtime.install(result, now)
    assert runtime.active_model("pv0") == "pvwatts-v2"
    assert runtime.source_selection["pv0"]["active"] == "pvwatts"
    assert runtime.candidate is None
    archived = runtime.store.documents.read(f"forecast-{runtime.baseline.version}.json")
    assert archived["forecast_weather_source"] == {
        "model": "ecmwf_ifs",
        "initialized_at": now.isoformat(),
        "location_version": version(asdict(location)),
        "weather_version": runtime.baseline.weather_version,
        "policy": "retained-site",
    }
    context = runtime.store.documents.read(f"quality-candidates-{runtime.forecast.version}.json")
    assert context["weather_service"]["policy"] == "retained-site"
    assert context["forecasts"] == [runtime.baseline.version]


@pytest.mark.parametrize("refresh_trigger", ["utc_day", "site"])
def test_empty_historical_weather_waits_for_original_cache_invalidation(refresh_trigger, caplog):
    """An empty archive remains cached for its day/site. A later genuine archive result announces recovery."""

    class ArchiveSession(Session):
        """Return valid current weather while the first optional archive has no usable hours."""

        def __init__(self):
            """Track archive calls independently of the adapter's cache key."""
            super().__init__()
            self.archive_calls = 0

        def get(self, url, **options):
            """Make only the initial archive empty, preserving valid provider shape and current hours."""
            if "archive-api" in url:
                self.archive_calls += 1
                self.overrides = {"shortwave_radiation": None} if self.archive_calls == 1 else {}
            else:
                self.overrides = {}
            return super().get(url, **options)

    async def scenario():
        """Observe the real parser, cache reuse and UTC/site invalidation without provider access."""
        session = ArchiveSession()
        source = OpenMeteoWeatherSource(session)
        assert await source.read_observed(SITE, START)
        assert not source.past
        await source.read_observed(SITE, START + timedelta(hours=1))
        assert session.archive_calls == 1
        next_site = replace(SITE, longitude=7) if refresh_trigger == "site" else SITE
        next_time = START if refresh_trigger == "site" else START + timedelta(days=1)
        assert await source.read_observed(next_site, next_time)
        assert source.past
        assert session.archive_calls == 2
        await source.read_observed(next_site, next_time + timedelta(hours=1))
        assert session.archive_calls == 2

    with caplog.at_level(logging.DEBUG, logger="open_energy_planner.weather.provider"):
        asyncio.run(scenario())
    records = [
        record for record in caplog.records if "Historical solar weather refresh" in record.message
    ]
    assert [record.levelno for record in records] == [logging.WARNING, logging.INFO]
    assert "UTC day or site changes" in records[0].message
    assert "Retrying in" not in records[0].message
    assert "ready" not in records[0].message and "recovered" in records[1].message


def test_disabled_weather_producer_withdraws_health_and_schedule(tmp_path, monkeypatch):
    """Removing PV retracts weather authority and restoring it captures a fresh provider run."""
    from open_energy_planner.activities.api import EVENTS
    from open_energy_planner.activities.events import Events
    from open_energy_planner.storage.adapters.activities import ActivityStore

    runtime = SolarRuntime(make_store(tmp_path, SolarStore))
    runtime.configure(plant())
    reads = []
    source = SimpleNamespace(service={})

    @asynccontextmanager
    async def factory():
        """Provide accepted weather without external requests."""
        source.read = read
        yield source

    async def read(location, now):
        """Supply independent provider provenance for the initial and restored PV sources."""
        reads.append((location, now))
        source.service = {
            "model": "ecmwf_ifs",
            "policy": "initial-site-run" if len(reads) == 1 else "retained-site",
            "initialized_at": now.isoformat(),
            "available_at": now.isoformat(),
            "received_at": now.isoformat(),
        }
        return weather(now)

    async def scenario():
        """Drive the actual producer through active, disabled, restored and absent-location states."""
        clock, sleeps, resume = controlled_poll(monkeypatch)
        live = SimpleNamespace(
            report=SimpleNamespace(location=SITE),
            background_work=BackgroundWork(),
            prioritizing_first_plan=False,
        )
        app = solar_app(runtime, live=live, weather_factory=factory)
        events = Events(ActivityStore(runtime.store.documents.engine), lambda: START)
        app[EVENTS] = events
        cursor = events.cursor
        lifecycle = app.cleanup_ctx[1](app)
        await anext(lifecycle)
        try:
            await asyncio.wait_for(sleeps.get(), 3)
            assert events.health["solar-weather"]["state"] == "available"
            assert "solar-weather:weather" in events.schedules
            assert events.schedules["solar-weather:weather"]["context"] == {"label": "Live weather"}
            weather_events = [
                row["value"]
                for row in events.changes(cursor)["events"]
                if row["topic"] == "activity"
            ]
            assert weather_events
            assert all(row["context"] == {"label": "Live weather"} for row in weather_events)
            runtime.configure(plant(count=0))
            resume.put_nowait(None)
            await asyncio.wait_for(sleeps.get(), 3)
            assert "solar-weather" not in events.health
            assert "solar-weather:weather" not in events.schedules
            runtime.configure(plant())
            clock[0] += timedelta(seconds=5)
            resume.put_nowait(None)
            await asyncio.wait_for(sleeps.get(), 3)
            assert reads == [(SITE, START), (SITE, clock[0])]
            assert "solar-weather:weather" in events.schedules
            _assert_active_site_solar_evidence(runtime, SITE, clock[0])
            live.report = None
            resume.put_nowait(None)
            await asyncio.wait_for(sleeps.get(), 3)
            assert "solar-weather" not in events.health
            assert "solar-weather:weather" not in events.schedules
        finally:
            await lifecycle.aclose()
            await events.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["location", "removed"])
def test_changed_installation_discards_weather_without_recovery(tmp_path, monkeypatch, change):
    """Nonempty weather rejected by current inputs is skipped rather than accepted as recovery."""
    from open_energy_planner.activities.api import EVENTS
    from open_energy_planner.activities.events import Events, Outcome
    from open_energy_planner.storage.adapters.activities import ActivityStore

    runtime = SolarRuntime(make_store(tmp_path, SolarStore))
    runtime.configure(plant())
    live = SimpleNamespace(
        report=SimpleNamespace(location=SITE),
        background_work=BackgroundWork(),
        prioritizing_first_plan=False,
    )

    async def read(location, now):
        """Change authoritative inputs during the unlocked provider request."""
        if change == "location":
            live.report = SimpleNamespace(location=replace(SITE, latitude=51))
        else:
            runtime.configure(plant(count=0))
        return weather(now)

    @asynccontextmanager
    async def factory():
        """Supply genuine typed weather for the original request only."""
        yield SimpleNamespace(read=read)

    async def scenario():
        """Run the real solar-weather lifecycle with actual SQL activity evidence."""
        _clock, sleeps, _resume = controlled_poll(monkeypatch)
        app = solar_app(runtime, live=live, weather_factory=factory)
        events = Events(ActivityStore(runtime.store.documents.engine), lambda: START)
        app[EVENTS] = events
        prior = await events.start("solar-weather", "weather", "Earlier weather request")
        await events.finish(prior, Outcome.FAILED, "Earlier failed request.")
        cursor = events.cursor
        lifecycle = app.cleanup_ctx[1](app)
        await anext(lifecycle)
        try:
            await asyncio.wait_for(sleeps.get(), 3)
            terminal = [
                row["value"]
                for row in events.changes(cursor)["events"]
                if row["topic"] == "activity" and row["value"]["state"] != "running"
            ]
            assert len(terminal) == 1
            assert terminal[0]["state"] == "skipped"
            assert not terminal[0]["usable"] and not terminal[0]["recovered"]
            assert ("solar-weather", "weather") in events.failed
            assert not runtime.weather
        finally:
            await lifecycle.aclose()
            await events.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure_minute, expected_minute", [(0, 5), (10, 15), (14, 15), (15, 20)])
@pytest.mark.parametrize("named_sources", [False, True, "literal"])
def test_failed_solar_forecast_exposes_its_known_retry_without_a_usable_forecast(
    tmp_path, monkeypatch, failure_minute, expected_minute, named_sources
):
    """Advertise the next admitted attempt, including a new quarter before the old key's backoff."""
    from open_energy_planner.activities.api import EVENTS
    from open_energy_planner.activities.events import Events
    from open_energy_planner.storage.adapters.activities import ActivityStore

    runtime = SolarRuntime(make_store(tmp_path, SolarStore))
    runtime.configure(plant(count=2))
    membership = (
        SimpleNamespace(
            value={
                "entities": [
                    {
                        "entity_id": "sensor.pv0",
                        "energy_name": "Solar production"
                        if named_sources == "literal"
                        else "East roof",
                    },
                    {
                        "entity_id": "sensor.pv1",
                        "device_name": "Solar production"
                        if named_sources == "literal"
                        else "West roof",
                    },
                ]
            }
        )
        if named_sources
        else None
    )
    expected_context = {
        "label": "Solar production" if named_sources is not True else "East roof, West roof"
    }
    if not named_sources:
        expected_context["app_owned"] = True
    failed_at = START.replace(hour=12, minute=failure_minute)
    expected = START.replace(hour=12, minute=expected_minute)
    runtime.set_weather(SITE, weather(failed_at))

    async def reject(_runtime, job):
        """Reject a current admitted calculation, leaving the runtime to choose its real backoff."""
        raise OSError("Synthetic solar worker failure")

    async def scenario():
        """Observe the real forecast loop after it persists current-generation retry state."""
        clock, sleeps, _resume = controlled_poll(monkeypatch)
        clock[0] = failed_at
        monkeypatch.setattr(solar_api, "worker", reject)
        app = solar_app(runtime, membership=membership)
        events = Events(ActivityStore(runtime.store.documents.engine), lambda: clock[0])
        app[EVENTS] = events
        cursor = events.cursor
        lifecycle = app.cleanup_ctx[0](app)
        await anext(lifecycle)
        try:
            await asyncio.wait_for(sleeps.get(), 3)
            assert runtime.forecast is None
            assert runtime.retry_after == failed_at + timedelta(minutes=5)
            assert events.schedules["solar:training"]["due_at"] == expected.isoformat()
            assert events.schedules["solar:training"]["context"] == expected_context
            forecast_events = [
                row["value"]
                for row in events.changes(cursor)["events"]
                if row["topic"] == "activity"
            ]
            assert forecast_events
            assert all(row["context"] == expected_context for row in forecast_events)
            assert runtime.job(expected - timedelta(microseconds=1)) is None
            assert runtime.job(expected) is not None
        finally:
            await lifecycle.aclose()
            await events.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("state", ["unconfigured", "no_sources", "missing_weather"])
def test_solar_without_known_work_withdraws_any_previous_deadline(tmp_path, monkeypatch, state):
    """Absent prerequisites without a current retry never invent a scheduled solar calculation."""
    from open_energy_planner.activities.api import EVENTS
    from open_energy_planner.activities.events import Events
    from open_energy_planner.storage.adapters.activities import ActivityStore

    runtime = SolarRuntime(make_store(tmp_path, SolarStore))
    if state == "no_sources":
        runtime.configure(plant(count=0))
    elif state == "missing_weather":
        runtime.configure(plant())
        runtime.set_weather(SITE, ())

    async def scenario():
        """Observe the actual lifecycle retract a stale deadline without starting numerical work."""
        _clock, sleeps, _resume = controlled_poll(monkeypatch)
        app = solar_app(runtime)
        events = Events(ActivityStore(runtime.store.documents.engine), lambda: START)
        events.scheduled("solar", "training", "Old solar deadline", START + timedelta(minutes=5))
        app[EVENTS] = events
        lifecycle = app.cleanup_ctx[0](app)
        await anext(lifecycle)
        try:
            await asyncio.wait_for(sleeps.get(), 3)
            assert runtime.retry_after is None
            assert "solar:training" not in events.schedules
            assert events.running == {}
            assert (
                events.health["solar"]["state"]
                == {
                    "unconfigured": "unknown",
                    "no_sources": "available",
                    "missing_weather": "unavailable",
                }[state]
            )
        finally:
            await lifecycle.aclose()
            await events.close()

    asyncio.run(scenario())
