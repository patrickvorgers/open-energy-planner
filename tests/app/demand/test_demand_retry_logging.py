"""Report only backoff actually accepted for the failed demand worker generation."""

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from open_energy_planner import app as app_module
from open_energy_planner.activities.api import EVENTS
from open_energy_planner.demand.calculation.model import DemandConfiguration, EnergyTerm
from open_energy_planner.demand.runtime import DemandRuntime
from open_energy_planner.forecast_selection import api as selection_api
from open_energy_planner.installation.location import SiteLocation
from open_energy_planner.weather import service as weather_service
from open_energy_planner.weather.model import TemperatureHour

NOW = datetime(2026, 11, 3, 12, tzinfo=UTC)


@pytest.mark.parametrize("location_changed", [False, True])
@pytest.mark.parametrize("initial_failure", [False, True])
def test_empty_temperature_evidence_waits_for_usable_recovery(
    tmp_path, monkeypatch, caplog, location_changed, initial_failure
):
    """Empty successful reads stay unavailable until usable hours arrive, with unchanged hourly refresh."""
    runtimes, live_inputs, calls = [], [], []
    original_live_inputs = app_module.LiveInputs
    location = SiteLocation(52, 6, "Europe/Amsterdam")
    temperatures = (TemperatureHour(NOW, 8, NOW),)
    attempts = [(3600, ()), (3600, ()), (3600, temperatures)]
    if initial_failure:
        attempts.insert(0, (1800, ValueError("Invalid fixture temperature response")))

    def runtime_factory(store, **options):
        """Configure a real demand runtime whose accepted weather can be inspected."""
        runtime = DemandRuntime(store, **options)
        runtime.configure(
            DemandConfiguration("Europe/Amsterdam", 3650, (EnergyTerm("sensor.house", 1),))
        )
        runtimes.append(runtime)
        return runtime

    def live_factory(*args, **options):
        """Retain the real live-input owner without starting unrelated workers."""
        live = original_live_inputs(*args, **options)
        live_inputs.append(live)
        return live

    class Weather:
        """Supply two empty provider results followed by one usable temperature hour."""

        async def read(self, site, now):
            """Observe actual refresh requests without contacting a weather service."""
            assert site == location
            calls.append(now)
            result = attempts[len(calls) - 1][1]
            if isinstance(result, ValueError):
                raise result
            if result and location_changed:
                live_inputs[0].report = SimpleNamespace(
                    location=SiteLocation(51, 6, "Europe/Amsterdam")
                )
            return result

    @asynccontextmanager
    async def factory():
        """Borrow the deterministic provider for the real temperature lifecycle."""
        yield Weather()

    async def assert_weather_recovery(sleeps, resume):
        """Check each refresh delay and the observations admitted on that attempt."""
        final_attempt = len(attempts) - 1
        for attempt, (delay, _result) in enumerate(attempts):
            remaining = delay
            while remaining > 0:
                interval = await asyncio.wait_for(sleeps.get(), 3)
                assert 0 < interval <= remaining
                remaining -= interval
                assert len(calls) == attempt + 1
                accepted = attempt == final_attempt and not location_changed
                assert runtimes[0].temperatures == (temperatures if accepted else ())
                assert (
                    live_inputs[0].background_work.progress_for("Historical temperatures").complete
                    is accepted
                )
                if remaining > 0:
                    resume.put_nowait(None)
            if attempt < final_attempt:
                resume.put_nowait(None)

    async def assert_recovery_events(events):
        """Verify the terminal recovery, schedule and household activity context."""
        await events.flush()
        terminal = [
            row["value"]
            for row in events.replay
            if row["topic"] == "activity" and row["value"]["state"] != "running"
        ]
        assert terminal[-1]["state"] == ("skipped" if location_changed else "completed")
        assert terminal[-1]["recovered"] is not location_changed
        assert all(row["context"] == {"label": "Household consumption"} for row in terminal)
        assert events.schedules["temperature-weather:weather"]["context"] == {
            "label": "Household consumption"
        }

    async def scenario():
        """Release each actual scheduled wait and inspect evidence before cleanup."""
        sleeps, resume = asyncio.Queue(), asyncio.Queue()
        elapsed = 0.0

        async def sleep(seconds):
            """Capture each poll and advance the simulated monotonic clock when released."""
            nonlocal elapsed
            sleeps.put_nowait(seconds)
            await resume.get()
            elapsed += seconds

        monkeypatch.setattr(app_module, "DemandRuntime", runtime_factory)
        monkeypatch.setattr(app_module, "LiveInputs", live_factory)
        monkeypatch.setattr(
            weather_service,
            "asyncio",
            SimpleNamespace(
                create_task=asyncio.create_task,
                current_task=asyncio.current_task,
                get_running_loop=lambda: SimpleNamespace(time=lambda: elapsed),
                sleep=sleep,
                CancelledError=asyncio.CancelledError,
            ),
        )
        application = app_module.create_app(
            tmp_path,
            "temperature-test-token-0123456789",
            source="home_assistant",
            database_url=None,
            weather_factory=factory,
        )
        live_inputs[0].report = SimpleNamespace(location=location)
        lifecycle = next(
            context
            for context in application.cleanup_ctx
            if context.__name__ == "weather_lifecycle"
        )(application)
        await anext(lifecycle)
        try:
            await assert_weather_recovery(sleeps, resume)
            events = application[EVENTS]
            await assert_recovery_events(events)
            configuration = runtimes[0].configuration
            runtimes[0].configuration = None
            resume.put_nowait(None)
            await asyncio.wait_for(sleeps.get(), 3)
            assert "temperature-weather" not in events.health
            assert "temperature-weather:weather" not in events.schedules
            runtimes[0].configuration = configuration
            live_inputs[0].report = None
            resume.put_nowait(None)
            await asyncio.wait_for(sleeps.get(), 3)
            assert "temperature-weather" not in events.health
            assert "temperature-weather:weather" not in events.schedules
        finally:
            await lifecycle.aclose()
            await application[EVENTS].close()

    with caplog.at_level(logging.DEBUG, logger=weather_service.__name__):
        asyncio.run(scenario())
    records = [
        record for record in caplog.records if "Historical temperature refresh" in record.message
    ]
    if initial_failure:
        failed, *records = records
        assert failed.levelno == logging.WARNING
        assert "invalid weather data" in failed.message
        assert "Retrying in 30 minutes." in failed.message
    assert [record.levelno for record in records] == (
        [logging.WARNING, logging.DEBUG]
        if location_changed
        else [logging.WARNING, logging.DEBUG, logging.INFO]
    )
    assert "no usable temperature hours" in records[0].message
    assert "Retrying in 60 minutes." in records[0].message
    assert all(
        "ready" not in record.message and "recovered" not in record.message
        for record in records[:2]
    )
    if not location_changed:
        assert "recovered" in records[2].message
        assert "Received 1 temperature hours" in records[2].message


@pytest.mark.parametrize("failure", ["current", "stale", "before_capture"])
def test_demand_worker_reports_only_current_generation_backoff(
    tmp_path, monkeypatch, caplog, failure
):
    """An older three-minute deadline must not masquerade as retry policy for a new failed job.

    A current failure records five minutes of backoff. If weather changes while
    its immutable job runs, or capture itself fails, the runtime retains its old
    deadline but the worker checks again at the ordinary five-second poll.
    """
    runtimes, jobs, worker_steps = [], [], []
    original_job = DemandRuntime.job
    register_selection = selection_api.register

    def observe_registered_preferences(*arguments, **options):
        """Return the real callback from composition, recording when the worker uses it."""
        refresh_preferences = register_selection(*arguments, **options)

        def refresh():
            """Record each refresh before delegating to the normal preference service."""
            worker_steps.append("preferences")
            return refresh_preferences()

        return refresh

    class Clock(datetime):
        """Keep generation identity and retry arithmetic independent of wall-clock test duration."""

        @classmethod
        def now(cls, tz=None):
            """Supply the independently fixed test instant used by the actual worker."""
            return NOW.astimezone(tz) if tz is not None else NOW.replace(tzinfo=None)

    def runtime_factory(store, **options):
        """Use the real runtime with a retained failure for an older weather generation."""
        runtime = DemandRuntime(store, **options)
        runtime.configure(
            DemandConfiguration("Europe/Amsterdam", 3650, (EnergyTerm("sensor.house", 1),))
        )
        previous_attempt = NOW - timedelta(minutes=2)
        assert runtime.failed(runtime.key(previous_attempt), previous_attempt)
        assert runtime.retry_after == NOW + timedelta(minutes=3)
        runtime.weather(())
        runtimes.append(runtime)
        return runtime

    def capture_job(runtime, now):
        """Fail before a job exists in the capture case, otherwise capture the real immutable inputs."""
        worker_steps.append("capture")
        if failure == "before_capture":
            raise OSError("Controlled demand capture failure")
        return original_job(runtime, now)

    def fail_build(runtime, job, _replay_jobs):
        """Represent a training failure after optional acceptance of newer weather inputs."""
        jobs.append(job)
        if failure == "stale":
            runtime.weather((TemperatureHour(NOW, 10, NOW),))
        raise OSError("Controlled demand build failure")

    monkeypatch.setattr(app_module, "datetime", Clock)
    monkeypatch.setattr(app_module, "DemandRuntime", runtime_factory)
    monkeypatch.setattr(selection_api, "register", observe_registered_preferences)
    monkeypatch.setattr(DemandRuntime, "job", capture_job)
    monkeypatch.setattr(DemandRuntime, "build", fail_build)

    async def scenario():
        """Run the real demand worker and archive ownership without starting unrelated app workers."""
        application = app_module.create_app(
            tmp_path,
            "demand-retry-test-token-0123456789",
            source="home_assistant",
            database_url=None,
        )
        archive = next(
            context
            for context in application.cleanup_ctx
            if context.__name__ == "archive_lifecycle"
        )(application)
        worker = next(
            context for context in application.cleanup_ctx if context.__name__ == "demand_lifecycle"
        )(application)
        await anext(archive)
        try:
            await anext(worker)
            try:
                async with asyncio.timeout(5):
                    while not any(
                        message.startswith("Household demand forecast update failed")
                        for message in caplog.messages
                    ):
                        await asyncio.sleep(0.01)
            finally:
                await worker.aclose()
        finally:
            await archive.aclose()

    with caplog.at_level(logging.WARNING, logger=app_module.__name__):
        asyncio.run(scenario())
    failures = [
        message
        for message in caplog.messages
        if message.startswith("Household demand forecast update failed")
    ]
    assert len(failures) == 1
    assert worker_steps[:2] == ["preferences", "capture"]
    runtime = runtimes[0]
    if failure == "current":
        assert "Retrying in 5 minutes." in failures[0]
        assert runtime.retry_after == NOW + timedelta(minutes=5)
        assert runtime.failed_key == jobs[0][0]
        assert original_job(runtime, NOW + timedelta(seconds=5)) is None
    else:
        assert "Retrying in 5 seconds." in failures[0]
        assert runtime.retry_after == NOW + timedelta(minutes=3)
        assert original_job(runtime, NOW + timedelta(seconds=5)) is not None
        if failure == "stale":
            assert jobs[0][0] != runtime.key(NOW)
        else:
            assert not jobs


def test_demand_worker_recovers_the_committed_definition_before_publishing(tmp_path, monkeypatch):
    """A durable save with interrupted in-memory adoption recovers at the next real worker capture."""
    terms = (EnergyTerm("sensor.house", 1),)
    prior = DemandConfiguration("Europe/Amsterdam", 3650, terms)
    committed = DemandConfiguration("Europe/Amsterdam", 7300, terms)

    def runtime_factory(store, **options):
        """Interrupt the real post-commit restore before the application worker starts."""
        store.save(prior)
        runtime = DemandRuntime(store, **options)

        def interrupted(_entities):
            """Fail the first history restore after the new definition is durable."""
            raise OSError("Synthetic interrupted history restore")

        with monkeypatch.context() as outage:
            outage.setattr(runtime.history_import, "restore", interrupted)
            with pytest.raises(OSError, match="interrupted history restore"):
                runtime.save_configuration(committed)
        assert store.current == committed
        assert runtime.job(NOW) is None
        return runtime

    monkeypatch.setattr(app_module, "DemandRuntime", runtime_factory)

    async def scenario():
        """Read the recovered forecast and worker availability from the running app."""
        token = "demand-restore-test-0123456789"
        application = app_module.create_app(
            tmp_path, token, source="home_assistant", database_url=None
        )
        async with TestClient(TestServer(application)) as client:
            events = application[EVENTS]
            async with asyncio.timeout(5):
                while "demand:training" not in events.schedules:
                    await asyncio.sleep(0.01)
            response = await client.get("/v1/demand", headers={"Authorization": "Bearer " + token})
            assert response.status == 200
            document = await response.json()
            assert document["configuration"]["annual_kwh"] == 7300
            assert document["issue"] is None
            assert document["forecast"]["configuration_version"] == committed.version
            assert document["forecast"]["steps"]
            assert events.health["demand"]["state"] == "available"
            assert events.schedules["demand:training"]["context"] == {
                "label": "Household consumption"
            }

    asyncio.run(scenario())
