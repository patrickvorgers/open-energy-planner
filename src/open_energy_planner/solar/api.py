"""Solar HTTP and background lifecycle composition, separate from forecast calculations."""

import asyncio
import json
import logging
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial

from aiohttp import web

from open_energy_planner.activities.api import EVENTS
from open_energy_planner.activities.events import Health, Outcome
from open_energy_planner.background_work import background_slot
from open_energy_planner.core.electrical import normalize_phase
from open_energy_planner.core.units import BYTES_PER_KIB
from open_energy_planner.home_assistant.names import source_names
from open_energy_planner.installation.forecast_policy import next_update
from open_energy_planner.notifications.api import NOTIFICATIONS
from open_energy_planner.runtime.diagnostics.logging import BackgroundLog, request_error_message
from open_energy_planner.solar.storage.history import parse_report
from open_energy_planner.storage.writes import complete_write

from .basis import forecast_usable
from .curtailment import FeedbackRequestError
from .ha_forecasts import parse_ha_predictions
from .notifications import explain_solar_problem, solar_forecast_notifications
from .runtime import SolarRuntime
from .wire import parse_configuration, validate_configuration_dates

SOLAR_WORKER_POLL_SECONDS = 5
MAX_HA_FORECAST_BODY_BYTES = 32 * BYTES_PER_KIB * BYTES_PER_KIB
MAX_FEEDBACK_BODY_BYTES = BYTES_PER_KIB * BYTES_PER_KIB
PUBLIC_VALIDATION_MESSAGES = (
    "Invalid phase assignment for the grid connection",
    "Linked inverter phase assignments disagree",
    "Complete the Home Assistant Energy dashboard first",
    "Device membership is managed in the Home Assistant Energy dashboard",
    "Wait for complete Home Assistant panel settings",
    "Panel settings are managed in Home Assistant. Reload before saving",
    "The solar forecast link changed. Reload before saving",
)

_LOGGER = logging.getLogger(__name__)


async def worker(runtime, job):
    """Drain immutable archive writes before propagating request/shutdown cancellation."""
    task = asyncio.create_task(asyncio.to_thread(runtime.build, job))
    cancelled = None
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError as error:
            if task.cancelled():
                raise
            cancelled = error
    if cancelled is not None:
        raise cancelled
    return result


def _decode_history(body):
    """Accept exactly one Recorder failure or a parsed history report."""
    if not isinstance(body, dict):
        raise TypeError("Invalid solar history")
    error = body.get("error")
    if error is None:
        report = parse_report(body)
        return None, report, report.history if report else None
    if set(body) != {"request_version", "error"} or error not in (
        "recorder_unavailable",
        "history_unavailable",
        "unsupported_statistics",
    ):
        raise ValueError("Unsupported solar history failure")
    return error, None, None


def _forecast_flags(runtime, current):
    """Distinguish a usable forecast from a readable installation with no solar sources."""
    configuration = runtime.configuration
    if not configuration or runtime.store.issue:
        return False, False
    if not configuration.sources:
        return False, True
    return bool(forecast_usable(configuration, runtime.forecast, runtime.location, current)), False


def _forecast_health(configuration, usable, no_sources):
    """Explain readiness without treating missing configuration as a failed forecast."""
    if no_sources:
        return Health.AVAILABLE, "No solar forecast is required for this installation."
    if usable:
        return Health.AVAILABLE, "A current solar forecast is available."
    unavailable = Health.UNAVAILABLE if configuration else Health.UNKNOWN
    return unavailable, "Waiting for a usable solar forecast."


def _forecast_retry(runtime, current, no_sources):
    """Publish only a future retry belonging to the current configured forecast inputs."""
    if no_sources:
        return None
    retry = runtime.retry_after
    if not retry or retry <= current:
        return None
    return retry if runtime.failed_key == runtime.key(current) else None


async def _restore_solar_evidence(runtime, lock):
    """Restore committed settings under the lock and read retained feedback off-thread."""
    async with lock:
        if runtime.store.current is not None and runtime.store.issue:
            cancellation = await complete_write(runtime.restore_committed_configuration)
            if cancellation is not None:
                raise cancellation
        recovery = runtime.feedback_restore_job(datetime.now(UTC))
    if recovery:
        recovered = await asyncio.to_thread(runtime.read_feedback, recovery[1], datetime.now(UTC))
        async with lock:
            runtime.install_feedback_restore(recovery, recovered)


SOLAR_RUNTIME = web.AppKey("solar_runtime", SolarRuntime)


@dataclass(frozen=True)
class SolarApi:
    """Application services wired into the Solar HTTP routes and background worker."""

    app: web.Application
    runtime: SolarRuntime
    live: object
    lock: object
    persist: object
    snapshot: object
    membership: object
    connection: object = None

    def validate_phases(self, configuration):
        """Reject solar inverter wiring incompatible with the current installation."""
        installation = self.connection() if self.connection is not None else None
        if installation is None:
            return
        battery_inverters = {row.inverter_id: row.phase for row in installation.inverters}
        for inverter in configuration.inverters:
            normalize_phase(inverter.phase, connection=installation.effective_connection_phases)
            if battery_inverters.get(inverter.inverter_id, inverter.phase) != inverter.phase:
                raise ValueError("Linked inverter phase assignments disagree")


def register(dependencies):
    """Wire authenticated solar routes and its background model worker into the app."""
    app = dependencies.app
    runtime = dependencies.runtime
    live = dependencies.live
    lock = dependencies.lock
    persist = dependencies.persist
    snapshot = dependencies.snapshot
    membership = dependencies.membership
    app[SOLAR_RUNTIME] = runtime

    def activity_context(configuration):
        """Name all captured PV sources without exposing opaque source identities or location."""
        names = source_names(membership.value if membership is not None else None)
        configured = [
            names.get(source.entity_id)
            for source in (configuration.sources if configuration is not None else ())
        ]
        label = (
            ", ".join(dict.fromkeys(name or "Solar production" for name in configured))
            or "Solar production"
        )
        fallback = label == "Solar production" and not all(configured)
        return {"label": label, **({"app_owned": True} if fallback else {})}

    def current_notifications():
        """Read cached forecast availability without waiting for configuration work.

        Unreadable configuration or a held Solar configuration lock returns None.
        Neither state confirms recovery.
        """
        if not runtime.configuration_lock.acquire(blocking=False):
            return None
        try:
            if runtime.store.issue:
                return None
            return solar_forecast_notifications(
                runtime.configuration,
                runtime.forecast,
                live.report.location if live and live.report else None,
                datetime.now(UTC),
                runtime.issue,
            )
        finally:
            runtime.configuration_lock.release()

    app[NOTIFICATIONS].register("solar", current_notifications, explain=explain_solar_problem)

    async def settings(request):
        """Read cached status. Full interval detail is explicitly requested outside the HA sync payload."""
        async with lock:
            return web.json_response(
                runtime.document(datetime.now(UTC), series=request.query.get("series") == "1")
            )

    async def configure(request):
        """Commit only changed definitions with compare-and-set protection and no contract activation."""
        if live is None:
            raise web.HTTPConflict(text="Solar configuration requires Home Assistant mode")
        try:
            body = await request.json()
            candidate = parse_configuration(body)
            validate_configuration_dates(candidate, datetime.now(UTC))
        except (ValueError, TypeError, KeyError, OverflowError):
            raise web.HTTPBadRequest(text="Invalid solar configuration") from None
        async with lock:
            try:
                dependencies.validate_phases(candidate)
                membership.validate_membership("solar", candidate)
                membership.validate_panel_settings(
                    candidate, runtime.store.current, datetime.now(UTC)
                )
            except ValueError as error:
                raise web.HTTPBadRequest(
                    text=request_error_message(
                        error,
                        logger=_LOGGER,
                        operation="Solar configuration validation",
                        safe_messages=PUBLIC_VALIDATION_MESSAGES,
                        fallback="Cannot validate solar settings. Reload the Home Assistant Energy configuration before saving again.",
                    )
                ) from None
            current = runtime.store.current.version if runtime.store.current else None
            if body.get("expected_version") != current:
                raise web.HTTPConflict(text="Solar configuration changed. Reload before saving")
            if candidate.version != current:
                await persist(runtime.save_configuration, candidate, contract_input=False)
        return await settings(request)

    async def history(request):
        """Accept one bounded Recorder response against the exact source/configuration request."""
        try:
            body = await request.clone(client_max_size=BYTES_PER_KIB * BYTES_PER_KIB).json()
            error, report, values = _decode_history(body)
        except (ValueError, TypeError, KeyError, OverflowError):
            raise web.HTTPBadRequest(text="Invalid solar history") from None
        async with lock:
            pending = runtime.request(datetime.now(UTC))
            if pending is None or body.get("request_version") != pending["version"]:
                raise web.HTTPConflict(text="Solar history request changed")
            try:
                cancellation = await complete_write(
                    partial(
                        runtime.receive,
                        body["request_version"],
                        values,
                        datetime.now(UTC),
                        error=error,
                        report=report,
                    )
                )
                if cancellation:
                    raise cancellation
            except ValueError:
                raise web.HTTPBadRequest(text="Invalid solar history source/range") from None
            if request.headers.get("X-OEP-View") == "commands":
                return web.json_response(
                    {"accepted": True, "diagnostics": runtime.history_diagnostics()}
                )
        return await snapshot(request)

    async def feedback(request):
        """Accept only configured feedback through the authenticated Home Assistant peer route."""
        try:
            try:
                body = await request.clone(client_max_size=MAX_FEEDBACK_BODY_BYTES).json()
            except (json.JSONDecodeError, UnicodeDecodeError):
                raise web.HTTPBadRequest(text="Invalid solar curtailment feedback JSON") from None
            async with lock:
                try:
                    cancellation = await complete_write(
                        runtime.receive_feedback, body, datetime.now(UTC)
                    )
                except FeedbackRequestError:
                    raise web.HTTPBadRequest(
                        text="Invalid or outdated solar curtailment feedback"
                    ) from None
                if cancellation:
                    raise cancellation
            return await settings(request)
        except web.HTTPException:
            raise
        except Exception as error:  # noqa: BLE001 - Sanitize unknown failures even after commit.
            raise web.HTTPServiceUnavailable(
                text=request_error_message(
                    error,
                    logger=_LOGGER,
                    operation="Solar curtailment feedback update",
                    fallback="Curtailment feedback could not be updated or displayed. Retained evidence is preserved. Check storage and retry the background refresh.",
                )
            ) from None

    async def ha_forecasts(request):
        """Accept only current selected Energy providers, independently of changing physical meter values."""
        if live is None:
            raise web.HTTPConflict(text="HA forecasts require Home Assistant mode")
        try:
            body = await request.clone(client_max_size=MAX_HA_FORECAST_BODY_BYTES).json()
        except (ValueError, TypeError):
            raise web.HTTPBadRequest(text="Invalid HA solar forecast") from None
        async with lock:
            try:
                hints = (membership.value or {}).get("suggestions", {})
                predictions = parse_ha_predictions(
                    body, hints.get("solar_configurations", []), datetime.now(UTC)
                )
            except (ValueError, TypeError, KeyError, OverflowError):
                raise web.HTTPBadRequest(
                    text="Invalid HA solar forecast or changed Energy association"
                ) from None
            current = {
                entity: tuple((row.version, row.provider_refreshed_at) for row in rows)
                for entity, rows in runtime.ha_predictions.items()
            }
            incoming = {
                entity: tuple((row.version, row.provider_refreshed_at) for row in rows)
                for entity, rows in predictions.items()
            }
            if incoming != current:
                await persist(
                    runtime.save_ha, predictions, runtime.receive_ha, contract_input=False
                )
        return web.json_response({"accepted": True})

    async def lifecycle(_app):
        """Keep network waits and numerical work outside the shared app state lock."""
        forecast_logger = BackgroundLog(_LOGGER, "Solar forecast update")
        events = app.get(EVENTS)

        async def publish_status():
            """Capture availability and schedule together, then publish after leaving the lock."""
            async with lock:
                current = datetime.now(UTC)
                usable, no_sources = _forecast_flags(runtime, current)
                availability, detail = _forecast_health(runtime.configuration, usable, no_sources)
                retry = _forecast_retry(runtime, current, no_sources)
                due = next_update(current, retry) if usable or retry else None
                context = activity_context(runtime.configuration)
            events.availability("solar", availability, detail)
            events.scheduled(
                "solar",
                "training",
                "Update solar forecast",
                due,
                context=context,
            )

        async def install_result(result, activity):
            """Install only a current result and refresh planning before publishing outcomes."""
            async with lock:
                installed = runtime.install(result, datetime.now(UTC))
                if installed:
                    if runtime.forecast is not None:
                        forecast_logger.success("A new solar forecast is available.")
                    if live:
                        await live.refresh_async(commit_on_cancel=False)
                usable = (
                    installed
                    and forecast_usable(
                        runtime.configuration,
                        runtime.forecast,
                        runtime.location,
                        datetime.now(UTC),
                    )
                    if activity
                    else None
                )
            return installed, usable

        async def publish_result(activity, installed, usable):
            """Record the background attempt outside the app state lock."""
            await events.finish(
                activity,
                Outcome.COMPLETED if usable else Outcome.FAILED if installed else Outcome.SKIPPED,
                "A new solar forecast is available."
                if usable
                else "No new usable solar forecast was installed. Existing forecasts retain their original expiry.",
                usable=usable,
            )
            events.availability(
                "solar",
                Health.AVAILABLE if usable else Health.DEGRADED,
                "Solar forecast available." if usable else "Check solar forecast validity.",
            )

        async def record_failure(job):
            """Record a current job failure and return its bounded retry delay in seconds."""
            async with lock:
                failure_recorded = runtime.failed(job, datetime.now(UTC)) if job else False
                retry_seconds = SOLAR_WORKER_POLL_SECONDS
                if (
                    failure_recorded
                    and runtime.retry_after
                    and runtime.retry_after > datetime.now(UTC)
                ):
                    retry_seconds = (runtime.retry_after - datetime.now(UTC)).total_seconds()
            return max(SOLAR_WORKER_POLL_SECONDS, round(retry_seconds))

        async def publish_failure(job, activity):
            """Close an owned failed attempt and record its current bounded retry."""
            if events and job and activity in events.running:
                await events.finish(
                    activity,
                    Outcome.FAILED,
                    "Solar forecast update failed. Retaining only valid forecasts. Planning still requires usable solar data.",
                )
            return await record_failure(job)

        async def run_update():
            """Restore captured evidence and install at most one current forecast."""
            job = None
            activity = None
            try:
                await _restore_solar_evidence(runtime, lock)
                async with lock:
                    current = datetime.now(UTC)
                    job = runtime.job(current)
                    context = activity_context(job[1]) if job else None
                if job:
                    activity = (
                        await events.start(
                            "solar", "training", "Update solar forecast", context=context
                        )
                        if events
                        else None
                    )
                    result = await worker(runtime, job)
                    installed, usable = await install_result(result, activity)
                    if activity:
                        await publish_result(activity, installed, usable)
            except Exception:
                retry_seconds = await publish_failure(job, activity)
                forecast_logger.exception(
                    "Retaining only valid forecasts. Planning still requires usable solar data.",
                    retry_seconds=retry_seconds,
                )

        async def update():
            """Poll availability and refresh due Solar work at the existing cadence."""
            while True:
                required = not _forecast_flags(runtime, datetime.now(UTC))[0]
                with background_slot(live, required=required) as admitted:
                    if admitted:
                        await run_update()
                if events:
                    await publish_status()
                await asyncio.sleep(SOLAR_WORKER_POLL_SECONDS)

        task = asyncio.create_task(update())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    app.cleanup_ctx.append(lifecycle)
    app.router.add_get("/v1/solar", settings)
    app.router.add_put("/v1/solar", configure)
    app.router.add_post("/v1/solar/history", history)
    app.router.add_post("/v1/solar/feedback", feedback)
    app.router.add_post("/v1/solar/ha-forecasts", ha_forecasts)
