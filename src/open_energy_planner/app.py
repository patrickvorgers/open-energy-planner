"""Local authenticated app with explicitly separated synthetic and HA input modes."""

import asyncio
import hmac
import logging
import os
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from uuid import uuid4

from aiohttp import web

from open_energy_planner.appliances.ev.ere import meter_evidence
from open_energy_planner.contracts.api import ContractAPI
from open_energy_planner.contracts.bonus_history import BonusBudgetPreview, BonusHistory
from open_energy_planner.contracts.planning_basis import ContractBasisSource
from open_energy_planner.contracts.storage import ContractStore
from open_energy_planner.core.units import BYTES_PER_KIB
from open_energy_planner.home_assistant.observation_wire import (
    RepeatedGridMeter,
    parse_configuration,
    parse_report,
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

from .build_info import RELEASE
from .demand.api import register as register_demand
from .demand.runtime import DemandRuntime
from .demand.storage import DemandStore
from .forecast_selection.device_history import replay_weather_history_floor
from .frontend.assets import is_public
from .frontend.assets import register as register_assets
from .frontend.session import register as register_session
from .home_assistant.catalogue import HACatalogue
from .home_assistant.source_choices import configured_sources
from .installation.api import register as register_installation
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
from .notifications.api import register as register_notifications
from .notifications.collection import NotificationCenter
from .optimization.storage import StrategyStore
from .optimization.strategy_api import register as register_strategy
from .prices.api import register as register_prices
from .prices.daily import DailyPrices
from .runtime.diagnostics.planning_notifications import (
    PlanningStatus,
    planning_notifications,
)
from .runtime.settings_reads import NO_COMMANDS, ApplicationStateLock, mark_command_free
from .runtime.snapshot import create_snapshot_handler, device_catalogue
from .solar import api as solar_api
from .solar.api import register as register_solar
from .solar.runtime import SolarRuntime
from .solar.storage import SolarStore
from .storage.adapters.documents import SqlDocuments
from .storage.series import SeriesArchive
from .storage.writes import complete_write
from .weather.service import register as register_live_weather
from .weather.service import register_history as register_weather_history

MIN_API_TOKEN_LENGTH = 24
DEFAULT_REQUEST_LIMIT_KIB = 256
MAX_REQUEST_ID_LENGTH = 128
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


def _register_live_observations(
    app, live, installation, repository, demand, lock, persist_then_install, snapshot
):
    """Expose versioned source updates and observation admission in live mode."""

    async def configure_sources(request):
        """Validate and commit source replacement only if the editor's expected revision matches."""
        try:
            body = await request.json()
            candidate = parse_configuration(body)
        except (ValueError, TypeError, KeyError):
            raise web.HTTPBadRequest(text="Invalid source configuration") from None
        async with lock:
            if installation.current is not None:
                raise web.HTTPConflict(text="Edit measurement roles through installation settings")
            current_revision = live.configuration.revision if live.configuration else None
            if body.get("expected_revision") != current_revision:
                raise web.HTTPConflict(text="Source configuration changed. Reload before saving")
            await persist_then_install(
                repository.store_sources,
                candidate,
                live.install_configuration,
                contract_input=False,
            )
        return await snapshot(request)

    async def observations(request):
        """Validate a complete report against current source bindings before refreshing live planning."""
        from .home_assistant.observation_wire import observation_status

        async with lock:
            if live.configuration is None:
                raise web.HTTPConflict(text="Configure measurement sources first")
            try:
                from datetime import UTC, datetime

                body = await request.json()
                is_peer = request.headers.get("X-OEP-View") == "commands"
                if (
                    is_peer
                    and isinstance(body, dict)
                    and body.get("config_revision") != live.configuration.revision
                ):
                    raise web.HTTPConflict(text="The measurement configuration changed")
                report = parse_report(body, live.configuration, datetime.now(UTC))
                if live.report is not None and report.captured_at <= live.report.captured_at:
                    raise ValueError("Observation reports must advance capture time")
                cancellation = await _record_calibration_observation(installation, live, report)
                demand.set_weather_location(report.location)
                await live.receive_async(report)
                if cancellation is not None:
                    raise cancellation
            except (ValueError, TypeError, KeyError):
                raise web.HTTPBadRequest(text="Invalid observation report") from None
            if is_peer:
                return web.json_response(
                    {
                        "accepted": True,
                        "instance_id": repository.state["instance_id"],
                        "config_revision": live.configuration.revision,
                        "observations": observation_status(live.configuration, live.report),
                    }
                )
        return await snapshot(request)

    app.router.add_put("/v1/sources", configure_sources)
    app.router.add_post("/v1/observations", observations)


def _register_plan_enable(
    app, repository, live, planner, capture, lock, publish_plan_status, save_state
):
    """Register explicit enable intent under the shared runtime lock."""

    async def enabled(request):
        """Persist explicit enable intent and request a fresh round for a new resume request."""
        body = await request.json()
        if not isinstance(body, dict) or type(body.get("enabled")) is not bool:
            raise web.HTTPBadRequest(text="enabled must be boolean")
        request_id = body.get("request_id")
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= MAX_REQUEST_ID_LENGTH:
            raise web.HTTPBadRequest(text="A control request identifier is required")
        async with lock:
            if body["enabled"] and request_id != repository.state["last_control_id"]:
                if live:
                    await live.refresh_async(force=True)
                else:
                    planner.submit(capture())
            repository.state["enabled"] = body["enabled"]
            repository.state["last_control_id"] = request_id
            publish_plan_status()
            await save_state()
            return web.json_response(
                {
                    "accepted": True,
                    "enabled": repository.state["enabled"],
                    "request_id": repository.state["last_control_id"],
                }
            )

    app.router.add_put("/v1/enabled", enabled)


def _register_plan_archive(app, repository):
    """Expose immutable archive reads independently of live command state."""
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
        try:
            plan = await asyncio.to_thread(repository.get_plan, request.match_info["plan_id"])
        except (OSError, ValueError):
            raise web.HTTPServiceUnavailable(text="Plan archive unavailable or invalid") from None
        if plan is None:
            raise web.HTTPNotFound(text="Archived plan not found")
        return await asyncio.to_thread(lambda: web.json_response(public_reference_plan(plan)))

    app.router.add_get("/v1/plans", plan_history)
    app.router.add_get("/v1/plans/{plan_id}", archived_plan)


def _register_demand_worker(app, demand, lock, events, build_demand, refresh_model_preferences):
    """Register background demand work with the app's model preferences and shared lock."""

    async def demand_lifecycle(_app):
        """Fit and archive in a background thread. Never block HTTP/HA on model work or provider fetching."""
        forecast_logger = BackgroundLog(_LOGGER, "Household demand forecast update")
        from .activities.events import Health, Outcome
        from .demand.basis import forecast_usable
        from .installation.forecast_policy import next_update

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
                result = await build_demand(job)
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
                refresh_model_preferences()
                return demand.job(datetime.now(UTC))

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


def _register_weather_inputs(app, live, lock, factory, store, demand, solar, oldest_demand_history):
    """Project shared weather into its independent solar and demand consumers."""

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
        device_start = oldest_demand_history() if device_weather_configured() else None
        if device_start is not None:
            device_start = max(device_start, replay_weather_history_floor(datetime.now(UTC)))
        return min(
            (
                instant
                for instant in (
                    device_start,
                    *(item.hours[0].start for item in solar.histories.values() if item.hours),
                )
                if instant is not None
            ),
            default=None,
        )

    def receive_live_weather(location, rows, service, reference, until, received_at):
        """Send one accepted run to the two independent prediction owners."""
        from .weather.model import TemperatureHour

        solar.set_weather(location, rows, service=service, received_at=received_at)
        demand.set_live_weather(
            tuple(TemperatureHour(row.start, row.celsius, row.received_at) for row in rows),
            reference,
            until,
        )

    async def receive_original_runs(location, runs):
        """Commit a partial cohort without withdrawing missing runs, even during cancellation."""
        if device_weather_configured():
            demand.set_original_weather_runs(runs)
        if solar_configured():
            cancellation = await complete_write(
                partial(solar.set_forecast_runs, authoritative=False), location, runs
            )
            if cancellation:
                raise cancellation

    register_live_weather(
        app,
        live,
        lock,
        factory,
        store,
        oldest_original_run_history,
        lambda: solar_configured() or demand.configuration is not None,
        receive_live_weather,
        lambda: solar_configured() or device_weather_configured(),
        receive_original_runs,
        solar_api.SOLAR_WORKER_POLL_SECONDS,
    )


def _discard_incompatible_active_plan(repository):
    """Remove incompatible command authority while retaining historical evidence."""
    if repository.state["plan"] and (
        repository.state["plan"].get("release") != RELEASE
        or repository.state["plan"].get("schema") != PLAN_SCHEMA_VERSION
        or "input_sha256" not in repository.state["plan"]
    ):
        repository.state["plan"] = None
        repository.save()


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


def _prepare_contract_basis(
    basis_source, get_prices, contracts, bonus_counters, live, installation, owns_market_prices
):
    """Prepare contract-controlled future inputs and activate them when configured."""
    contract_basis = ContractBasisSource(
        basis_source, get_prices, lambda: contracts.current, lambda: bonus_counters.current
    )
    if live and (
        installation.current is not None
        or owns_market_prices
        or contracts.current is not None
        or contracts.issue
    ):
        live.basis_source = contract_basis
    return contract_basis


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

            async def update_prices():
                """Check due source requests without blocking HTTP. Diagnose unexpected failures."""
                readiness_pending = False
                while True:
                    try:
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
                    except Exception:
                        price_logger.exception(
                            "Previously accepted prices keep their original expiry. Check source and storage status.",
                            retry_seconds=PRICE_SCHEDULE_POLL_SECONDS,
                        )
                    try:
                        await asyncio.wait_for(
                            refresh_requested.wait(), PRICE_SCHEDULE_POLL_SECONDS
                        )
                    except TimeoutError:
                        pass

            task = asyncio.create_task(update_prices())
            try:
                yield
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    app.cleanup_ctx.append(price_lifecycle)


def _register_planning_activity(app, engine, planner, notification_center, timezone):
    """Attach activity and planning performance to the same installation calendar."""
    from .activities.api import register as register_activities
    from .optimization.performance import register as register_performance

    events = register_activities(app, engine, notification_center, timezone)
    planner.events = events
    planner.record_calculation = register_performance(
        app, SqlDocuments(engine, "planning"), timezone
    )
    return events


def _create_http_application(token, repository, lock, save_state):
    """Compose request authentication, revocation durability and timing in order."""
    from .home_assistant.plan_status_watch import WATCH_PATH
    from .runtime.diagnostics.http import phase, timed_lock
    from .runtime.diagnostics.http import register as register_request_timing

    @web.middleware
    async def authentication(request, handler):
        """Require the installation Bearer token before executing any API handler."""
        from .ingress import prefix

        if request.path == MCP_PATH:
            return await handler(request)
        if request.method in ("GET", "HEAD") and (
            is_public(request) or request.path == "/setup/session"
        ):
            return await handler(request)
        if not prefix(request) and not hmac.compare_digest(
            request.headers.get("Authorization", "").encode("utf-8", "replace"),
            f"Bearer {token}".encode(),
        ):
            raise web.HTTPUnauthorized()
        return await handler(request)

    @web.middleware
    async def persist_invalidations(request, handler):
        """Drain hard revocations for protected responses without blocking public navigation.

        Public pages, assets and bounded session metadata contain no commands or
        authenticated state. Their reads must not wait behind archive writes.
        Readiness, HA status and binding reads expose no command content. The status uses
        fail-closed committed authority even while the background flush is blocked.
        Other protected responses retain the durability barrier on handler failure.
        """
        if is_public(request) or (
            request.method in {"GET", "HEAD"}
            and request.path
            in {
                "/setup/session",
                "/v1/readiness",
                "/v1/ha/plan-status",
                "/v1/ha/measurement-config",
                WATCH_PATH,
            }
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


def _register_planning_lifecycle(app, planner, live, capture, lock, appliances, repository):
    """Start and drain the planning workers within the application's lifecycle."""

    async def startup(_app):
        """Start synthetic planning only. Live mode waits for configured real observations."""
        if not live:
            planner.submit(capture())

    async def cleanup(_app):
        """Own the live clock and drain planning before outer resources close."""
        schedule = asyncio.create_task(live.run(lock)) if live else None

        async def tick_appliances():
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

        appliance_clock = asyncio.create_task(tick_appliances())
        try:
            yield
        finally:
            tasks = [task for task in (schedule, appliance_clock) if task is not None]
            for task in tasks:
                task.cancel()
            try:
                await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                await planner.close()

    app.on_startup.append(startup)
    app.cleanup_ctx.append(cleanup)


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
    from .home_assistant.names import comparison_names

    document["comparison_names"] = comparison_names(
        setup,
        thermal.state,
        ev.state,
        installation.current,
        solar.configuration,
        demand.consumers.selected,
    )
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
    from .planning import PublicationSuperseded

    async with lock:
        if live:
            await live.refresh_async()
            reason = planner.publication_rejection(
                document, datetime.now(UTC), live.current_snapshot
            )
            if reason:
                live.replan_requested = True
                raise PublicationSuperseded(reason)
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
        from .forecast_quality.api import capture_sources

        capture_sources(document, demand, solar, setup_catalogue.value, ev, thermal)
        repository.state["plan"] = document
        try:
            cancellation = await complete_write(appliances.accept_plan, document)
            await save_state()
            if cancellation is not None:
                raise cancellation
        except Exception:
            repository.state["plan"] = previous
            raise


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

    _register_planning_lifecycle(app, planner, live, capture, lock, appliances, repository)
    app.router.add_post("/v1/replan", replan)

    if live:
        _register_live_observations(
            app, live, installation, repository, demand, lock, persist_then_install, snapshot
        )
    _register_plan_archive(app, repository)

    app.router.add_get("/v1/snapshot", snapshot)
    app.router.add_get("/v1/readiness", readiness)

    from .home_assistant import plan_api

    _register_plan_enable(
        app, repository, live, planner, capture, lock, publish_plan_status, save_state
    )
    plan_api.register_acknowledgement(app, repository, live, lock, save_state)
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

    plan_api.register(app, repository, planner, live, lock, command_context)

    async def watch_plan_status(request):
        """Refresh expiry and then await only an advisory change in command authority."""
        publish_plan_status()
        return await plan_watch.response(request)

    app.router.add_get(WATCH_PATH, watch_plan_status)
    app.on_shutdown.append(plan_watch.shutdown)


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
    setup_catalogue = register_setup(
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
        source_entities=lambda: configured_sources(
            live.configuration if live else None, ev.state, thermal.state
        ),
    )
    register_session(app, setup_catalogue)
    register_assets(app, installation, demand, solar)
    from .demand.consumer_api import register as register_consumers

    lock.bind_settings(appliances, demand, ev, thermal)
    register_consumers(app, demand, lock, ev, thermal, mark_command_free=mark_command_free)
    from open_energy_planner.appliances.cycles.api import register as register_appliances

    register_appliances(
        app, appliances, repository, live, lock, ev, thermal, mark_command_free=mark_command_free
    )
    from open_energy_planner.appliances.ev.api import register as register_ev

    register_ev(app, ev, setup_catalogue, repository, live, lock, thermal, demand)
    from open_energy_planner.appliances.thermal.api import register as register_thermal

    register_thermal(app, thermal, setup_catalogue, repository, live, lock)
    if live:
        live.requested_strategy = lambda: strategy.current
        live.strategy_issue = lambda: strategy.issue
    register_strategy(app, strategy, live, lock, persist_then_install)

    register_solar(app, solar, live, lock, persist_then_install, snapshot, setup_catalogue)
    _register_weather_inputs(
        app, live, lock, live_weather_factory, weather_store, demand, solar, oldest_demand_history
    )
    register_installation(
        app, installation, solar, live, lock, persist_then_install, snapshot, setup_catalogue
    )
    return setup_catalogue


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
    if source != "home_assistant":
        return None
    # Recovery always needs fresh reports. Retained plans are history, not commands.
    repository.state["plan"] = None
    repository.save()
    live = LiveInputs(planner, repository, basis_source, ev=ev)
    live.command_authority_changed = publish_plan_status
    live.prepare_snapshot = lambda snapshot, now: _prepare_live_appliances(
        snapshot, now, thermal, ev, demand, get_appliance_context()
    )
    _restore_live_configuration(live, installation, repository)
    return live


def _prepare_live_appliances(snapshot, now, thermal, ev, demand, context):
    """Freeze paired ERE evidence with the same prepared EV and household forecast."""
    catalogue, contract = context
    prepared = thermal.prepare(snapshot, demand, now, (catalogue or {}).get("timezone", "UTC"))
    if not prepared.problem.ev_work or not contract or contract.currency != "EUR":
        return prepared
    evidence = meter_evidence(ev.state["points"], catalogue, demand, ev.consumers)
    if evidence is None or not any(
        work.point_id in evidence.point_ids for work in prepared.problem.ev_work
    ):
        return prepared
    return replace(
        prepared, problem=replace(prepared.problem, ere_credits=evidence.project(prepared.problem))
    )


def _set_ingress_peer(app, ingress_peer):
    """Attach the optional ingress peer before enabling app routes."""
    from .ingress import INGRESS_PEER

    if ingress_peer:
        app[INGRESS_PEER] = ingress_peer


def _register_local_pairing(app, *, directory, token, instance_id, discovery_options):
    """Expose local pairing and enable discovery when the caller supplied options."""
    from .pairing import Pairing, register_pairing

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
    from .savings.api import register as register_savings

    settlement_request, savings_runtime = register_savings(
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
    from .forecast_selection.api import register as register_model_selection

    refresh_preferences = register_model_selection(
        app,
        repository,
        savings_runtime.store,
        contracts,
        bonus_counters,
        installation,
        demand,
        solar,
        strategy,
        lock,
        enabled=live is not None and installation_basis,
    )
    from .forecast_quality.api import register as register_forecast_quality

    forecast_history_request = register_forecast_quality(
        app,
        repository,
        demand,
        solar,
        setup_catalogue,
        lock,
        satellite_factory,
        weather_documents=weather_documents,
    )
    return settlement_request, savings_runtime, refresh_preferences, forecast_history_request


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
    contracts = ContractStore(SqlDocuments(repository.engine, "contracts"))
    bonus_counters = CounterStore(SqlDocuments(repository.engine, "bonus-counters"))
    demand_store = DemandStore(SqlDocuments(repository.engine, "demand"))
    demand = DemandRuntime(demand_store, scorer=demand_scorer, plans=repository)
    from open_energy_planner.appliances.cycles.service import ApplianceService

    appliances = ApplianceService(SqlDocuments(repository.engine, "planning"), demand.consumers)
    from open_energy_planner.appliances.ev.service import EVService

    ev = EVService(SqlDocuments(repository.engine, "planning"), demand.consumers, appliances)
    from open_energy_planner.appliances.thermal.service import ThermalService

    thermal = ThermalService(
        SqlDocuments(repository.engine, "planning"), demand.consumers, appliances, ev
    )
    weather_store = SeriesArchive(SqlDocuments(repository.engine, "weather"))
    solar = SolarRuntime(SolarStore(SqlDocuments(repository.engine, "solar")))
    solar.weather_archive = weather_store
    installation = InstallationStore(SqlDocuments(repository.engine, "installation"))
    strategy = StrategyStore(SqlDocuments(repository.engine, "planning"))
    installation_basis = basis_source is None
    basis_source = _input_basis(basis_source, installation, demand, solar)
    pending_contract_id = uuid4().hex
    bonus_history = BonusHistory()
    bonus_preview = BonusBudgetPreview()
    lock = ApplicationStateLock()
    setup_catalogue = HACatalogue()
    savings_mutation_lock = asyncio.Lock()
    planner = None
    live = None
    from .home_assistant.plan_api import command_mode
    from .home_assistant.plan_status_watch import PlanStatusWatch

    plan_watch = PlanStatusWatch()

    def publish_plan_status():
        """Signal command authority changes or new diagnostics when commands are absent."""
        state, revision, plan = command_mode(repository, live)
        plan_watch.publish(
            (
                state["enabled"],
                state["command_suspended"],
                revision,
                bool(live and live.configuration),
                plan["plan_id"] if plan else None,
                None if plan else (planner.status, planner.reason),
            )
        )

    from open_energy_planner.optimization.adapters.process.worker import ProcessSolver

    from .planning import PlanningCoordinator, PlanningService
    from .synthetic import capture

    synthetic_batteries = _synthetic_battery_catalogue(source, capture)

    _discard_incompatible_active_plan(repository)

    async def publish(document):
        """Publish a candidate against the current app state."""
        await _publish_candidate(
            document,
            lock=lock,
            live=live,
            planner=planner,
            repository=repository,
            installation=installation,
            solar=solar,
            demand=demand,
            setup_catalogue=setup_catalogue,
            thermal=thermal,
            ev=ev,
            contracts=contracts,
            appliances=appliances,
            save_state=save_state,
        )

    notification_center = NotificationCenter()

    from .home_assistant.lifecycle import HomeAssistantLifecycle

    ha_lifecycle = HomeAssistantLifecycle()

    def planning_status():
        """Share immutable coordinator evidence with notification providers, never its mutation methods."""
        _, _, active_plan = command_mode(repository, live)
        return PlanningStatus(
            planner.status,
            planner.reason,
            planner.blocked_since,
            planner.block_reason,
            has_published=planner.published is not None,
            block_text=planner.block_text,
            ev_fallback_active=bool(active_plan and active_plan.get("ev_control_deferred")),
        )

    def explain_live_problem(reason, _detail=None):
        """Keep source-specific actionable context in both planning notices and transition logs."""
        from .appliances.ev.notifications import explain_problem as explain_ev_problem
        from .home_assistant.notifications import explain_live_problem as explain_measurements

        return explain_ev_problem(reason) or explain_measurements(
            live, reason, setup_catalogue.value
        )

    planner = PlanningCoordinator(
        PlanningService(solver or ProcessSolver()), publish, explain=notification_center.explain
    )
    notification_center.register(
        "planning",
        partial(_planning_notices, planning_status, ha_lifecycle, notification_center),
        explain=explain_live_problem,
        fallback=True,
    )
    live = _restore_app_live_inputs(
        source,
        planner=planner,
        repository=repository,
        basis_source=basis_source,
        ev=ev,
        thermal=thermal,
        demand=demand,
        installation=installation,
        get_appliance_context=lambda: (setup_catalogue.value, contracts.current),
        publish_plan_status=publish_plan_status,
    )

    async def save_state():
        """Finish state persistence under the caller-held lock before propagating cancellation."""
        try:
            cancellation = await complete_write(repository.save)
        finally:
            publish_plan_status()
        if cancellation is not None:
            raise cancellation

    app = _create_http_application(token, repository, lock, save_state)
    register_mcp(app, directory, PlanningTools(repository, planner, live, ev), mcp_host_port)
    _register_runtime_status(app, notification_center, ha_lifecycle, source)
    _set_ingress_peer(app, ingress_peer)

    _register_archive_lifecycle(app, repository, lock, save_state)

    def installation_timezone():
        """Use the installation calendar, allowing UTC only for explicit synthetic mode."""
        return (setup_catalogue.value or {}).get("timezone") or (
            "UTC" if source == "synthetic" else None
        )

    events = _register_planning_activity(
        app, repository.engine, planner, notification_center, installation_timezone
    )

    _register_local_pairing(
        app,
        directory=directory,
        token=token,
        instance_id=repository.state["instance_id"],
        discovery_options=discovery_options,
    )

    prices = None

    def current_prices():
        """Read the optional price service once it has started."""
        return prices

    price_refresh_requested = asyncio.Event()
    daily_prices = DailyPrices(SqlDocuments(repository.engine, "prices"))

    from .storage.api import register as register_storage

    register_storage(app, repository.engine, installation_timezone)

    contract_basis = _prepare_contract_basis(
        basis_source,
        current_prices,
        contracts,
        bonus_counters,
        live,
        installation,
        price_factory is not None,
    )

    async def persist_then_install(
        save,
        candidate,
        install=None,
        *,
        contract_input=True,
        force_replan=True,
        defer_refresh=False,
    ):
        """Save under the caller-held app lock, then install before propagating cancellation.

        Drain repeated request cancellations while the storage thread owns its
        write. Writer failures propagate without installation or refresh. A
        successful save becomes authoritative before cancellation is re-raised.
        Contract-related writes activate contract inputs. Unrelated settings must
        pass contract_input=False to retain the existing future-input adapter.
        Explicit contract writes also wake the price owner to admit a newly configured area.
        Background evidence writes use the next planning boundary with force_replan=False.
        Command-affecting writes that defer refresh must revoke obsolete commands in
        their install callback before the next planning boundary, as setup does.
        """
        cancellation = await complete_write(save, candidate)
        if install is not None:
            install(candidate)
        if contract_input and force_replan:
            price_refresh_requested.set()
        if live:
            if contract_input:
                live.basis_source = contract_basis
            if defer_refresh:
                live.replan_requested = True
            else:
                await live.refresh_async(force=force_replan)
        _LOGGER.info(
            "Configuration saved (%s). Updated settings are now active%s.",
            type(candidate).__name__,
            ". Planning prerequisites have been rechecked" if live and not defer_refresh else "",
        )
        if cancellation is not None:
            raise cancellation

    contract_api = ContractAPI(
        app,
        contracts,
        bonus_counters,
        bonus_history,
        bonus_preview,
        live,
        setup_catalogue,
        current_prices,
        lock,
        persist_then_install,
        lambda request: snapshot(request),
        pending_contract_id,
        planning_status=planning_status,
    )

    build_demand = register_demand(
        app,
        demand,
        live,
        setup_catalogue,
        lock,
        persist_then_install,
        lambda request: snapshot(request),
    )

    _register_demand_worker(app, demand, lock, events, build_demand, lambda: refresh_preferences())

    def oldest_demand_history():
        """Extend temperature coverage to the oldest loaded household or consumer endpoint."""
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

    register_weather_history(
        app,
        live,
        lock,
        weather_factory,
        weather_store.documents,
        oldest_demand_history,
        lambda: demand.configuration is not None,
        demand.weather,
        PRICE_SCHEDULE_POLL_SECONDS,
    )

    def install_price_service(service):
        """Expose the pricing service and share savings mutation ordering."""
        nonlocal prices
        prices = service
        prices.persistence_lock = savings_mutation_lock
        prices.events = events

    _register_price_worker(
        app,
        factory=price_factory,
        engine=repository.engine,
        install=install_price_service,
        refresh_requested=price_refresh_requested,
        live=live,
        lock=lock,
        update_daily=lambda service: _publish_daily_prices(
            service, daily_prices, installation_timezone, savings_mutation_lock
        ),
    )

    register_prices(app, current_prices, contracts, live, lock, daily_prices, installation_timezone)

    async def snapshot(request):
        """Dispatch once the snapshot's app-owned services have been registered."""
        if request.headers.get("X-OEP-View") == "commands":
            if request.method in {"GET", "HEAD"}:
                raise web.HTTPNotFound()
            return web.json_response(
                {"accepted": True, "instance_id": repository.state["instance_id"]}
            )
        return await snapshot_handler(request)

    _register_planning_endpoints(
        app,
        source=source,
        repository=repository,
        planner=planner,
        live=live,
        lock=lock,
        capture=capture,
        appliances=appliances,
        installation=installation,
        demand=demand,
        persist_then_install=persist_then_install,
        snapshot=snapshot,
        get_snapshot_handler=lambda: snapshot_handler,
        publish_plan_status=publish_plan_status,
        save_state=save_state,
        plan_watch=plan_watch,
        solar=solar,
        get_setup_catalogue=lambda: setup_catalogue,
        installation_basis=installation_basis,
        synthetic_batteries=synthetic_batteries,
        ev=ev,
    )

    setup_catalogue = _register_configuration_endpoints(
        app,
        installation=installation,
        demand=demand,
        solar=solar,
        lock=lock,
        live=live,
        persist_then_install=persist_then_install,
        installation_basis=installation_basis,
        setup_catalogue=setup_catalogue,
        contracts=contracts,
        appliances=appliances,
        ev=ev,
        thermal=thermal,
        repository=repository,
        strategy=strategy,
        snapshot=snapshot,
        live_weather_factory=live_weather_factory,
        weather_store=weather_store,
        oldest_demand_history=oldest_demand_history,
    )

    (
        settlement_request,
        savings_runtime,
        refresh_preferences,
        forecast_history_request,
    ) = _register_financial_and_forecast_apis(
        app,
        repository=repository,
        contracts=contracts,
        bonus_counters=bonus_counters,
        installation=installation,
        solar=solar,
        demand=demand,
        lock=lock,
        setup_catalogue=setup_catalogue,
        live=live,
        savings_mutation_lock=savings_mutation_lock,
        strategy=strategy,
        installation_basis=installation_basis,
        satellite_factory=satellite_factory,
        weather_documents=weather_store.documents,
    )
    snapshot_handler = create_snapshot_handler(
        lock=lock,
        now=lambda: datetime.now(UTC),
        source=source,
        repository=repository,
        settlement_request=settlement_request,
        savings_runtime=savings_runtime,
        live=live,
        current_prices=current_prices,
        contract_api=contract_api,
        bonus_counters=bonus_counters,
        forecast_history_request=forecast_history_request,
        demand=demand,
        appliances=appliances,
        ev=ev,
        solar=solar,
        thermal=thermal,
        installation=installation,
        installation_basis=installation_basis,
        setup_catalogue=setup_catalogue,
        synthetic_batteries=synthetic_batteries,
        planner=planner,
    )
    register_lifecycle(app, RELEASE, source)
    return app


def main():
    """Preserve the public module entrypoint while startup is owned by runtime."""
    from .runtime.entrypoint import main as start

    start()


if __name__ == "__main__":
    main()
