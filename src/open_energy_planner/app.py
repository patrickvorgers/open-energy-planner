"""Local authenticated app with explicitly separated synthetic and HA input modes."""

import asyncio
import hmac
import logging
import os
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING
from uuid import uuid4

from aiohttp import web

from open_energy_planner.appliances.cycles.api import register as register_appliances
from open_energy_planner.appliances.ev.api import register as register_ev
from open_energy_planner.appliances.ev.ere import meter_evidence
from open_energy_planner.appliances.thermal.api import ThermalApiRequest
from open_energy_planner.appliances.thermal.api import register as register_thermal
from open_energy_planner.contracts.api import ContractAPI
from open_energy_planner.contracts.bonus_history import BonusBudgetPreview, BonusHistory
from open_energy_planner.contracts.storage import ContractStore
from open_energy_planner.core.units import BYTES_PER_KIB
from open_energy_planner.home_assistant.observation_wire import (
    RepeatedGridMeter,
    parse_configuration,
)
from open_energy_planner.runtime.diagnostics.logging import (
    BackgroundLog,
    register_lifecycle,
    request_error_message,
)
from open_energy_planner.savings.diagnostics import (
    REFERENCE_FORECAST_MESSAGES,
    REFERENCE_FORECAST_UNAVAILABLE,
    public_reference_plan,
)
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import (
    DEFAULT_HISTORY_LIMIT,
    SqlPlanRepository,
)
from open_energy_planner.storage.counters import CounterStore

from .background_work import background_slot
from .build_info import RELEASE
from .demand.api import DemandApiRequest
from .demand.api import register as register_demand
from .demand.runtime import DemandRuntime
from .demand.storage import DemandStore
from .forecast_selection.device_history import replay_weather_history_floor
from .frontend.assets import is_public
from .frontend.assets import register as register_assets
from .frontend.session import (
    BROWSER_SESSION_CHANGES,
    SESSION_REVOCATIONS,
    BrowserSessionChanges,
    browser_session_requested,
    has_session_cookie,
    renew_session_cookie,
    same_origin_write,
    set_session_cookie,
)
from .frontend.session import register as register_session
from .home_assistant.catalogue import HACatalogue
from .home_assistant.lifecycle import HomeAssistantLifecycle
from .home_assistant.source_choices import configured_sources
from .installation.api import InstallationApiRequest
from .installation.api import register as register_installation
from .installation.api.setup import SetupApiRequest
from .installation.api.setup import register as register_setup
from .installation.basis import InstallationBasisSource
from .installation.commands import PLAN_SCHEMA_VERSION
from .installation.storage import (
    InstallationStore,
)
from .installation.storage import (
    sources as installation_sources,
)
from .live_inputs import LiveInputs
from .mcp.access import MCP_PATH
from .mcp.planning import PlanningTools
from .mcp.protocol import register as register_mcp
from .notifications.api import NOTIFICATIONS
from .notifications.api import register as register_notifications
from .notifications.collection import NotificationCenter
from .optimization.storage import StrategyStore
from .optimization.strategy_api import register as register_strategy
from .prices.api import EFFECTIVE_PRICE_INPUTS
from .prices.api import register as register_prices
from .prices.daily import DailyPrices
from .runtime.connection_check import register_connection_check
from .runtime.diagnostics.monthly_peak_notice import next_peak_notice, register_peak_notice
from .runtime.diagnostics.planning_notifications import (
    PlanningStatus,
    planning_notifications,
)
from .runtime.initial_preparation import register_initial_preparation
from .runtime.input_activation import ContractInputBinding, InputActivation
from .runtime.observation_ingress import ObservationIngress
from .runtime.planning_lifecycle import PlanningLifecycle
from .runtime.settings_reads import NO_COMMANDS, ApplicationStateLock, mark_command_free
from .runtime.snapshot import create_snapshot_handler, device_catalogue
from .solar import api as solar_api
from .solar.api import SolarApi
from .solar.api import register as register_solar
from .solar.runtime import SolarRuntime
from .solar.storage import SolarStore
from .storage.adapters.documents import SqlDocuments
from .storage.series import SeriesArchive
from .storage.writes import complete_write
from .weather.service import LiveWeatherRecipients, TemperatureHistoryRecipient, WeatherPolling
from .weather.service import register as register_live_weather
from .weather.service import register_history as register_weather_history

if TYPE_CHECKING:
    from .activities.events import Events


_ADMIN_TOKEN = web.AppKey("admin_token", str)
MIN_API_TOKEN_LENGTH = 24
DEFAULT_REQUEST_LIMIT_KIB = 256
FORECAST_WORKER_POLL_SECONDS = 5
PRICE_SCHEDULE_POLL_SECONDS = 30
APPLIANCE_LIFECYCLE_TICK_SECONDS = 5
DATABASE_URL_UNSET = object()
_LOGGER = logging.getLogger(__name__)


async def _record_calibration_observation(installation, live, report):
    """Persist calibration evidence when the ledger is healthy and calibration is enabled.

    Invalidate the live plan only when the calibration command revision changes.

    Returns:
        A deferred cancellation to raise after the caller installs the live capture,
        or None when no cancellation was received or the write was skipped.
    """
    if installation.current is None or not any(
        battery.calibration_enabled for battery in installation.current.batteries
    ):
        return None
    previous_progress = installation.calibration.command_revision
    cancellation = None
    if installation.calibration.issue is None:
        cancellation = await complete_write(installation.observe, report)
    if installation.calibration.command_revision != previous_progress:
        live.invalidate("battery_calibration_changed")
    return cancellation


def _register_plan_archive(app, repository):
    """Expose immutable archive reads independently of live command state."""
    from .installation.api.archive import read_archived_plan
    from .runtime.diagnostics.http import phase

    async def plan_history(request):
        """List bounded immutable archive summaries without changing the active plan."""
        try:
            limit = int(request.query.get("limit", DEFAULT_HISTORY_LIMIT))
            with phase(request, "archive"):
                items = await asyncio.to_thread(
                    repository.list_plans, limit=limit, before=request.query.get("before")
                )
        except (ValueError, TypeError):
            raise web.HTTPBadRequest(text="Invalid plan history query") from None
        except OSError:
            raise web.HTTPServiceUnavailable(text="Plan archive unavailable") from None
        return web.json_response(
            {"plans": items, "next_before": items[-1]["plan_id"] if len(items) == limit else None}
        )

    async def archived_plan(request):
        """Read original content for inspection only. Never reinstall archived commands."""
        plan = await read_archived_plan(repository, request.match_info["plan_id"])
        return await asyncio.to_thread(lambda: web.json_response(public_reference_plan(plan)))

    app.router.add_get("/v1/plans", plan_history)
    app.router.add_get("/v1/plans/{plan_id}", archived_plan)


@dataclass(frozen=True, kw_only=True)
class _DemandAppInputs:
    """Register household demand routes and their worker on the same runtime."""

    demand: DemandRuntime
    live: LiveInputs | None
    setup_catalogue: HACatalogue
    lock: ApplicationStateLock
    events: "Events"
    persist_then_install: Callable[..., Awaitable[None]]
    snapshot: Callable[[web.Request], Awaitable[web.StreamResponse]]
    refresh_preferences: Callable[[], None]

    def register(self, app, weather_documents, temperature_polling):
        """Register routes, demand forecasts and independent historical temperature input."""
        build = register_demand(
            DemandApiRequest(
                app,
                self.demand,
                self.live,
                self.setup_catalogue,
                self.lock,
                self.persist_then_install,
                self.snapshot,
            )
        )
        _register_demand_worker(app, self, build)
        register_weather_history(
            app,
            self.live,
            self.lock,
            weather_documents,
            temperature_polling,
            TemperatureHistoryRecipient(
                needs_history=lambda: self.demand.configuration is not None,
                receive_history=self.demand.weather,
            ),
        )


def _register_demand_worker(app, inputs, build):
    """Register background demand work with the app's model preferences and shared lock."""
    demand, lock, events = inputs.demand, inputs.lock, inputs.events

    async def demand_lifecycle(_app):
        """Fit and archive in a background thread. Never block HTTP/HA on model work or provider fetching."""
        forecast_logger = BackgroundLog(_LOGGER, "Household demand forecast update")
        from .activities.events import Health, Outcome
        from .demand.basis import forecast_usable
        from .installation.forecast_policy import forecast_refresh_due, next_update

        events.availability("demand", Health.UNKNOWN, "Waiting for a current consumption forecast.")

        async def install_forecast(job):
            """Install a still-current forecast and report its actual usability."""
            async with events.attempt(
                "demand",
                "training",
                "Update consumption forecast",
                failure="The forecast update failed. Retained forecasts keep their original validity. Check Forecast quality before relying on learned models.",
                context={"label": "Household consumption"},
            ) as activity:
                result = await build(job)
                async with lock:
                    installed = demand.install(result, datetime.now(UTC))
                    usable = installed and forecast_usable(
                        demand.configuration, demand.forecast, datetime.now(UTC)
                    )
                await events.finish(
                    activity,
                    Outcome.COMPLETED
                    if usable
                    else Outcome.FAILED
                    if installed
                    else Outcome.SKIPPED,
                    "A new consumption forecast is available."
                    if usable
                    else "No new usable forecast was installed. Inputs may have changed or training evidence may be insufficient.",
                    usable=usable,
                )
                events.availability(
                    "demand",
                    Health.AVAILABLE if usable else Health.DEGRADED,
                    "Current consumption forecast installed."
                    if usable
                    else "Check current consumption forecast validity.",
                )
                if usable:
                    forecast_logger.success(
                        f"A new consumption forecast is available. Model status: {demand.model_status.replace('_', ' ')}."
                    )

        async def capture_forecast_job():
            """Recover the committed definition before capturing a consistent input generation."""
            async with lock:
                if demand.store.current is not None and demand.store.issue:
                    cancellation = await complete_write(demand.restore_committed_configuration)
                    if cancellation is not None:
                        raise cancellation
                inputs.refresh_preferences()
                current = datetime.now(UTC)
                return demand.job(current)

        async def forecast_retry_seconds(job):
            """Record and report backoff only for a failure on the current generation."""
            async with lock:
                failure_recorded = job is not None and demand.failed(job[0], datetime.now(UTC))
                retry_seconds = (
                    (demand.retry_after - datetime.now(UTC)).total_seconds()
                    if failure_recorded
                    and demand.retry_after
                    and demand.retry_after > datetime.now(UTC)
                    else FORECAST_WORKER_POLL_SECONDS
                )
            return max(FORECAST_WORKER_POLL_SECONDS, round(retry_seconds))

        def publish_forecast_status():
            """Project current forecast availability and the next scheduled update."""
            current = datetime.now(UTC)
            usable = not demand.store.issue and forecast_usable(
                demand.configuration, demand.forecast, current
            )
            events.availability(
                "demand",
                Health.AVAILABLE
                if usable
                else Health.UNAVAILABLE
                if demand.configuration
                else Health.UNKNOWN,
                "A current consumption forecast is available."
                if usable
                else "Waiting for a usable consumption forecast.",
            )
            events.scheduled(
                "demand",
                "training",
                "Update consumption forecast",
                next_update(current, demand.retry_after)
                if demand.configuration and not demand.store.issue
                else None,
                context={"label": "Household consumption"},
            )

        async def update():
            """Capture and install one forecast at a time before publishing its health."""
            while True:
                job = None
                try:
                    current = datetime.now(UTC)
                    required = (
                        not forecast_usable(demand.configuration, demand.forecast, current)
                        or forecast_refresh_due(demand.forecast, current)
                        or bool(demand.store.issue)
                    )
                    with background_slot(inputs.live, required=required) as admitted:
                        if admitted:
                            job = await capture_forecast_job()
                            if job is not None:
                                await install_forecast(job)
                except Exception:
                    retry_seconds = await forecast_retry_seconds(job)
                    forecast_logger.exception(
                        "The previous forecast keeps its original validity. Check storage and forecast status if this persists.",
                        retry_seconds=retry_seconds,
                    )
                publish_forecast_status()
                await asyncio.sleep(FORECAST_WORKER_POLL_SECONDS)

        task = asyncio.create_task(update())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    app.cleanup_ctx.append(demand_lifecycle)


@dataclass(frozen=True, kw_only=True)
class _WeatherForecastInputs:
    """Borrow the archive, provider and two consumers of one weather installation."""

    factory: Callable[..., AbstractAsyncContextManager] | None
    store: SeriesArchive
    demand: DemandRuntime
    solar: SolarRuntime
    oldest_demand_history: Callable[[], datetime | None]


def _register_weather_inputs(app, live, lock, sources):
    """Project shared weather into its independent solar and demand consumers."""
    demand, solar = sources.demand, sources.solar
    accepted_solar_configuration = None

    def solar_configured():
        """Enable solar weather and original-run work when PV has at least one source."""
        return bool(solar.configuration and solar.configuration.sources)

    def device_weather_configured():
        """Use shared original weather for selected temperature-sensitive devices."""
        return demand.configuration is not None and any(
            item["weather_sensitive"] for item in demand.consumers.selected
        )

    def oldest_original_run_history():
        """Keep solar history and admit up to a year of device comparison weather."""
        device_start = sources.oldest_demand_history() if device_weather_configured() else None
        if device_start is not None:
            device_start = max(device_start, replay_weather_history_floor(datetime.now(UTC)))
        return min(
            (
                instant
                for instant in (
                    device_start,
                    solar.weather_history_start(),
                )
                if instant is not None
            ),
            default=None,
        )

    def receive_live_weather(location, publication):
        """Send one accepted run to the two independent prediction owners."""
        from .weather.model import TemperatureHour

        solar.set_weather(
            location,
            publication.rows,
            service=publication.service,
            received_at=publication.received_at,
        )
        demand.set_live_weather(
            tuple(
                TemperatureHour(row.start, row.celsius, row.received_at) for row in publication.rows
            ),
            publication.reference,
            publication.until,
        )

    async def receive_original_runs(location, runs):
        """Commit a partial cohort without withdrawing missing runs, even during cancellation."""
        nonlocal accepted_solar_configuration
        if device_weather_configured():
            demand.set_original_weather_runs(runs)
        if not solar_configured():
            accepted_solar_configuration = None
            return
        if (
            accepted_solar_configuration is solar.configuration
            and solar.location == location
            and solar.run_evidence_revision is not None
            and solar.forecast_runs == runs
        ):
            return
        accepted_solar_configuration = None
        cancellation = await complete_write(
            partial(solar.set_forecast_runs, authoritative=False), location, runs
        )
        if cancellation:
            raise cancellation
        accepted_solar_configuration = solar.configuration

    register_live_weather(
        app,
        live,
        lock,
        sources.store,
        WeatherPolling(
            factory=sources.factory,
            oldest_history=oldest_original_run_history,
            poll_seconds=solar_api.SOLAR_WORKER_POLL_SECONDS,
        ),
        LiveWeatherRecipients(
            needs_live=lambda: solar_configured() or demand.configuration is not None,
            receive_live=receive_live_weather,
            needs_original_runs=lambda: solar_configured() or device_weather_configured(),
            receive_original_runs=receive_original_runs,
        ),
    )


def _discard_incompatible_active_plan(repository):
    """Remove incompatible command authority while retaining historical evidence."""
    plan = repository.state["plan"]
    if plan and not _compatible_active_plan(plan):
        repository.state["plan"] = None
        repository.save()


def _compatible_active_plan(plan):
    """Use only the current release and schema with the original input proof."""
    return (
        plan.get("release") == RELEASE
        and plan.get("schema") == PLAN_SCHEMA_VERSION
        and "input_sha256" in plan
    )


def _restore_live_configuration(live, installation, repository):
    """Apply installation bindings or the last submitted live measurement configuration."""
    saved = repository.state.get("measurement_config")
    if installation.current:
        live.install_configuration(installation_sources(installation.current))
        return
    if saved:
        try:
            configuration = parse_configuration(saved, revision=saved["revision"])
        except RepeatedGridMeter:
            logging.getLogger(__name__).warning(
                "Stored measurement sources contain a repeated grid meter. Select distinct meters "
                "in installation settings before resuming planning."
            )
        else:
            live.configure(configuration)
            return
    live.refresh()


def _register_archive_lifecycle(app, repository, lock, save_state):
    """Register the durability worker before any task that uses the archive."""
    register_peak_notice(app, app[NOTIFICATIONS], repository, lock, save_state)

    async def archive_lifecycle(_app):
        """Flush background revocations and close last, after planning/source writers have drained."""

        async def flush_invalidations():
            """Bound idle work using the existing worker cadence. A failed flush never reinstates commands."""
            while True:
                async with lock:
                    if repository.pending_invalidation:
                        try:
                            await save_state()
                        except OSError:
                            logging.getLogger(__name__).error(
                                "Archive write failed. Commands remain revoked"
                            )
                await asyncio.sleep(FORECAST_WORKER_POLL_SECONDS)

        worker = asyncio.create_task(flush_invalidations())
        try:
            yield
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker
            try:
                async with lock:
                    if repository.pending_invalidation:
                        await save_state()
            finally:
                await asyncio.to_thread(repository.close)

    app.cleanup_ctx.append(archive_lifecycle)


async def _publish_daily_prices(service, daily_prices, price_timezone, savings_mutation_lock):
    """Publish price-day evidence only for complete installation settings."""
    timezone = price_timezone()
    if timezone and service.market_area and not getattr(service, "configuration_issue", None):
        async with savings_mutation_lock:
            daily_now = datetime.now(UTC)
            cancellation = await complete_write(
                daily_prices.update,
                service.daily_timeline(daily_now),
                service.market_area,
                timezone,
                daily_now,
            )
            if cancellation is not None:
                raise cancellation


def _register_price_worker(
    app, *, factory, engine, install, refresh_requested, live, lock, update_daily
):
    """Own scheduled price refresh, wakeups and worker cleanup for the optional service."""
    if factory is None:
        return

    async def price_lifecycle(_app):
        """Install the price service for the same lifetime as its background worker."""
        async with factory(engine) as prices:
            install(prices)
            price_logger = BackgroundLog(_LOGGER, "Market price refresh")

            readiness_pending = False

            async def refresh_once():
                """Refresh current prices, then reconcile live and retained daily evidence."""
                nonlocal readiness_pending
                readiness_pending = readiness_pending or refresh_requested.is_set()
                refresh_requested.clear()
                now = datetime.now(UTC)
                prices_changed = await prices.refresh(now)
                readiness_pending = readiness_pending or prices_changed
                if live and readiness_pending:
                    async with lock:
                        await live.refresh_async()
                    readiness_pending = False
                await update_daily(prices)
                if price_logger.failure_key is not None:
                    price_logger.success("Price refresh processing is running again.")

            async def update_prices():
                """Check due source requests without blocking HTTP. Diagnose unexpected failures."""
                while True:
                    try:
                        await refresh_once()
                    except Exception:
                        price_logger.exception(
                            "Previously accepted prices keep their original expiry. Check source and storage status.",
                            retry_seconds=PRICE_SCHEDULE_POLL_SECONDS,
                        )
                    # A scheduled poll and an explicit wake-up both start another refresh.
                    with suppress(TimeoutError):
                        await asyncio.wait_for(
                            refresh_requested.wait(), PRICE_SCHEDULE_POLL_SECONDS
                        )

            task = asyncio.create_task(update_prices())
            try:
                yield
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    app.cleanup_ctx.append(price_lifecycle)


@dataclass(frozen=True)
class _ActivityWiring:
    """Installation components needed to attach activity and planning performance."""

    app: object
    engine: object
    planner: object
    notification_center: object
    timezone: object


def _register_planning_activity(wiring):
    """Attach activity and planning performance to the same installation calendar."""
    from .activities.api import register as register_activities
    from .optimization.performance import register as register_performance

    events = register_activities(
        wiring.app, wiring.engine, wiring.notification_center, wiring.timezone
    )
    wiring.planner.events = events
    wiring.planner.record_calculation = register_performance(
        wiring.app, SqlDocuments(wiring.engine, "planning"), wiring.timezone
    )
    return events


def _create_http_application(token, repository, lock, save_state):
    """Compose request authentication, revocation durability and timing in order."""
    from .home_assistant.plan_status_watch import WATCH_PATH
    from .home_assistant.routes import TARIFF_TEST_WATCH_PATH
    from .runtime.diagnostics.http import phase, timed_lock
    from .runtime.diagnostics.http import register as register_request_timing

    @web.middleware
    async def authentication(request, handler):
        """Require the installation Bearer token or browser session before API handlers."""
        from .ingress import prefix

        if request.path == MCP_PATH:
            return await handler(request)
        if request.path in {"/setup/sign-in", "/setup/sign-out"}:
            return await handler(request)
        if request.method in ("GET", "HEAD") and (
            is_public(request) or request.path == "/setup/session"
        ):
            return await handler(request)
        if prefix(request):
            return await handler(request)
        bearer_valid = hmac.compare_digest(
            request.headers.get("Authorization", "").encode("utf-8", "replace"),
            f"Bearer {token}".encode(),
        )
        session_revocations = request.app[SESSION_REVOCATIONS]
        if bearer_valid:
            changes = request.app[BROWSER_SESSION_CHANGES]
            login = browser_session_requested(request)
            generation = changes.generation
            response = await handler(request)
            if login:
                await set_session_cookie(
                    response,
                    request,
                    token,
                    revoked=session_revocations,
                    changes=changes,
                    generation=generation,
                )
            else:
                renew_session_cookie(response, request, token, revoked=session_revocations)
            return response
        if not has_session_cookie(request, token, revoked=session_revocations):
            raise web.HTTPUnauthorized()
        expected_host = request.headers.get("X-OEP-Original-Host") or request.host
        if not same_origin_write(request, expected_host):
            raise web.HTTPForbidden(text="Cross-site request rejected.")
        response = await handler(request)
        renew_session_cookie(response, request, token, revoked=session_revocations)
        return response

    @web.middleware
    async def persist_invalidations(request, handler):
        """Drain hard revocations for protected responses without blocking public navigation.

        Public pages, assets and bounded session metadata contain no commands or
        authenticated state. Their reads must not wait behind archive writes.
        Readiness, HA status and binding reads expose no command content. The status uses
        fail-closed committed authority even while the background flush is blocked.
        Other protected responses retain the durability barrier on handler failure.
        """
        if (
            request.path in {"/setup/sign-in", "/setup/sign-out"}
            or is_public(request)
            or (
                request.method in {"GET", "HEAD"}
                and request.path
                in {
                    "/setup/session",
                    "/v1/readiness",
                    "/v1/planning-readiness",
                    "/v1/ha/plan-status",
                    "/v1/ha/measurement-config",
                    WATCH_PATH,
                    TARIFF_TEST_WATCH_PATH,
                }
            )
        ):
            return await handler(request)
        try:
            return await handler(request)
        finally:
            if not request.get(NO_COMMANDS) and repository.pending_invalidation:
                async with timed_lock(request, "revocation_wait", lock):
                    if repository.pending_invalidation:
                        try:
                            with phase(request, "revocation_save"):
                                await save_state()
                        except OSError:
                            raise web.HTTPServiceUnavailable(
                                text="Plan archive unavailable. Commands revoked"
                            ) from None

    app = web.Application(
        middlewares=[authentication, persist_invalidations],
        client_max_size=DEFAULT_REQUEST_LIMIT_KIB * BYTES_PER_KIB,
    )
    register_request_timing(app)
    app[_ADMIN_TOKEN] = token
    app[SESSION_REVOCATIONS] = {}
    app[BROWSER_SESSION_CHANGES] = BrowserSessionChanges()
    return app


def _register_runtime_status(app, notification_center, ha_lifecycle, source):
    """Register runtime diagnostics and loaded-build compatibility notices."""
    from .build_info import register as register_build_info

    register_notifications(app, notification_center)
    register_build_info(app)
    ha_lifecycle.register(app, mark_command_free)
    if source == "home_assistant":
        from .build_info import BUILD_STATUS
        from .runtime.diagnostics.version_notifications import version_notifications

        def version_notices():
            """Borrow only the loaded-build owner's private current compatibility evidence."""
            status = app[BUILD_STATUS]()
            return version_notifications(
                status["blocking_mismatch"], available=status["status"] != "unavailable"
            )

        notification_center.register("versions", version_notices)


async def _tick_appliances(appliances, lock, repository):
    """Expire appliance execution attempts under the durable writer's lock."""
    while True:
        await asyncio.sleep(APPLIANCE_LIFECYCLE_TICK_SECONDS)
        if not appliances.state["tasks"]:
            continue
        try:
            async with lock:
                cancellation = await complete_write(
                    appliances.tick,
                    datetime.now(UTC),
                    repository.state["enabled"],
                    repository.state["plan"],
                )
                if cancellation is not None:
                    raise cancellation
        except OSError:
            _LOGGER.exception("Appliance execution state could not be updated")


async def _attach_reference_forecast(
    document, *, installation, solar, demand, setup, thermal, ev, contracts
):
    """Record the optional comparison and its input evidence for a complete installation."""
    if not (installation.current and solar.configuration and demand.configuration):
        return

    from dataclasses import asdict

    from .savings.flexible import REFERENCE_POLICY
    from .savings.forecast import comparison

    document["reference_policy"] = REFERENCE_POLICY
    document["comparison_bindings"] = {
        "terms": [asdict(energy_term) for energy_term in demand.configuration.terms],
        "solar": [asdict(source_item) for source_item in solar.configuration.sources],
        "batteries": [asdict(battery) for battery in installation.current.batteries],
        **((setup or {}).get("suggestions", {}).get("settlement", {})),
    }
    try:
        document["reference_forecast"] = await asyncio.to_thread(comparison, document)
    # Optional reference defects cannot block publication. The helper logs a value-free stack.
    except Exception as error:  # noqa: BLE001
        document["reference_forecast_issue"] = request_error_message(
            error,
            logger=_LOGGER,
            operation="Reference forecast",
            safe_messages=REFERENCE_FORECAST_MESSAGES,
            fallback=REFERENCE_FORECAST_UNAVAILABLE,
        )
    from .home_assistant.names import comparison_name_records

    names, generated_names = comparison_name_records(
        setup,
        thermal.state,
        ev.state,
        installation.current,
        solar.configuration,
        demand.consumers.selected,
    )
    document["comparison_names"] = names
    document["comparison_generated_names"] = generated_names
    document["currency"] = contracts.current.currency if contracts.current else None
    document["market_area"] = contracts.current.market_area if contracts.current else None


async def _publish_candidate(
    document,
    *,
    lock,
    live,
    planner,
    repository,
    installation,
    solar,
    demand,
    setup_catalogue,
    thermal,
    ev,
    contracts,
    appliances,
    save_state,
):
    """Recheck current live inputs under the state lock before saving a complete candidate.

    Restore the previous in-memory pointer if persistence fails. No other state
    mutation may run while the threaded save owns this lock.
    """
    async with lock:
        if live:
            await live.refresh_async(price_cutoff=planner.active.price_cutoff)
            error = planner.publication_error(document, datetime.now(UTC), live.current_snapshot)
            if error is not None:
                live.replan_requested = True
                raise error
        previous = repository.state["plan"]
        await _attach_reference_forecast(
            document,
            installation=installation,
            solar=solar,
            demand=demand,
            setup=setup_catalogue.value,
            thermal=thermal,
            ev=ev,
            contracts=contracts,
        )
        from .forecast_quality.api import ForecastQualitySources, capture_sources

        capture_sources(
            document,
            ForecastQualitySources(demand=demand, solar=solar, catalogue=setup_catalogue),
            ev,
            thermal,
        )
        repository.state["plan"] = document
        try:
            cancellation = await complete_write(appliances.accept_plan, document)
            notice = next_peak_notice(
                repository.state.get("monthly_peak_notice"),
                repository.state.get("monthly_peak_seen", ()),
                document,
            )
            if notice is not None:
                repository.state["monthly_peak_notice"] = notice
            await save_state()
            if live is not None:
                live.command_offer_withheld = False
            if cancellation is not None:
                raise cancellation
        except Exception:
            repository.state["plan"] = previous
            raise


def _register_sensor_outages(app, ingress, solar, ev, thermal, get_setup_catalogue, ha_lifecycle):
    """Register observations and durable notifications at their shared admission boundary."""
    from .home_assistant.observations import MAX_OBSERVATION_AGE_SECONDS
    from .runtime.diagnostics.measurement_outages import (
        blocking_groups,
        configured_availability_sources,
        configured_measurement_groups,
        measurement_groups,
        register_outages,
    )

    live = ingress.live

    def reports_current():
        """Prefer the HA connection warning over active sensor symptoms when reports stop."""
        report = live.report
        return (
            report is not None
            and ha_lifecycle.notice() is None
            and (live.clock() - report.captured_at).total_seconds() < MAX_OBSERVATION_AGE_SECONDS
        )

    submit = register_outages(
        app,
        app[NOTIFICATIONS],
        SqlDocuments(ingress.repository.engine, "planning"),
        reports_current=reports_current,
    )

    def record_outages(report, health):
        """Keep outage tracking separate from planner admission and command safety."""
        if live.configuration.revision != report.config_revision:
            return
        island_mode = (live.grid_mode_status() or {}).get("confirmed") is True
        catalogue = get_setup_catalogue().value
        extra = configured_availability_sources(
            ingress.installation.current,
            solar.configuration,
            ingress.demand,
            catalogue,
            ev.state,
            thermal.state,
        )
        groups = measurement_groups(
            live.configuration, report, extra, health, island_mode=island_mode
        )
        catalogue_sources = None
        if catalogue is not None:
            explicit = configured_availability_sources(
                ingress.installation.current,
                solar.configuration,
                ingress.demand,
                None,
                ev.state,
                thermal.state,
            )
            catalogue_sources = {
                group: set(entities) - set(explicit.get(group, ()))
                for group, entities in extra.items()
            }
        submit(
            groups,
            report.captured_at,
            configured=configured_measurement_groups(live.configuration, extra),
            blocking=blocking_groups(live.configuration, report, island_mode),
            suppress_active=ha_lifecycle.notice() is not None,
            defer_confirmation=ha_lifecycle.sensor_grace_active(),
            catalogue_sources=catalogue_sources,
        )

    replace(ingress, record_outages=record_outages).register(app)


def _register_planning_endpoints(
    app,
    *,
    source,
    repository,
    planner,
    live,
    lock,
    capture,
    appliances,
    installation,
    demand,
    persist_then_install,
    snapshot,
    get_snapshot_handler,
    publish_plan_status,
    save_state,
    plan_watch,
    solar,
    get_setup_catalogue,
    installation_basis,
    synthetic_batteries,
    ev,
    thermal,
    ha_lifecycle,
):
    """Expose planning and HA command endpoints alongside their runtime lifecycle."""
    from .home_assistant.plan_status_watch import WATCH_PATH

    async def ha_requests(request):
        """Serve HA setup and data requests separately from command transfers."""
        return await get_snapshot_handler()(request, ha_requests=True)

    async def readiness(_request):
        """Read startup readiness for the container without projecting a plan or history."""
        return web.json_response(
            {
                "source": source,
                "planning_status": planner.status,
                "plan_available": repository.committed_control_state()["plan"] is not None,
            },
            headers={"Cache-Control": "no-store"},
        )

    async def replan(request):
        """Request a fresh live round or validate explicitly synthetic state overrides."""
        if live:
            async with lock:
                await live.refresh_async(force=True)
            return await snapshot(request)
        try:
            body = await request.json()
            if not isinstance(body, dict) or set(body) - {"initial_kwh", "first_load_kwh"}:
                raise ValueError("Only the synthetic initial state can be changed")
            initial = body.get("initial_kwh", 0)
            if type(initial) not in (int, float):
                raise ValueError("Invalid synthetic SoC")
            load = body.get("first_load_kwh", 0)
            if type(load) not in (int, float):
                raise ValueError("Invalid synthetic household input")
            snapshot_input = capture(initial_kwh=initial, first_load_kwh=load)
        except (ValueError, TypeError):
            raise web.HTTPBadRequest(text="Invalid synthetic input") from None
        async with lock:
            planner.submit(snapshot_input)
        return await snapshot(request)

    lifecycle = PlanningLifecycle(
        planner=planner,
        live=live,
        capture=capture,
        lock=lock,
        repository=repository,
        publish_status=publish_plan_status,
        save_state=save_state,
        tick_appliances=partial(_tick_appliances, appliances, lock, repository),
    )
    app.on_startup.append(lifecycle.startup)
    app.cleanup_ctx.append(lifecycle.cleanup)
    register_connection_check(app, repository, live)
    app.router.add_get("/v1/planning-readiness", lifecycle.display_readiness)
    app.router.add_post("/v1/replan", replan)

    if live:
        ingress = ObservationIngress(
            live=live,
            installation=installation,
            repository=repository,
            demand=demand,
            lock=lock,
            persist=persist_then_install,
            snapshot=snapshot,
            record_calibration=_record_calibration_observation,
        )
        _register_sensor_outages(
            app, ingress, solar, ev, thermal, get_setup_catalogue, ha_lifecycle
        )
    _register_plan_archive(app, repository)

    app.router.add_get("/v1/snapshot", snapshot)
    app.router.add_get("/v1/readiness", readiness)

    from .home_assistant import plan_api

    app.router.add_put("/v1/enabled", lifecycle.enabled)
    plan_api.register_acknowledgement(app, repository, live, lock)
    app.router.add_get("/v1/ha/requests", ha_requests)

    def command_context():
        """Describe the actual device permissions used to validate a new command plan."""
        devices = device_catalogue(
            installation,
            solar,
            get_setup_catalogue(),
            installation_basis,
            synthetic_batteries,
            live,
        )
        return {
            "devices": [
                {
                    name: device[name]
                    for name in ("id", "kind", "configured", "can_curtail", "can_follow_grid")
                    if name in device
                }
                for device in devices
            ],
            "ev_points": [
                {"id": point["id"], "control": point["control"]} for point in ev.state["points"]
            ],
        }

    plan_api.register_status(app, repository, planner, live)
    app.router.add_get(
        "/v1/ha/plan", plan_api.plan_handler(repository, live, lock, command_context)
    )

    _register_plan_watcher(app, WATCH_PATH, plan_watch, publish_plan_status)


def _register_plan_watcher(app, path, plan_watch, publish_plan_status):
    """Refresh expiry before waiting for advisory changes and close all watchers on shutdown."""

    async def watch_plan_status(request):
        """Return the refreshed command authority through the existing watch channel."""
        publish_plan_status()
        return await plan_watch.response(request)

    app.router.add_get(path, watch_plan_status)
    app.on_shutdown.append(plan_watch.shutdown)


def _bind_live_strategy(live, strategy):
    """Expose the active strategy values to live planning composition."""
    if live:
        live.requested_strategy = lambda: strategy.current
        live.financial_tolerance = lambda: strategy.financial_tolerance
        live.solver_budget = lambda: strategy.solver_budget_override
        live.strategy_issue = lambda: strategy.issue


def _configured_source_states(live, ev, thermal):
    """Return configured source identifiers for the setup API request."""
    return configured_sources(live.configuration if live else None, ev.state, thermal.state)


def _register_configuration_endpoints(
    app,
    *,
    installation,
    demand,
    solar,
    lock,
    live,
    persist_then_install,
    installation_basis,
    setup_catalogue,
    contracts,
    appliances,
    ev,
    thermal,
    repository,
    strategy,
    snapshot,
    live_weather_factory,
    weather_store,
    oldest_demand_history,
):
    """Wire setup, device settings and the installation-owned input APIs."""
    register_initial_preparation(
        app, app[NOTIFICATIONS], repository, live, demand, solar, appliances, lock
    )
    setup_catalogue = register_setup(
        SetupApiRequest(
            app,
            installation,
            demand,
            solar,
            lock,
            live,
            persist_then_install,
            required=installation_basis,
            catalogue=setup_catalogue,
            contracts=contracts,
            appliances=appliances,
            source_entities=lambda: _configured_source_states(live, ev, thermal),
        )
    )
    register_session(app, setup_catalogue, app[_ADMIN_TOKEN])
    register_assets(app, installation, demand, solar)
    from .demand.consumer_api import register as register_consumers

    lock.bind_settings(appliances, demand, ev, thermal)
    register_consumers(app, demand, lock, ev, thermal, mark_command_free=mark_command_free)

    register_appliances(
        app, appliances, repository, live, lock, ev, thermal, mark_command_free=mark_command_free
    )

    register_ev(app, ev, setup_catalogue, repository, live, lock, thermal, demand)

    register_thermal(ThermalApiRequest(app, thermal, setup_catalogue, repository, live, lock))
    _bind_live_strategy(live, strategy)
    register_strategy(
        app,
        strategy,
        lock,
        persist_then_install if live is not None else None,
        currency=lambda: contracts.current.currency if contracts.current else None,
    )

    _register_weather_inputs(
        app,
        live,
        lock,
        _WeatherForecastInputs(
            factory=live_weather_factory,
            store=weather_store,
            demand=demand,
            solar=solar,
            oldest_demand_history=oldest_demand_history,
        ),
    )
    _register_installation_and_solar(
        InstallationApiRequest(
            app, installation, solar, live, lock, persist_then_install, snapshot, setup_catalogue
        )
    )
    return setup_catalogue


def _register_installation_and_solar(request):
    """Share the installation topology with both configuration routes."""
    register_solar(
        SolarApi(
            request.app,
            request.solar,
            request.live,
            request.lock,
            request.persist,
            request.snapshot,
            request.membership,
            connection=lambda: request.store.current,
        )
    )
    register_installation(request)


def _open_app_repository(
    directory, *, token, source, database_engine, database_url, migrate_database
):
    """Validate the app's input mode and open the requested storage backend."""
    if not token or len(token) < MIN_API_TOKEN_LENGTH:
        raise ValueError("A local API token of at least 24 characters is required")
    if source not in ("synthetic", "home_assistant"):
        raise ValueError("Select an explicit supported input mode")
    return SqlPlanRepository(
        directory,
        engine=database_engine,
        database_url=os.environ.get("OEP_DATABASE_URL")
        if database_url is DATABASE_URL_UNSET
        else database_url,
        migrate_database=migrate_database or os.environ.get("OEP_MIGRATE_DATABASE") == "1",
    )


def _input_basis(basis_source, installation, demand, solar):
    """Default to installation-owned planning inputs while preserving injected adapters."""
    if basis_source is not None:
        return basis_source
    return InstallationBasisSource(installation, demand, solar)


def _synthetic_battery_catalogue(source, capture):
    """Keep fixture devices available after their planning inputs become invalid."""
    return capture().problem.batteries if source == "synthetic" else ()


def _island_start_entities(ev, thermal):
    """Collect explicit permissions from the three appliance settings owners."""
    allowed = ev.appliances.island_start_entities()
    allowed.update(
        point["energy_entity"]
        for point in ev.state["points"]
        if point.get("allow_island_start") is True and point["control"] != "read_only"
    )
    allowed.update(
        row["energy_entity"]
        for row in thermal.state["stores"]
        if row.get("allow_island_start") is True and row["enabled"]
    )
    allowed.update(
        source["energy_entity"]
        for application in thermal.state.get("applications", ())
        if application.get("allow_island_start") is True
        for source in application["sources"]
        if source["allow_scheduling"]
    )
    return tuple(sorted(allowed))


def _restore_app_live_inputs(
    source,
    *,
    planner,
    repository,
    basis_source,
    ev,
    thermal,
    demand,
    installation,
    get_appliance_context,
    publish_plan_status,
):
    """Restore live configuration while leaving command authority suspended until fresh reports."""
    from .home_assistant.plan_api import command_mode

    if source != "home_assistant":
        return None
    # Recovery always needs fresh reports. Retained plans are history, not commands.
    repository.state["plan"] = None
    repository.save()
    live = LiveInputs(planner, repository, basis_source, ev=ev)
    live.estimate_round_duration = planner.estimate_round_duration
    live.command_authority_changed = publish_plan_status
    live.island_start_entities = lambda: _island_start_entities(ev, thermal)
    live.prepare_snapshot = lambda snapshot, now: _prepare_live_appliances(
        _LiveAppliancePreparation(
            snapshot=snapshot,
            now=now,
            thermal=thermal,
            ev=ev,
            demand=demand,
            context=get_appliance_context(),
            current_plan=command_mode(repository, live)[2],
        )
    )
    _restore_live_configuration(live, installation, repository)
    return live


@dataclass(frozen=True, kw_only=True)
class _LiveAppliancePreparation:
    """Inputs frozen while preparing EV and household evidence for a live round."""

    snapshot: object
    now: object
    thermal: object
    ev: object
    demand: object
    context: object
    current_plan: dict | None = None


def _prepare_live_appliances(preparation):
    """Freeze paired ERE evidence with the same prepared EV and household forecast."""
    catalogue, contract = preparation.context
    prepared = preparation.thermal.prepare(
        preparation.snapshot,
        preparation.demand,
        preparation.now,
        (catalogue or {}).get("timezone", "UTC"),
        current_plan=preparation.current_plan,
    )
    if not prepared.problem.ev_work or not contract or contract.currency != "EUR":
        return prepared
    evidence = meter_evidence(
        preparation.ev.state["points"],
        catalogue,
        preparation.demand,
        preparation.ev.consumers,
    )
    if evidence is None or not any(
        work.point_id in evidence.point_ids for work in prepared.problem.ev_work
    ):
        return prepared
    return replace(
        prepared, problem=replace(prepared.problem, ere_credits=evidence.project(prepared.problem))
    )


def _register_ingress(app, ingress_peer, solve_capture):
    """Attach the trusted peer and register the browser's administrator capture route."""
    from .frontend.solver_capture import register as register_solver_capture
    from .ingress import INGRESS_PEER, administrator

    if ingress_peer:
        app[INGRESS_PEER] = ingress_peer
    register_solver_capture(
        app, solve_capture, administrator=administrator, mark_command_free=mark_command_free
    )


def _authorized_recorder_peer(request):
    """Use the confirmed pairing to authorize the optional Recorder evidence."""
    from .home_assistant.routes import PEER_AUTHORIZATION
    from .pairing import PAIRING_KEY

    pairing = request.app.get(PAIRING_KEY)
    return bool(pairing and pairing.authorized(request.headers.get(PEER_AUTHORIZATION, "")))


def _register_local_pairing(app, *, directory, token, instance_id, discovery_options):
    """Expose local pairing and enable discovery when the caller supplied options."""
    from .home_assistant.routes import RECORDER_PEER_AUTH
    from .pairing import Pairing, register_pairing

    app[RECORDER_PEER_AUTH] = _authorized_recorder_peer
    pairing = Pairing(directory, instance_id)
    register_pairing(app, pairing)
    if discovery_options is not None:
        from .discovery import advertise

        advertise(app, pairing, directory, token, **discovery_options)


def _register_financial_and_forecast_apis(
    app,
    *,
    repository,
    contracts,
    bonus_counters,
    installation,
    solar,
    demand,
    lock,
    setup_catalogue,
    live,
    savings_mutation_lock,
    strategy,
    installation_basis,
    satellite_factory,
    weather_documents,
):
    """Wire savings and the forecast APIs that share its retained planning evidence."""
    from .installation.api.battery_simulation import register as register_battery_simulation
    from .savings.api import register as register_savings

    register_battery_simulation(
        app, repository, setup_catalogue, mark_command_free=mark_command_free
    )

    settlement_request, cached_settlement_request, savings_runtime = register_savings(
        app,
        repository,
        contracts,
        bonus_counters,
        installation,
        solar,
        demand,
        lock,
        setup_catalogue,
        lambda: live.report.location if live and live.report else None,
        mutation_lock=savings_mutation_lock,
    )
    from .forecast_selection.api import ForecastModelSources
    from .forecast_selection.api import register as register_model_selection
    from .forecast_selection.runtime import ModelSelection
    from .forecast_selection.storage import SelectionStore

    selection = ModelSelection(
        SelectionStore(SqlDocuments(repository.engine, "planning")),
        repository,
        savings_runtime.store,
        contracts,
        bonus_counters,
    )
    refresh_preferences = register_model_selection(
        app,
        selection,
        ForecastModelSources(
            installation=installation, demand=demand, solar=solar, strategy=strategy
        ),
        lock,
        enabled=live is not None and installation_basis,
    )
    from .forecast_quality.api import ForecastQualitySources
    from .forecast_quality.api import register as register_forecast_quality

    forecast_history_request = register_forecast_quality(
        app,
        repository,
        ForecastQualitySources(demand=demand, solar=solar, catalogue=setup_catalogue),
        lock,
        satellite_factory,
        weather_documents=weather_documents,
        installation=installation,
    )
    return (
        (settlement_request, cached_settlement_request),
        savings_runtime,
        refresh_preferences,
        forecast_history_request,
    )


def _notification_planning_status(repository, live, planner):
    """Share immutable coordinator evidence with notification providers, never its mutation methods."""
    from .home_assistant.plan_api import command_mode

    _, _, active_plan = command_mode(repository, live)
    return PlanningStatus(
        planner.status,
        planner.reason,
        planner.blocked_since,
        planner.block_reason,
        has_published=planner.published is not None,
        block_text=planner.block_text,
        interval_misses=planner.interval_misses,
        has_active_plan=active_plan is not None,
        ev_fallback_active=bool(active_plan and active_plan.get("ev_control_deferred")),
        ev_fallback_reason=active_plan.get("ev_fallback_reason") if active_plan else None,
    )


def _planning_notices(planning_status, ha_lifecycle, notification_center):
    """Prefer confirmed HA lifecycle evidence over measurement symptoms during shutdown."""
    from .home_assistant.notifications import MEASUREMENT_CAUSES

    state = planning_status()
    notice = ha_lifecycle.notice()
    if notice and state.status != "calculating" and state.cause in MEASUREMENT_CAUSES:
        return (notice,)
    notices = planning_notifications(state, notification_center.explain)
    if notice:
        return (*(notices or ()), notice)
    return notices


def _oldest_demand_history(demand):
    """Keep observed weather available for full daily fits after releasing old meter rows."""
    if demand.history_import.binding_documents is not None and demand.configuration is not None:
        household = (
            demand.history_import.available_from(entity) for entity in demand.configuration.entities
        )
        consumers = (
            demand.consumers.history_import.available_from(item["entity_id"])
            for item in demand.consumers.selected
        )
        return min(
            (start for start in (*household, *consumers) if start is not None),
            default=None,
        )
    return min(
        (
            history.hours[0].start
            for history in (
                *demand.histories.values(),
                *demand.consumers.histories.values(),
            )
            if history.hours
        ),
        default=None,
    )


def _configuration_writer(live, contract_basis, price_refresh_requested):
    """Bind durable input activation to the app's write and refresh owners."""
    return InputActivation(
        write=lambda save, candidate: complete_write(save, candidate),
        wake_prices=price_refresh_requested.set,
        live=live,
        contract_basis=contract_basis,
        logger=_LOGGER,
    ).persist_then_install


def _planning_service(directory, source, repository, solver):
    """Build the planning service and its shared one-shot capture store."""
    from .optimization.adapters.process.worker import ProcessSolver
    from .planning import PlanningService
    from .runtime.diagnostics.solver_replay import LocalSolveCapture

    solve_capture = LocalSolveCapture(directory)

    def published_plan():
        """Read the repository pointer after publication has committed."""
        return repository.state["plan"]

    service = PlanningService(
        solver or ProcessSolver(solve_capture=solve_capture),
        published_plan=published_plan if solver is None and source == "home_assistant" else None,
    )
    return service, solve_capture


def _forecast_runtimes(repository, source, demand_scorer):
    """Build both learning owners with the history mode of the actual input source."""
    live_history = source == "home_assistant"
    demand = DemandRuntime(
        DemandStore(SqlDocuments(repository.engine, "demand")),
        scorer=demand_scorer,
        plans=repository,
        live_history=live_history,
    )
    solar = SolarRuntime(
        SolarStore(SqlDocuments(repository.engine, "solar")), live_history=live_history
    )
    weather_store = SeriesArchive(SqlDocuments(repository.engine, "weather"))
    solar.weather_archive = weather_store
    return demand, solar, weather_store


def _installation_and_ev(engine, consumers, appliances):
    """Create the installation store and give EV planning its live connection definition."""
    from open_energy_planner.appliances.ev.service import EVService

    installation = InstallationStore(SqlDocuments(engine, "installation"))
    ev = EVService(
        SqlDocuments(engine, "planning"),
        consumers,
        appliances,
        connection=lambda: installation.current,
    )
    return installation, ev


def _device_runtimes(engine, consumers):
    """Build the appliance, installation, EV and thermal services from shared storage."""
    from open_energy_planner.appliances.cycles.service import ApplianceService
    from open_energy_planner.appliances.thermal.service import ThermalService

    appliances = ApplianceService(SqlDocuments(engine, "planning"), consumers)
    installation, ev = _installation_and_ev(engine, consumers, appliances)
    thermal = ThermalService(SqlDocuments(engine, "planning"), consumers, appliances, ev)
    return appliances, installation, ev, thermal


def _explain_planning_input(live, setup_catalogue, reason):
    """Keep source-specific guidance in planning notices and transition logs."""
    from .appliances.cycles.notifications import explain_problem as explain_appliance_problem
    from .appliances.ev.notifications import explain_problem as explain_ev_problem
    from .home_assistant.notifications import explain_live_problem as explain_measurements

    return (
        explain_appliance_problem(reason)
        or explain_ev_problem(reason)
        or explain_measurements(live, reason, setup_catalogue.value)
    )


class _ApplicationSetup:
    """Assemble one application's services and bind its runtime callbacks."""

    def __init__(self, repository, source, basis_source, demand_scorer):
        """Open the shared stores and construct the app-owned runtime services."""
        self.repository = repository
        self.source = source
        engine = repository.engine
        self.contracts = ContractStore(SqlDocuments(engine, "contracts"))
        self.bonus_counters = CounterStore(SqlDocuments(engine, "bonus-counters"))
        self.demand, self.solar, self.weather_store = _forecast_runtimes(
            repository, source, demand_scorer
        )
        self.appliances, self.installation, self.ev, self.thermal = _device_runtimes(
            engine, self.demand.consumers
        )
        self.strategy = StrategyStore(SqlDocuments(engine, "planning"))
        self.installation_basis = basis_source is None
        self.basis_source = _input_basis(basis_source, self.installation, self.demand, self.solar)
        self.lock = ApplicationStateLock()
        self.setup_catalogue = HACatalogue()
        self.savings_mutation_lock = asyncio.Lock()
        self.notification_center = NotificationCenter()
        self.ha_lifecycle = HomeAssistantLifecycle()
        self.live = None
        self.prices = None

    def restore_planning(self, directory, solver):
        """Restore retained inputs after wiring the coordinator and command publisher."""
        from .home_assistant.plan_status_watch import PlanStatusWatch
        from .planning import PlanningCoordinator
        from .synthetic import capture

        self.capture = capture
        self.plan_watch = PlanStatusWatch()
        self.synthetic_batteries = _synthetic_battery_catalogue(self.source, capture)
        _discard_incompatible_active_plan(self.repository)
        service, self.solve_capture = _planning_service(
            directory, self.source, self.repository, solver
        )
        self.planner = PlanningCoordinator(
            service, self.publish, explain=self.notification_center.explain
        )
        self.notification_center.register(
            "planning",
            partial(
                _planning_notices, self.planning_status, self.ha_lifecycle, self.notification_center
            ),
            explain=self.explain_planning_input,
            fallback=True,
        )
        self.live = _restore_app_live_inputs(
            self.source,
            planner=self.planner,
            repository=self.repository,
            basis_source=self.basis_source,
            ev=self.ev,
            thermal=self.thermal,
            demand=self.demand,
            installation=self.installation,
            get_appliance_context=lambda: (self.setup_catalogue.value, self.contracts.current),
            publish_plan_status=self.publish_plan_status,
        )

    def explain_planning_input(self, reason, _detail=None):
        """Share source guidance with the notification registry and transition logs."""
        return _explain_planning_input(self.live, self.setup_catalogue, reason)

    def planning_status(self):
        """Project the current coordinator state without exposing mutation methods."""
        return _notification_planning_status(self.repository, self.live, self.planner)

    def publish_plan_status(self):
        """Signal command authority changes or new diagnostics when commands are absent."""
        from .home_assistant.plan_api import command_mode, retain_local_commands

        state, revision, plan = command_mode(self.repository, self.live)
        self.plan_watch.publish(
            (
                state["enabled"],
                state["command_suspended"],
                revision,
                bool(self.live and self.live.configuration),
                plan["plan_id"] if plan else None,
                retain_local_commands(state, revision, plan),
                None if plan else (self.planner.status, self.planner.reason),
            )
        )

    async def publish(self, document):
        """Publish a candidate against the current app state."""
        await _publish_candidate(
            document,
            lock=self.lock,
            live=self.live,
            planner=self.planner,
            repository=self.repository,
            installation=self.installation,
            solar=self.solar,
            demand=self.demand,
            setup_catalogue=self.setup_catalogue,
            thermal=self.thermal,
            ev=self.ev,
            contracts=self.contracts,
            appliances=self.appliances,
            save_state=self.save_state,
        )

    async def save_state(self):
        """Finish persistence under the caller-held lock before propagating cancellation."""
        try:
            cancellation = await complete_write(self.repository.save)
        finally:
            self.publish_plan_status()
        if cancellation is not None:
            raise cancellation

    def installation_timezone(self):
        """Use the installation calendar, allowing UTC only in synthetic mode."""
        return (self.setup_catalogue.value or {}).get("timezone") or (
            "UTC" if self.source == "synthetic" else None
        )

    def add_http_runtime(self, directory, token, ingress_peer, mcp_host_port):
        """Create the local application and register lifecycle, access and activity routes."""
        repository = self.repository
        app = self.app = _create_http_application(token, repository, self.lock, self.save_state)
        register_mcp(
            app,
            directory,
            PlanningTools(repository, self.planner, self.live, self.ev),
            mcp_host_port,
        )
        _register_runtime_status(app, self.notification_center, self.ha_lifecycle, self.source)
        _register_ingress(app, ingress_peer, self.solve_capture)
        _register_archive_lifecycle(app, repository, self.lock, self.save_state)
        self.events = _register_planning_activity(
            _ActivityWiring(
                app,
                repository.engine,
                self.planner,
                self.notification_center,
                self.installation_timezone,
            )
        )

    def current_prices(self):
        """Read the optional price service once it has started."""
        return self.prices

    def install_price_service(self, service):
        """Expose the pricing service and share savings mutation ordering."""
        self.prices = service
        service.persistence_lock = self.savings_mutation_lock
        service.events = self.events
        service.forecasts_for_planning = self.market_forecasts_for_planning

    def market_forecasts_for_planning(self):
        """Keep market forecasts in standby when the contract uses effective script rates."""
        current = self.contracts.current
        return bool(current and not current.tariff_script)

    def prepare_contract_api(self, price_factory):
        """Bind contract persistence to paired script work and the planning input basis."""
        from .ingress import administrator, prefix
        from .prices.adapters.home_assistant_tariffs import TariffScripts
        from .storage.api import register as register_storage

        register_storage(self.app, self.repository.engine, self.installation_timezone)
        self.price_refresh_requested = asyncio.Event()
        self.tariff_scripts = TariffScripts()
        contract_basis = ContractInputBinding(
            basis_source=self.basis_source,
            get_prices=self.current_prices,
            contracts=self.contracts,
            bonus_counters=self.bonus_counters,
            owns_market_prices=price_factory is not None,
            tariff_scripts=self.tariff_scripts,
        ).prepare(self.live, self.installation)
        self.persist_then_install = _configuration_writer(
            self.live, contract_basis, self.price_refresh_requested
        )
        self.contract_api = ContractAPI(
            self.app,
            self.contracts,
            self.bonus_counters,
            BonusHistory(),
            BonusBudgetPreview(),
            self.live,
            self.setup_catalogue,
            self.current_prices,
            self.lock,
            self.persist_then_install,
            self.snapshot,
            uuid4().hex,
            planning_status=self.planning_status,
            tariff_scripts=self.tariff_scripts if self.source == "home_assistant" else None,
            can_manage_tariff_script=lambda request: (
                prefix(request) is None or administrator(request)
            ),
        )

    def add_prices_and_demand(self, price_factory, weather_factory):
        """Register forecast inputs and the price worker that updates them."""
        self.oldest_demand_history = partial(_oldest_demand_history, self.demand)
        _DemandAppInputs(
            demand=self.demand,
            live=self.live,
            setup_catalogue=self.setup_catalogue,
            lock=self.lock,
            events=self.events,
            persist_then_install=self.persist_then_install,
            snapshot=self.snapshot,
            refresh_preferences=lambda: self.refresh_preferences(),
        ).register(
            self.app,
            self.weather_store.documents,
            WeatherPolling(
                factory=weather_factory,
                oldest_history=self.oldest_demand_history,
                poll_seconds=PRICE_SCHEDULE_POLL_SECONDS,
            ),
        )
        daily_prices = DailyPrices(SqlDocuments(self.repository.engine, "prices"))
        _register_price_worker(
            self.app,
            factory=price_factory,
            engine=self.repository.engine,
            install=self.install_price_service,
            refresh_requested=self.price_refresh_requested,
            live=self.live,
            lock=self.lock,
            update_daily=lambda service: _publish_daily_prices(
                service, daily_prices, self.installation_timezone, self.savings_mutation_lock
            ),
        )
        self.app[EFFECTIVE_PRICE_INPUTS] = self.tariff_scripts.accepted_prices
        register_prices(
            self.app,
            self.current_prices,
            self.contracts,
            self.live,
            self.lock,
            daily_prices,
            self.installation_timezone,
        )

    async def snapshot(self, request):
        """Dispatch once the snapshot's app-owned services have been registered."""
        if request.headers.get("X-OEP-View") == "commands":
            if request.method in {"GET", "HEAD"}:
                raise web.HTTPNotFound()
            return web.json_response(
                {"accepted": True, "instance_id": self.repository.state["instance_id"]}
            )
        return await self.snapshot_handler(request)

    def add_planning_and_configuration(self, live_weather_factory):
        """Expose planning commands, settings and installation setup."""
        _register_planning_endpoints(
            self.app,
            source=self.source,
            repository=self.repository,
            planner=self.planner,
            live=self.live,
            lock=self.lock,
            capture=self.capture,
            appliances=self.appliances,
            installation=self.installation,
            demand=self.demand,
            persist_then_install=self.persist_then_install,
            snapshot=self.snapshot,
            get_snapshot_handler=lambda: self.snapshot_handler,
            publish_plan_status=self.publish_plan_status,
            save_state=self.save_state,
            plan_watch=self.plan_watch,
            solar=self.solar,
            get_setup_catalogue=lambda: self.setup_catalogue,
            installation_basis=self.installation_basis,
            synthetic_batteries=self.synthetic_batteries,
            ev=self.ev,
            thermal=self.thermal,
            ha_lifecycle=self.ha_lifecycle,
        )
        self.setup_catalogue = _register_configuration_endpoints(
            self.app,
            installation=self.installation,
            demand=self.demand,
            solar=self.solar,
            lock=self.lock,
            live=self.live,
            persist_then_install=self.persist_then_install,
            installation_basis=self.installation_basis,
            setup_catalogue=self.setup_catalogue,
            contracts=self.contracts,
            appliances=self.appliances,
            ev=self.ev,
            thermal=self.thermal,
            repository=self.repository,
            strategy=self.strategy,
            snapshot=self.snapshot,
            live_weather_factory=live_weather_factory,
            weather_store=self.weather_store,
            oldest_demand_history=self.oldest_demand_history,
        )

    def add_financial_apis(self, satellite_factory):
        """Wire financial evidence, forecasts, and the shared observation snapshot."""
        (
            settlement_requests,
            savings_runtime,
            self.refresh_preferences,
            forecast_history_request,
        ) = _register_financial_and_forecast_apis(
            self.app,
            repository=self.repository,
            contracts=self.contracts,
            bonus_counters=self.bonus_counters,
            installation=self.installation,
            solar=self.solar,
            demand=self.demand,
            lock=self.lock,
            setup_catalogue=self.setup_catalogue,
            live=self.live,
            savings_mutation_lock=self.savings_mutation_lock,
            strategy=self.strategy,
            installation_basis=self.installation_basis,
            satellite_factory=satellite_factory,
            weather_documents=self.weather_store.documents,
        )
        self.snapshot_handler = create_snapshot_handler(
            lock=self.lock,
            now=lambda: datetime.now(UTC),
            source=self.source,
            repository=self.repository,
            settlement_requests=settlement_requests,
            savings_runtime=savings_runtime,
            live=self.live,
            current_prices=self.current_prices,
            contract_api=self.contract_api,
            bonus_counters=self.bonus_counters,
            forecast_history_request=forecast_history_request,
            demand=self.demand,
            appliances=self.appliances,
            ev=self.ev,
            solar=self.solar,
            thermal=self.thermal,
            installation=self.installation,
            installation_basis=self.installation_basis,
            setup_catalogue=self.setup_catalogue,
            synthetic_batteries=self.synthetic_batteries,
            planner=self.planner,
        )


def create_app(
    directory,
    token,
    *,
    solver=None,
    source="synthetic",
    basis_source=None,
    price_factory=None,
    weather_factory=None,
    live_weather_factory=None,
    satellite_factory=None,
    demand_scorer=None,
    discovery_options=None,
    ingress_peer=None,
    database_engine=None,
    database_url=DATABASE_URL_UNSET,
    migrate_database=False,
    mcp_host_port=None,
):
    """Create the authenticated local API for an explicit synthetic or HA input mode.

    The shared async lock serializes live refresh and repository mutation, including
    threaded publication saves. HA mode requires independent future-input providers.
    An omitted database URL uses the deployment environment. Explicit None selects
    local SQLite, including after a UI-managed return from an external backend.
    Physical control remains outside this application. A separate app-owned
    mutation lock orders price retention against financial publication without
    holding provider fetching or live control state.
    """
    repository = _open_app_repository(
        directory,
        token=token,
        source=source,
        database_engine=database_engine,
        database_url=database_url,
        migrate_database=migrate_database,
    )
    setup = _ApplicationSetup(repository, source, basis_source, demand_scorer)
    setup.restore_planning(directory, solver)
    setup.add_http_runtime(directory, token, ingress_peer, mcp_host_port)
    _register_local_pairing(
        setup.app,
        directory=directory,
        token=token,
        instance_id=repository.state["instance_id"],
        discovery_options=discovery_options,
    )
    setup.prepare_contract_api(price_factory)
    setup.add_prices_and_demand(price_factory, weather_factory)
    setup.add_planning_and_configuration(live_weather_factory)
    setup.add_financial_apis(satellite_factory)
    register_lifecycle(setup.app, RELEASE, source)
    return setup.app


def main():
    """Preserve the public module entrypoint while startup is owned by runtime."""
    from .runtime.entrypoint import main as start

    start()


if __name__ == "__main__":
    main()
