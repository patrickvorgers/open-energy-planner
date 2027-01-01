"""Supply one admitted live weather run and bounded original-run evidence to consumers."""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, suppress
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import NamedTuple

from open_energy_planner.activities.api import EVENTS
from open_energy_planner.activities.events import Health, Outcome
from open_energy_planner.background_work import background_slot
from open_energy_planner.core.refresh import next_external_refresh
from open_energy_planner.core.units import MINUTES_PER_HOUR, SECONDS_PER_MINUTE
from open_energy_planner.installation.location import SiteLocation
from open_energy_planner.runtime.diagnostics.logging import BackgroundLog
from open_energy_planner.storage.writes import complete_write

from .history import OpenMeteoTemperatureSource, TemperatureHistoryPaused, temperature_archive_start
from .history import weather_factory as default_history_factory
from .model import TemperatureHour, WeatherHour, version
from .provider import OpenMeteoWeatherSource, live_weather_factory
from .run import MAX_LIVE_RUN_AGE_HOURS, ForecastWeatherRun

WEATHER_RETRY_MINUTES = 30
WEATHER_REFRESH_HOURS = 1
WEATHER_RECEIPT_AGE_HOURS = 2
WEATHER_RETRY_SECONDS = WEATHER_RETRY_MINUTES * SECONDS_PER_MINUTE
WEATHER_REFRESH_SECONDS = WEATHER_REFRESH_HOURS * MINUTES_PER_HOUR * SECONDS_PER_MINUTE
_LOGGER = logging.getLogger(__name__)


def _location_matches(live, location):
    """Check whether an in-flight reply still belongs to the active installation."""
    return location is not None and live.report is not None and live.report.location == location


def _publication_outcome(installed, rows):
    """Distinguish rejected responses from accepted empty and usable responses."""
    if not installed:
        return Outcome.SKIPPED
    return Outcome.COMPLETED if rows else Outcome.FAILED


@dataclass(frozen=True, kw_only=True)
class WeatherPolling:
    """Bind the weather provider lifecycle to its history boundary and poll cadence."""

    factory: Callable[..., AbstractAsyncContextManager] | None
    oldest_history: Callable[[], datetime | None] | None
    poll_seconds: float


class LiveWeatherPublication(NamedTuple):
    """Carry one admitted run with provenance, validity and the newest receipt clock."""

    rows: tuple[WeatherHour, ...]
    service: dict
    reference: str | None
    until: datetime | None
    received_at: datetime | None


@dataclass(frozen=True, kw_only=True)
class LiveWeatherRecipients:
    """Pair demand for current forecasts and original runs with their publication callbacks."""

    needs_live: Callable[[], bool]
    receive_live: Callable[[SiteLocation | None, LiveWeatherPublication], None]
    needs_original_runs: Callable[[], bool]
    receive_original_runs: Callable[[SiteLocation, tuple[ForecastWeatherRun, ...]], Awaitable[None]]


@dataclass(frozen=True, kw_only=True)
class TemperatureHistoryRecipient:
    """Pair demand for historical temperature evidence with its publication callback."""

    needs_history: Callable[[], bool]
    receive_history: Callable[[tuple[TemperatureHour, ...]], None]


class LiveWeather:
    """Publish durable weather evidence before making one accepted run available to consumers."""

    def __init__(self, store):
        """Borrow the weather namespace used by the provider cache and forecast provenance."""
        self.store = store
        self.clear()

    def clear(self):
        """Revoke evidence admitted for a previous location."""
        self.rows, self.service, self.reference = (), {}, None
        self.known_at = self.valid_until = None

    def next_refresh(self, attempted_at, cadence):
        """Schedule against the admitted run, even when its replacement failed."""
        return next_external_refresh(attempted_at, cadence, self.known_at, self.valid_until)

    async def accept(self, rows, service):
        """Separate receipt time from run identity and archive new content only once."""
        rows, service = tuple(rows), dict(service or {})
        if not rows:
            self.clear()
            return LiveWeatherPublication((), {}, None, None, None)
        received_at = rows[-1].received_at
        known_at, age_hours = received_at, WEATHER_RECEIPT_AGE_HOURS
        if service:
            known_at = datetime.fromisoformat(service["initialized_at"])
            age_hours = MAX_LIVE_RUN_AGE_HOURS
        until = known_at + timedelta(hours=age_hours)
        unchanged = self._same_evidence(rows, service)
        reference = self.reference
        if not unchanged:
            reference = await self._archive(rows)
        if datetime.now(UTC) >= until:
            raise ValueError("Live weather expired before publication")
        if not unchanged:
            self.rows, self.service, self.reference = rows, service, reference
        self.known_at, self.valid_until = known_at, until
        return LiveWeatherPublication(self.rows, self.service, self.reference, until, received_at)

    async def _archive(self, rows):
        """Persist changed evidence before it can replace the active run."""
        evidence = json.loads(json.dumps([asdict(row) for row in rows], default=str))
        reference = version(evidence)
        cancellation = await complete_write(
            self.store.archive_series, "weather", reference, evidence
        )
        if cancellation:
            raise cancellation
        return reference

    def _same_evidence(self, rows, service):
        """Compare published values and provenance independently of receipt times."""
        return (
            len(rows) == len(self.rows)
            and {key: value for key, value in service.items() if key != "received_at"}
            == {key: value for key, value in self.service.items() if key != "received_at"}
            and all(
                previous == replace(new, received_at=previous.received_at)
                for previous, new in zip(self.rows, rows, strict=True)
            )
        )


def register(app, live, lock, store, polling: WeatherPolling, recipients: LiveWeatherRecipients):
    """Own provider refreshes while domain consumers receive normalized evidence under the app lock."""
    weather_factory = polling.factory
    if weather_factory is live_weather_factory:
        weather_factory = partial(
            weather_factory, store=store, history_start=polling.oldest_history
        )
    archive = LiveWeather(store)
    if weather_factory is not None and live is not None:

        async def weather_lifecycle(_app):
            """Refresh shared forecast weather hourly. Retry failures after 30 minutes and detect site changes."""
            async with weather_factory() as source:
                weather_logger = BackgroundLog(_LOGGER, "Live weather refresh")
                events = app.get(EVENTS)

                def owns_live_weather(location):
                    """Match the current site and an enabled live weather consumer."""
                    return _location_matches(live, location) and recipients.needs_live()

                async def install_weather(location, weather, now):
                    """Archive and publish the response only while its installation still matches."""
                    async with lock:
                        if not owns_live_weather(location):
                            return False
                        if weather:
                            publication = await archive.accept(
                                weather, getattr(source, "service", None)
                            )
                            recipients.receive_live(location, publication)
                        if (
                            isinstance(source, OpenMeteoWeatherSource)
                            and recipients.needs_original_runs()
                        ):
                            await recipients.receive_original_runs(location, source.forecast_runs)
                        report_weather_acceptance(weather, now)
                        return True

                def report_weather_acceptance(weather, now):
                    """Report new weather separately from a retained run after an empty reply."""
                    health = Health.AVAILABLE
                    detail = "Live weather available."
                    if weather:
                        weather_logger.success(f"Received {len(weather)} weather hours.")
                    else:
                        health = Health.DEGRADED
                        detail = "No new usable live weather. Check forecast validity."
                        cadence = timedelta(hours=WEATHER_REFRESH_HOURS)
                        weather_logger.unavailable(
                            "Existing forecasts keep their original validity.",
                            reason="no usable current weather hours were returned",
                            retry_seconds=(
                                archive.next_refresh(now, cadence) - now
                            ).total_seconds(),
                        )
                    if events:
                        events.availability("solar-weather", health, detail)

                async def finish_weather(activity, installed, weather):
                    """Report the admitted, empty or superseded outcome without crossing the app lock."""
                    outcome = _publication_outcome(installed, weather)
                    descriptions = {
                        Outcome.SKIPPED: "Live weather was discarded because the installation changed.",
                        Outcome.COMPLETED: "Live weather received.",
                        Outcome.FAILED: "No usable live weather returned. Existing forecasts keep their original validity.",
                    }
                    await events.finish(
                        activity,
                        outcome,
                        descriptions[outcome],
                        usable=outcome == Outcome.COMPLETED,
                    )

                async def refresh_weather(location, now):
                    """Run a due provider attempt and return the established next deadline."""
                    cadence = timedelta(minutes=WEATHER_RETRY_MINUTES)
                    due = archive.next_refresh(now, cadence)
                    activity = (
                        await events.start(
                            "solar-weather",
                            "weather",
                            "Fetch live weather",
                            context={"label": "Live weather"},
                        )
                        if events
                        else None
                    )
                    try:
                        weather = await source.read(location, now)
                        installed = await install_weather(location, weather, now)
                        cadence = timedelta(hours=WEATHER_REFRESH_HOURS)
                        due = archive.next_refresh(now, cadence) if installed else None
                        if activity:
                            await finish_weather(activity, installed, weather)
                    except Exception as error:
                        if asyncio.current_task().cancelling():
                            raise asyncio.CancelledError from error
                        if getattr(error, "status", None) == 429:
                            due = now + cadence
                        delay = (due - now).total_seconds()
                        if not await report_live_failure(location, activity, error, delay):
                            due = None
                    return due

                async def report_live_failure(location, activity, error, delay):
                    """Report failure only while that request owns the active weather target."""
                    async with lock:
                        current = bool(owns_live_weather(location))
                        tracked = activity is not None and activity in events.running
                        if current:
                            invalid = isinstance(error, ValueError)
                            weather_logger.exception(
                                "Existing forecasts keep their original validity.",
                                retry_seconds=delay,
                                expected=invalid,
                                reason="invalid weather data" if invalid else None,
                            )
                            if tracked:
                                events.availability(
                                    "solar-weather",
                                    Health.DEGRADED,
                                    "Live weather refresh failed. Check forecast validity.",
                                )
                    if tracked:
                        if current:
                            await events.finish(
                                activity,
                                Outcome.FAILED,
                                "Live weather refresh failed. Existing forecasts keep their original validity.",
                            )
                        else:
                            await finish_weather(activity, False, ())
                    return current

                def schedule_weather(location, due):
                    """Publish only a deadline that still belongs to the configured site."""
                    if not events:
                        return
                    if due is not None and owns_live_weather(location):
                        events.scheduled(
                            "solar-weather",
                            "weather",
                            "Fetch live weather",
                            due,
                            context={"label": "Live weather"},
                        )
                    else:
                        events.withdraw("solar-weather")

                async def refresh_scheduled_weather(target, due, now):
                    """Perform due provider I/O outside the lock and publish only a current schedule."""
                    if target is not None and (due is None or now >= due):
                        due = await refresh_weather(target, now)
                    async with lock:
                        schedule_weather(target, due)
                    return due

                def live_weather_target():
                    """Capture the installation site and the enabled provider target together."""
                    location = live.report.location if live.report else None
                    return location, location if recipients.needs_live() else None

                async def update_weather():
                    """Capture the active weather target and keep its refresh deadline."""
                    last_location = target = due = None
                    last_history_start = None
                    while True:
                        now = datetime.now(UTC)
                        async with lock:
                            location, configured_target = live_weather_target()
                            if location != last_location:
                                archive.clear()
                                recipients.receive_live(
                                    location, LiveWeatherPublication((), {}, None, None, None)
                                )
                                last_location = location
                            if configured_target != target:
                                target, due = configured_target, None
                                if events:
                                    events.withdraw("solar-weather")
                            history_start = (
                                polling.oldest_history() if polling.oldest_history else None
                            )
                            if history_start != last_history_start:
                                last_history_start, due = history_start, now
                        due = await refresh_scheduled_weather(target, due, now)
                        await asyncio.sleep(polling.poll_seconds)

                async def import_original_runs(location, now, history_logger):
                    """Publish a partial original-run cohort only for an unchanged site."""
                    try:
                        runs = await source.import_runs(
                            location, now, stopping=live.background_work.planning.is_set
                        )
                        async with lock:
                            if (
                                _location_matches(live, location)
                                and recipients.needs_original_runs()
                            ):
                                await recipients.receive_original_runs(location, runs)
                    except Exception as error:
                        if asyncio.current_task().cancelling():
                            raise asyncio.CancelledError from error
                        async with lock:
                            if not (
                                _location_matches(live, location)
                                and recipients.needs_original_runs()
                            ):
                                return
                            history_logger.exception(
                                "Current solar forecasts remain available. Missing historical original forecasts are retried after the import backoff.",
                                expected=isinstance(error, ValueError),
                                reason="invalid original forecast data"
                                if isinstance(error, ValueError)
                                else None,
                            )

                async def update_original_runs():
                    """Import small historical original-run batches independently of current forecast publication."""
                    history_logger = BackgroundLog(_LOGGER, "Historical weather run import")
                    while True:
                        now = datetime.now(UTC)
                        async with lock:
                            location = live.report.location if live.report else None
                            configured = recipients.needs_original_runs()
                        if not configured:
                            live.background_work.report("Original weather runs", 0, 0)
                        elif location:
                            with background_slot(live) as admitted:
                                if admitted:
                                    await import_original_runs(location, now, history_logger)
                        await asyncio.sleep(polling.poll_seconds)

                task = asyncio.create_task(update_weather())
                history_task = (
                    asyncio.create_task(update_original_runs())
                    if isinstance(source, OpenMeteoWeatherSource)
                    else None
                )
                if history_task is None:
                    for owner in (
                        "Original weather runs",
                        "Original weather downloads",
                        "Original weather retries",
                    ):
                        live.background_work.report(owner, 0, 0)
                else:
                    for owner, reader in (
                        ("Original weather runs", source.initial_history_progress),
                        ("Original weather downloads", source.initial_download_progress),
                        ("Original weather retries", source.initial_retry_progress),
                    ):
                        live.background_work.register_progress(
                            owner,
                            lambda reader=reader: (
                                reader() if recipients.needs_original_runs() else (0, 0)
                            ),
                        )
                try:
                    yield
                finally:
                    task.cancel()
                    if history_task is not None:
                        history_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
                    if history_task is not None:
                        with suppress(asyncio.CancelledError):
                            await history_task

        app.cleanup_ctx.append(weather_lifecycle)
    elif live is not None:
        for owner in (
            "Original weather runs",
            "Original weather downloads",
            "Original weather retries",
        ):
            live.background_work.report(owner, 0, 0)


def register_history(
    app, live, lock, documents, polling: WeatherPolling, recipient: TemperatureHistoryRecipient
):
    """Supply completed historical temperature hours to training independently of live forecasts."""
    weather_factory = polling.factory
    if live is None:
        return
    if weather_factory is None:
        live.background_work.report("Historical temperatures", 0, 0)
        return
    if weather_factory is default_history_factory:
        weather_factory = partial(weather_factory, documents, history_start=polling.oldest_history)
    events = app[EVENTS]

    async def weather_lifecycle(_app):
        """Fetch temperature independently from planning, with hourly success and 30-minute failure retries."""
        async with weather_factory() as weather_source:
            weather_logger = BackgroundLog(_LOGGER, "Historical temperature refresh")
            accepted_scope = attempted_scope = None

            def temperature_scope():
                """Keep the initial backlog aware of newly discovered older Recorder history."""
                location = live.report.location if live.report else None
                if location is None or not recipient.needs_history():
                    return None
                oldest = polling.oldest_history() if polling.oldest_history else None
                return location, temperature_archive_start(datetime.now(UTC), oldest)

            def temperature_progress():
                """Count only an accepted attempt covering the current site and history boundary."""
                if not recipient.needs_history():
                    return 0, 0
                scope = temperature_scope()
                if scope is None:
                    return 0, None
                covered = (
                    accepted_scope is not None
                    and scope[0] == accepted_scope[0]
                    and scope[1] >= accepted_scope[1]
                )
                return int(covered), 1

            live.background_work.register_progress("Historical temperatures", temperature_progress)

            async def install_temperatures(location, temperatures, scope):
                """Publish completed hours only for the current site and demand configuration."""
                nonlocal accepted_scope, attempted_scope
                async with lock:
                    if not (recipient.needs_history() and _location_matches(live, location)):
                        return False
                    recipient.receive_history(temperatures)
                    attempted_scope = scope
                    accepted_scope = scope if temperatures else None
                    if temperatures:
                        weather_logger.success(
                            f"Received {len(temperatures)} temperature hours. Next refresh in {WEATHER_REFRESH_SECONDS / SECONDS_PER_MINUTE:g} minutes."
                        )
                    else:
                        weather_logger.unavailable(
                            "Calendar consumption forecasting remains available without temperature data.",
                            reason="no usable temperature hours",
                            retry_seconds=WEATHER_REFRESH_SECONDS,
                        )
                    return True

            async def finish_temperatures(activity, installed, temperatures):
                """Report availability only after the current installation accepts the result."""
                outcome = _publication_outcome(installed, temperatures)
                descriptions = {
                    Outcome.SKIPPED: "Historical temperatures were discarded because the location or demand configuration changed.",
                    Outcome.COMPLETED: "Historical temperatures received.",
                    Outcome.FAILED: "No usable temperature hours returned. Calendar consumption forecasting remains available.",
                }
                await events.finish(
                    activity, outcome, descriptions[outcome], usable=outcome == Outcome.COMPLETED
                )
                if installed:
                    events.availability(
                        "temperature-weather",
                        Health.AVAILABLE if temperatures else Health.DEGRADED,
                        "Historical temperatures available."
                        if temperatures
                        else "Calendar consumption forecasting remains available without temperature data.",
                    )

            async def refresh_temperatures(location):
                """Run one bounded attempt and retain the established refresh or retry delay."""
                delay = WEATHER_RETRY_SECONDS
                activity = await events.start(
                    "temperature-weather",
                    "weather",
                    "Fetch historical temperatures",
                    context={"label": "Household consumption"},
                )
                try:
                    now = datetime.now(UTC)
                    scope = temperature_scope()
                    temperatures = (
                        await weather_source.read(
                            location, now, stopping=live.background_work.planning.is_set
                        )
                        if isinstance(weather_source, OpenMeteoTemperatureSource)
                        else await weather_source.read(location, now)
                    )
                    installed = await install_temperatures(location, temperatures, scope)
                    delay = WEATHER_REFRESH_SECONDS
                    await finish_temperatures(activity, installed, temperatures)
                except TemperatureHistoryPaused:
                    delay = polling.poll_seconds
                    await events.finish(
                        activity,
                        Outcome.SKIPPED,
                        "Historical temperatures will continue after planning.",
                    )
                except Exception as error:
                    if asyncio.current_task().cancelling():
                        raise asyncio.CancelledError from error
                    await events.finish(
                        activity,
                        Outcome.FAILED,
                        "Weather refresh failed. Calendar consumption forecasting remains available. Existing forecasts keep their original expiry.",
                    )
                    events.availability(
                        "temperature-weather",
                        Health.DEGRADED,
                        "Calendar consumption forecasting remains available without fresh temperature data.",
                    )
                    weather_logger.exception(
                        "Existing valid forecasts retain their expiry. Calendar consumption forecasting does not require fresh temperature data.",
                        retry_seconds=WEATHER_RETRY_SECONDS,
                        expected=isinstance(error, ValueError),
                        reason="invalid weather data" if isinstance(error, ValueError) else None,
                    )
                return delay

            async def schedule_temperatures(delay):
                """Publish the next due time only while temperature evidence is still requested."""
                async with lock:
                    active = bool(
                        recipient.needs_history() and live.report and live.report.location
                    )
                if active:
                    events.scheduled(
                        "temperature-weather",
                        "weather",
                        "Fetch historical temperatures",
                        datetime.now(UTC) + timedelta(seconds=delay),
                        context={"label": "Household consumption"},
                    )
                else:
                    events.withdraw("temperature-weather")

            async def wait_for_temperature_refresh(delay):
                """Wake early on a changed accepted history boundary, preserving provider failure backoff."""
                scope = temperature_scope()
                if (
                    delay != WEATHER_REFRESH_SECONDS
                    or attempted_scope is None
                    or polling.oldest_history is None
                    or scope is None
                    or scope[0] != attempted_scope[0]
                ):
                    await asyncio.sleep(delay)
                    return
                loop = asyncio.get_running_loop()
                due = loop.time() + delay
                while True:
                    scope = temperature_scope()
                    if (
                        scope is None
                        or scope[0] != attempted_scope[0]
                        or scope[1] < attempted_scope[1]
                    ):
                        return
                    remaining = due - loop.time()
                    if remaining <= 0:
                        return
                    await asyncio.sleep(min(remaining, polling.poll_seconds))

            async def update_weather():
                """Use HA's current location. Missing weather leaves calendar models available."""
                last_location = None
                while True:
                    async with lock:
                        location = live.report.location if live.report else None
                        configured = recipient.needs_history()
                        if location != last_location:
                            recipient.receive_history(())
                            last_location = location
                    delay = polling.poll_seconds
                    if configured and location is not None:
                        with background_slot(live) as admitted:
                            if admitted:
                                delay = await refresh_temperatures(location)
                    await schedule_temperatures(delay)
                    await wait_for_temperature_refresh(delay)

            task = asyncio.create_task(update_weather())
            try:
                yield
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    app.cleanup_ctx.append(weather_lifecycle)
