"""Register demand configuration and normalized history admission under the shared app lock."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from threading import Event

from aiohttp import web

from open_energy_planner.background_work import CheckpointStop, background_slot
from open_energy_planner.core.units import BYTES_PER_KIB
from open_energy_planner.demand.wire import parse_configuration as parse_demand_configuration
from open_energy_planner.history.importer import HistoryContinuityError, parse_report
from open_energy_planner.runtime.diagnostics.logging import BackgroundLog, request_error_message
from open_energy_planner.storage.writes import complete_write

DEMAND_FORECAST_READ = web.AppKey("demand_forecast_read", object)
PUBLIC_VALIDATION_MESSAGES = (
    "Complete the Home Assistant Energy dashboard first",
    "Timezone is managed in the Home Assistant installation settings",
    "Device membership is managed in the Home Assistant Energy dashboard",
)

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class DemandApiRequest:
    """Application components shared by demand configuration and history admission."""

    app: object
    demand: object
    live: object
    setup_catalogue: object
    lock: object
    persist_then_install: object
    snapshot: object


def register(request):
    """Register demand configuration and normalized history admission under the shared app lock."""
    app = request.app
    demand = request.demand
    live = request.live
    setup_catalogue = request.setup_catalogue
    lock = request.lock
    persist_then_install = request.persist_then_install
    snapshot = request.snapshot

    def read_forecasts(now):
        """Read current demand and consumer forecasts without asking for history."""
        return demand.document(now), demand.consumers.document(now=now)

    app[DEMAND_FORECAST_READ] = read_forecasts

    async def demand_settings(_request):
        """Return cached model/quality/history status without fitting or fetching in this request."""
        async with lock:
            return web.json_response(demand.document(datetime.now(UTC)))

    ready, stop = asyncio.Event(), Event()
    pending = None
    replay_active = False

    async def off_loop(operation, *args):
        """Drain the worker's archive writes before propagating cancellation."""
        worker = asyncio.create_task(asyncio.to_thread(operation, *args))
        cancellation = None
        while True:
            try:
                result = await asyncio.shield(worker)
                break
            except asyncio.CancelledError as error:
                if worker.cancelled():
                    raise
                cancellation = error
        if cancellation is not None:
            raise cancellation
        return result

    async def build_demand(job):
        """Publish the live result independently of the newest historical batch."""
        nonlocal pending
        binding = job.replay_binding
        jobs = []
        result = await off_loop(demand.build, job, jobs)
        if binding == demand.replay_binding():
            if jobs:
                pending = binding, jobs, job.configuration.timezone
                if live:
                    live.background_work.report("Device model comparisons", 0, len(jobs))
                ready.set()
            elif live and pending is None and not replay_active:
                live.background_work.report("Device model comparisons", 0, 0)
        return result

    async def finish_replay(batch, result, control):
        """Return interrupted work to its current binding or accept completed evidence."""
        nonlocal pending
        async with lock:
            if control.interrupted and not stop.is_set():
                if pending is None and batch[0] == demand.replay_binding():
                    pending = batch
                    ready.set()
                return
            demand.install_replays(*result)
            if live and pending is None and batch[0] == demand.replay_binding():
                live.background_work.report(
                    "Device model comparisons", len(result[1]), len(batch[1])
                )

    async def replay_lifecycle(_app):
        """Coalesce pending historical work and finish the active day on shutdown."""

        async def replay_worker():
            """Install only checked evidence for the current site and device configuration."""
            logger = BackgroundLog(_LOGGER, "Device history evaluation")
            nonlocal pending, replay_active
            while not stop.is_set():
                await ready.wait()
                if stop.is_set():
                    return
                with background_slot(live) as admitted:
                    if not admitted:
                        await asyncio.sleep(1)
                        continue
                    ready.clear()
                    batch, pending = pending, None
                    replay_active = True
                    control = CheckpointStop(stop, live.background_work.planning if live else None)
                    try:
                        result = await off_loop(demand.evaluate_replays, *batch, control)
                        await finish_replay(batch, result, control)
                        if logger.failure_key is not None:
                            logger.success("Device comparison evidence is available again.")
                    except Exception:
                        logger.exception("Current device forecasts remain available.")
                    finally:
                        replay_active = False

        worker = asyncio.create_task(replay_worker())
        try:
            yield
        finally:
            stop.set()
            ready.set()
            await worker

    app.cleanup_ctx.append(replay_lifecycle)

    def accept_history(body, pending, now, household):
        """Parse and commit one admitted source while the async caller retains its owner lock."""
        report = parse_report(body)
        if household:
            demand.receive(pending["version"], report, now)
        else:
            demand.consumers.receive(pending, report, now=now)

    def record_history_failure(pending, error, now, household):
        """Send an admitted failure to the same owner as a successful report."""
        if household:
            demand.history_failed(pending, error, now)
        else:
            demand.consumers.receive(pending, error=error, now=now)

    async def admit_history(body, pending, now, household):
        """Admit the peer status or finish the normalized write while holding the owner lock."""
        try:
            if set(body) == {"request_version", "error"} and body["error"] in (
                "recorder_unavailable",
                "history_unavailable",
                "unsupported_statistics",
            ):
                cancellation = await complete_write(
                    record_history_failure, pending, body["error"], now, household
                )
            else:
                cancellation = await complete_write(accept_history, body, pending, now, household)
            if cancellation is not None:
                raise cancellation
        except HistoryContinuityError:
            record_history_failure(pending, "history_continuity_unavailable", now, household)
            raise web.HTTPBadRequest(text="Energy history source changed") from None
        except (ValueError, TypeError, KeyError, OverflowError, OSError):
            raise web.HTTPBadRequest(text="Invalid household energy history") from None

    async def configure_demand(request):
        """Persist changed AC definitions. Identical saves preserve learned models and history."""
        if live is None:
            raise web.HTTPConflict(text="Demand configuration requires Home Assistant mode")
        try:
            body = await request.json()
            candidate = parse_demand_configuration(body)
        except (ValueError, TypeError, KeyError, OverflowError):
            raise web.HTTPBadRequest(text="Invalid household demand configuration") from None
        async with lock:
            try:
                setup_catalogue.validate_membership("demand", candidate)
            except ValueError as error:
                raise web.HTTPBadRequest(
                    text=request_error_message(
                        error,
                        logger=_LOGGER,
                        operation="Demand configuration validation",
                        safe_messages=PUBLIC_VALIDATION_MESSAGES,
                        fallback="Cannot validate household demand settings. Reload the Home Assistant Energy configuration before saving again.",
                    )
                ) from None
            current = demand.store.current.version if demand.store.current else None
            if body.get("expected_version") != current:
                raise web.HTTPConflict(text="Demand configuration changed. Reload before saving")
            if candidate.version != current:
                await persist_then_install(
                    demand.save_configuration, candidate, contract_input=False
                )
                job = demand.job(datetime.now(UTC))
                result = await build_demand(job)
                demand.install(result, datetime.now(UTC))
                await live.refresh_async(force=True)
        return await demand_settings(request)

    async def demand_history(request):
        """Accept one bounded normalized history response for the current demand request."""
        try:
            body = await request.clone(client_max_size=BYTES_PER_KIB * BYTES_PER_KIB).json()
            if not isinstance(body, dict):
                raise TypeError("Invalid demand history")
        except (ValueError, TypeError):
            raise web.HTTPBadRequest(text="Invalid demand history") from None
        async with lock:
            now = datetime.now(UTC)
            household_pending = demand.request(now)
            pending = household_pending or demand.consumers.request(demand.configuration, now)
            if pending is None or body.get("request_version") != pending["version"]:
                raise web.HTTPConflict(text="Demand history request changed")
            await admit_history(body, pending, now, household_pending is not None)
        if request.headers.get("X-OEP-View") == "commands":
            return web.json_response(
                {"accepted": True, "diagnostics": demand.history_diagnostics()}
            )
        return await snapshot(request)

    app.router.add_get("/v1/demand", demand_settings)
    app.router.add_put("/v1/demand", configure_demand)
    app.router.add_post("/v1/demand/history", demand_history)
    return build_demand
