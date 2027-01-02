"""Authenticated settlement ingress and read-only app overview. Calculations remain app-owned."""

import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from time import monotonic
from zoneinfo import ZoneInfo

from aiohttp import web

from open_energy_planner.home_assistant.names import display_plan, energy_source_names, source_names
from open_energy_planner.installation.battery_flows import battery_flow_attribution
from open_energy_planner.runtime.diagnostics.http import phase
from open_energy_planner.runtime.diagnostics.logging import (
    BackgroundLog,
    failure_trace,
    request_error_message,
)

from ..storage.adapters.documents import SqlDocuments
from ..storage.adapters.lifecycle.document_retention import maintain_documents
from ..storage.adapters.lifecycle.retention import thin
from ..storage.writes import complete_write
from .daily import (
    TIMEZONE_PAUSE_MESSAGE,
    DailySavings,
    SavingsPrerequisiteMissing,
    SavingsTimezoneChanged,
)
from .evidence import evidence
from .forecast import comparison
from .meter_timing import TIMING_GAP, TIMING_ISSUE
from .repricing import PlanValuations
from .runtime import SETTLEMENT_RECORDER_DELAY, SavingsRuntime, SettlementRequest, quarter
from .scenarios import ScenarioViews
from .storage.adapters.sqlalchemy import SettlementStore
from .windows import window_summary, with_plan_ere_evidence

DAILY_SAVINGS = web.AppKey("daily_savings", Callable)
PLAN_WINDOW = web.AppKey("plan_window", Callable)

# Only these reviewed owned literals may cross the public error boundary.
PUBLIC_VALIDATION_MESSAGES = (
    "Expected bounded immutable hourly history",
    "Expected normalized energy hours",
    "Export statistics decrease. Confirm a manual baseline",
    "Grid import measurement is required",
    "Grid settlement meters do not match Energy configuration",
    "History boundary is not a completed hour",
    "History components changed",
    "History components do not match aggregate meter",
    "History must use UTC hour boundaries",
    "History requires a sensor identity",
    "History source changed",
    "Incomplete export history. Confirm a manual baseline",
    "Invalid energy history value",
    "Invalid export meter",
    "Invalid history component",
    "Invalid history components",
    "Invalid history fields",
    "Invalid history row",
    "Invalid history size",
    "Invalid history timestamp",
    "Invalid battery inventory response",
    "Invalid settlement batch",
    "Invalid settlement channels",
    "Invalid settlement energy",
    "Invalid settlement frame",
    "Invalid settlement identity",
    "Invalid settlement interval",
    "Invalid settlement response",
    "Price timestamps require a timezone",
    "Settlement batch has gaps or overlaps",
    "Settlement channels do not match requested Energy bindings",
    "Settlement frame does not end on a requested quarter boundary",
    "Settlement request changed",
    "Settlement response outside requested coverage",
    "Unordered or duplicate history",
    "Unsupported history unit/request",
)


PLAN_VIEW_FIELDS = (
    "plan_id",
    "reference_policy",
    "generated_at",
    "strategy",
    "solution_status",
    "ev_control_deferred",
    "island_mode",
    "island_horizon_shortened",
    "currency",
    "consumption_objective",
    "steps",
    "expected_flows",
    "battery_calibration",
    "monthly_peaks",
    "independent_costs",
    "comparison_names",
    "comparison_generated_names",
    "appliance_schedule",
    "ere",
)
PLAN_SNAPSHOT_FIELDS = (
    "problem",
    "load_components",
    "tariff_evidence",
    "ev_evidence",
    "ev_power_bounds",
    "ev_connections",
    "thermal_evidence",
)
PLAN_DISPLAY_FIELDS = ("display_sources", "comparison_bindings", "forecast_quality_names")
SIMULATION_FIELDS = (
    "plan_id",
    "reference_policy",
    "generated_at",
    "currency",
    "input_snapshot",
    "expected_flows",
    "independent_costs",
    "appliance_schedule",
    "reference_forecast",
    "reference_forecast_issue",
)


def _archived_plan_names(original, catalogue):
    """Keep projected labels and restore unresolved generated fallbacks from the archive."""
    projected = display_plan(original, catalogue) or {}
    archived = original.get("comparison_names", {})
    fallbacks = {
        identity: archived[identity]
        for identity in projected.get("comparison_generated_names", ())
        if identity in archived
    }
    return {**fallbacks, **projected.get("comparison_names", {})}


def _overview_bounds(query, now):
    """Parse an aware, quarter-aligned Savings period, defaulting to today in UTC."""
    start = datetime.fromisoformat(
        query.get("start", quarter(now).replace(hour=0, minute=0).isoformat())
    )
    end = datetime.fromisoformat(
        query.get("end", (quarter(now).replace(hour=0, minute=0) + timedelta(days=1)).isoformat())
    )
    if (
        start.utcoffset() is None
        or end.utcoffset() is None
        or end <= start
        or start != quarter(start)
        or end != quarter(end)
    ):
        raise ValueError
    return start, end


def _initial_tariff_evidence(snapshot):
    """Read only the original price fields needed for the initial chart."""
    return [
        {
            field: tariff[field]
            for field in (
                "start",
                "end",
                "market_price",
                "buy_price",
                "sell_price",
                "price_kind",
                "native_resolution_minutes",
            )
            if field in tariff
        }
        for tariff in snapshot["tariff_evidence"]
    ]


def initial_plan_view(plan):
    """Project first-chart inputs without changing or retransmitting the full archived evidence."""
    plan = with_plan_ere_evidence(plan)
    result = {field: plan[field] for field in PLAN_VIEW_FIELDS if field in plan}
    if "input_snapshot" in plan:
        snapshot = plan["input_snapshot"]
        result["input_snapshot"] = {
            field: snapshot[field] for field in PLAN_SNAPSHOT_FIELDS if field in snapshot
        }
        if "problem" in snapshot:
            result["input_snapshot"]["problem"] = {
                field: value
                for field, value in snapshot["problem"].items()
                if field != "terminal_valuations"
            }
            result["battery_flow_attribution"] = battery_flow_attribution(
                snapshot["problem"], plan.get("expected_flows", ())
            )
        if snapshot.get("tariff_evidence") is not None:
            result["input_snapshot"]["tariff_evidence"] = _initial_tariff_evidence(snapshot)
    return result


def simulation_view(result):
    """Send chart physics and original costs once, omitting unused replay and valuation inputs.

    Complete originals and server-side period valuation retain all evidence.
    Only this explicit browser projection removes duplicated reference flows.
    """
    view = {
        field: value for field, value in result.items() if field not in {"comparison", "scenarios"}
    }
    view["scenarios"] = {}
    for name, entry in result["scenarios"].items():
        projected = dict(entry)
        if entry.get("comparison") is not None:
            reference = entry["comparison"]
            projected["comparison"] = {
                field: value
                for field, value in reference.items()
                if field not in {"intervals", "reference", "service_flows"}
            }
            projected["comparison"]["reference"] = [
                {
                    field: row[field]
                    for field in ("start", "duration_h", "import_kwh", "export_kwh")
                    if field in row
                }
                for row in reference.get("reference", ())
            ]
        if entry.get("chart") is not None:
            chart = entry["chart"]
            projected["chart"] = {
                **chart,
                "input_snapshot": {
                    **chart["input_snapshot"],
                    "problem": {
                        field: value
                        for field, value in chart["input_snapshot"]["problem"].items()
                        if field != "terminal_valuations"
                    },
                },
            }
        view["scenarios"][name] = projected
    return view


SAVINGS_WORKER_SECONDS = 30
CAPTURE_PICKUP_SECONDS = 300
CAPTURE_REQUEST_FAILURE = "Settlement capture unavailable. Inspect application logs"
_LOGGER = logging.getLogger(__name__)


def _expected_bounds(query):
    """Validate both period boundaries together so an incomplete window cannot be read."""
    try:
        start, end = (datetime.fromisoformat(query[key]) for key in ("start", "end"))
        if any(bound.utcoffset() is None for bound in (start, end)) or start >= end:
            raise ValueError
    except (KeyError, ValueError):
        raise web.HTTPBadRequest(
            text="Choose an increasing, timezone-aware planning period"
        ) from None
    return start, end


def _expected_projection(query):
    """Read either a plan projection or both aware bounds of a financial period."""
    view = query.get("view")
    if view not in (None, "plan", "simulations", "evidence"):
        raise web.HTTPBadRequest(text="Choose a plan view or a financial period")
    if "start" not in query and "end" not in query:
        return view, None
    if view is not None:
        raise web.HTTPBadRequest(text="Choose a plan view or a financial period")
    return None, _expected_bounds(query)


async def _expected_response(request, result):
    """Encode the read-only response on the existing worker and diagnostic phase."""
    import json

    from ..planning import encode

    with phase(request, "json"):
        payload = await asyncio.to_thread(json.dumps, result, default=encode, allow_nan=False)
    return web.Response(
        text=payload,
        content_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


async def _expected_scenarios(request, plan, scenario_views):
    """Read or reproduce the original comparison and project its two independent scenarios."""
    result = {}
    try:
        if plan.get("reference_forecast_issue"):
            result["comparison_issue"] = plan["reference_forecast_issue"]
        else:
            result["comparison"] = plan.get("reference_forecast") or await asyncio.to_thread(
                comparison, plan
            )
    except (ValueError, KeyError, TypeError) as error:
        result["comparison_issue"] = request_error_message(
            error,
            logger=_LOGGER,
            operation="Original plan comparison",
            fallback="Original plan comparison is unavailable. Inspect application diagnostics. Measure-based settlement remains independent.",
        )
    with phase(request, "scenarios"):
        result["scenarios"] = await asyncio.to_thread(
            scenario_views.read, plan, result.get("comparison")
        )
    if result.get("comparison_issue"):
        result["scenarios"]["self_consumption"]["issue"] = result["comparison_issue"]
    return result


async def _read_expected_plan(request, plans, catalogue, view):
    """Load only the requested archive fields and attach current display names."""
    projection_fields = (
        (*PLAN_VIEW_FIELDS, "input_snapshot", *PLAN_DISPLAY_FIELDS)
        if view == "plan"
        else SIMULATION_FIELDS
        if view == "simulations"
        else None
    )
    with phase(request, "archive"):
        plan = await asyncio.to_thread(
            plans.get_plan,
            request.match_info["plan_id"],
            **(
                {"fields": projection_fields, "snapshot_fields": PLAN_SNAPSHOT_FIELDS}
                if projection_fields is not None
                else {}
            ),
        )
    if plan is None:
        raise web.HTTPNotFound(text="Original plan not found")
    return display_plan(plan, catalogue.value)


async def _expected_original(plan, view, valuations, contracts):
    """Read original advice and independent valuation only for full or simulation views."""
    return {
        **({"plan": plan} if view is None else {"plan_id": plan["plan_id"]}),
        **({"evidence": await asyncio.to_thread(evidence, plan)} if view is None else {}),
        **(await asyncio.to_thread(valuations.latest, plan["plan_id"])),
        "current_contract_version": contracts.current.version if contracts.current else None,
    }


async def _expected_window(plan, scenario_rows, window):
    """Project the original financial period, preserving a safe recovery response."""
    try:
        return await asyncio.to_thread(window_summary, plan, scenario_rows, *window)
    except (ValueError, KeyError, TypeError, OverflowError) as error:
        raise web.HTTPServiceUnavailable(
            text=request_error_message(
                error,
                logger=_LOGGER,
                operation="Planning period costs",
                fallback="Expected costs for this period are unavailable. Inspect application diagnostics.",
            )
        ) from None


def _capture_window_current(captured, current):
    """Retire a cached read when its rolling Recorder availability boundary advances."""
    return quarter(captured.now - SETTLEMENT_RECORDER_DELAY) == quarter(
        current.now - SETTLEMENT_RECORDER_DELAY
    )


async def _drain_archive_read(reader, arguments):
    """Wait for the captured reader before honoring cancellation or stopping the database."""
    worker = asyncio.create_task(asyncio.to_thread(reader, arguments))
    cancellation = None
    try:
        while True:
            try:
                return await asyncio.shield(worker)
            except asyncio.CancelledError as error:
                if worker.cancelled():
                    raise
                cancellation = error
    finally:
        if cancellation is not None:
            raise cancellation


def _inventory_display_names(rows, current_names):
    """Name known missing boundary sensors without changing the saved evidence."""
    for row in rows:
        stock = row["battery_inventory"]
        if missing := stock.get("missing"):
            stock["missing"] = [
                {"sensor": sensor, "name": current_names.get(sensor, sensor), "edges": edges}
                for sensor, edges in missing.items()
            ]
        flow = row.get("battery_energy", {})
        if missing := flow.get("missing"):
            flow["missing"] = [current_names.get(sensor, sensor) for sensor in missing]


def _cached_capture_current(cache, arguments):
    """Check a cached result against its bindings, Recorder cutoff and age."""
    captured, (result, _confirmed), completed = cache
    if captured.identity() != arguments.identity() or not _capture_window_current(
        captured, arguments
    ):
        return False
    max_age = SAVINGS_WORKER_SECONDS if result is None else CAPTURE_PICKUP_SECONDS
    return monotonic() - completed < max_age


def _report_recovered_balance_gaps(previous, gaps):
    """Keep waiting if any current coverage gap overlaps the original interval."""
    unresolved = set()
    for start, end in sorted(previous):
        if any(start < gap_end and gap_start < end for gap_start, gap_end in gaps):
            unresolved.add((start, end))
        else:
            _LOGGER.info(
                "Settlement evidence is usable again for %s to %s.",
                start.isoformat(),
                end.isoformat(),
            )
    return unresolved


def _report_balance_gaps(report, pending_by_day):
    """Keep balance messages tied to the measured intervals in the published day."""
    day = report["day"]
    previous = pending_by_day.pop(day, set())
    gaps = {
        (datetime.fromisoformat(gap["start"]), datetime.fromisoformat(gap["end"])): gap["reason"]
        for gap in report["scenarios"]["without_battery"]["missing"]
    }
    unresolved = _report_recovered_balance_gaps(previous, gaps)
    for (start, end), reason in gaps.items():
        if reason != TIMING_GAP:
            continue
        if any(old_start <= start and end <= old_end for old_start, old_end in unresolved):
            continue
        _LOGGER.info(
            "Settlement waiting: %s for %s to %s. Planning continues independently.",
            TIMING_ISSUE,
            start.isoformat(),
            end.isoformat(),
        )
        unresolved.add((start, end))
    if unresolved and not report["finalized_at"]:
        pending_by_day[day] = unresolved


def register(
    app,
    plans,
    contracts,
    counters,
    installation,
    solar,
    demand,
    lock,
    catalogue,
    location,
    *,
    mutation_lock: asyncio.Lock,
):
    """Compose bounded financial work and trusted HA transport on the app engine.

    The caller owns both locks: lock protects current app state. mutation_lock
    serializes financial writes/publication with price-cache acceptance. Provider
    fetching never holds that mutation lock. It is separate from control state
    so slow settlement cannot hold plan publication or HA snapshot reads.
    Return the capture-request callbacks and runtime for the composition root.
    """
    runtime = SavingsRuntime(
        SettlementStore(plans.engine), SqlDocuments(plans.engine, "savings"), plans
    )
    daily = DailySavings(runtime)
    app[DAILY_SAVINGS] = daily.overview

    valuations = PlanValuations(runtime.documents, plans)
    scenario_views = ScenarioViews()
    from ..activities.api import EVENTS

    runtime.events = app.get(EVENTS)
    valuations.events = app.get(EVENTS)

    def capture_bindings():
        """Borrow frozen source definitions under the app lock before any database worker yields."""
        return SettlementRequest(
            datetime.now(UTC),
            installation.current,
            solar.configuration,
            demand.configuration,
            location(),
        )

    async def read_request(arguments, *, inventory=False):
        """Record owned cash capture errors without letting stock work affect cash readiness."""
        reader = runtime.battery_inventory_request if inventory else runtime.request
        try:
            result = await _drain_archive_read(reader, arguments)
        except (
            OSError,
            ValueError,
            TypeError,
            LookupError,
            AttributeError,
            RuntimeError,
        ) as error:
            if inventory:
                _LOGGER.debug("Battery inventory request unavailable: %s", type(error).__name__)
            else:
                runtime.issue = CAPTURE_REQUEST_FAILURE
                runtime.attention = True
                _LOGGER.error(
                    "Settlement request failed (%s). Planning remains independent.\n%s",
                    type(error).__name__,
                    failure_trace(error),
                )
            result, confirmed = None, False
        else:
            confirmed = True
            if not inventory and runtime.issue == CAPTURE_REQUEST_FAILURE:
                runtime.issue, runtime.attention = None, False
        return result, confirmed

    async def read_snapshot_request(arguments):
        """Return the offer for a full app snapshot without changing its public shape."""
        request, _confirmed = await read_request(arguments)
        return request

    def capture_request():
        """Capture source ownership synchronously, then return an independently awaited archive read."""
        return read_snapshot_request(capture_bindings())

    cached_request = None
    refresh_task = None
    capture_generation = 0
    daily_write_in_progress = False

    async def refresh_capture(arguments, generation):
        """Publish only a bounded read of the current bindings and archive generation."""
        nonlocal cached_request
        cash, confirmed = await read_request(arguments)
        inventory, _inventory_confirmed = await read_request(arguments, inventory=True)
        offer = {**(cash or {}), "inventory_offer": inventory} if inventory else cash
        async with lock:
            if (
                generation == capture_generation
                and arguments.identity() == capture_bindings().identity()
            ):
                cached_request = arguments, (offer, cash is not None or not confirmed), monotonic()

    def cached_capture():
        """Return the current offer and whether any settlement work may remain."""
        nonlocal refresh_task
        arguments = capture_bindings()
        if cached_request is not None and _cached_capture_current(cached_request, arguments):
            if daily_write_in_progress:
                return None, True
            _, offer, _ = cached_request
            return offer
        if refresh_task is None or refresh_task.done():
            refresh_task = asyncio.create_task(refresh_capture(arguments, capture_generation))
        return None, True

    def invalidate_capture():
        """Discard completed and in-flight reads after settlement storage advances."""
        nonlocal cached_request, capture_generation
        capture_generation += 1
        cached_request = None

    async def receive(request):
        """Validate the current peer request before saving a bounded batch. Never control hardware."""
        try:
            body = await request.json()
        except ValueError:
            raise web.HTTPBadRequest(text="Settlement body must be JSON") from None
        async with mutation_lock:
            async with lock:
                arguments = capture_bindings()
            inventory = isinstance(body, dict) and "battery_inventory" in body
            expected, _confirmed = await read_request(arguments, inventory=inventory)
            async with lock:
                if arguments.identity() != capture_bindings().identity():
                    raise web.HTTPConflict(text="Settlement request changed")
                site = arguments.location
            if expected is None:
                raise web.HTTPConflict(text="No settlement capture is pending")
            try:
                cancelled = await complete_write(
                    runtime.receive, expected, body, datetime.now(UTC), site
                )
            except (ValueError, TypeError, KeyError) as error:
                raise web.HTTPBadRequest(
                    text=request_error_message(
                        error,
                        logger=logging.getLogger(__name__),
                        operation="Settlement history",
                        safe_messages=PUBLIC_VALIDATION_MESSAGES,
                        fallback="Settlement history could not be accepted. Refresh the requested history and inspect application diagnostics.",
                    )
                ) from None
            except (Exception, asyncio.CancelledError):
                invalidate_capture()
                raise
            else:
                invalidate_capture()
                if cancelled:
                    raise cancelled
        return web.json_response({"accepted": True})

    async def daily_overview(start, end, now):
        """Add current labels and the local completed-day calendar to measured totals."""
        result = await asyncio.to_thread(daily.overview, start, end)
        site = location()
        if site:
            first = await asyncio.to_thread(runtime.store.first_activation)
            zone = await asyncio.to_thread(ZoneInfo, site.timezone)
            yesterday = now.astimezone(zone).date() - timedelta(days=1)
            first_day = datetime.fromisoformat(first).astimezone(zone).date() if first else None
            completed = first_day is not None and first_day <= yesterday
            result["calendar"] = {
                "has_completed_days": completed,
                "min_day": first_day.isoformat() if completed else None,
                "max_day": yesterday.isoformat() if completed else None,
            }
        current_names = energy_source_names(catalogue.value)
        _inventory_display_names(result["cash"]["chart"], source_names(catalogue.value))
        for day in result["days"]:
            day["device_names"] = {
                **day.get("device_names", {}),
                **{
                    identity: current_names[entity]
                    for identity, entity in day.get("display_sources", {}).items()
                    if entity in current_names
                },
            }
        return result

    async def archived_overview(start, end, revision):
        """Read a historical evaluation and reuse labels per archived plan."""
        result = await asyncio.to_thread(runtime.overview, start, end, revision)
        plan_names = {}
        for interval in result["intervals"]:
            plan_id = interval.get("plan_id")
            if plan_id and plan_id not in plan_names:
                original = await asyncio.to_thread(plans.get_context, plan_id)
                plan_names[plan_id] = _archived_plan_names(original, catalogue.value)
            interval["device_names"] = {
                **interval.get("device_names", {}),
                **plan_names.get(plan_id, {}),
            }
        return result

    async def overview(request):
        """Read one explicitly bounded period without computing or resetting comparison state."""
        try:
            now = datetime.now(UTC)
            start, end = _overview_bounds(request.query, now)
            revision = request.query.get("revision")
            if revision:
                result = await archived_overview(start, end, revision)
            else:
                result = await daily_overview(start, end, now)
        except FileNotFoundError:
            raise web.HTTPNotFound(text="Evaluation version not found") from None
        except OSError:
            raise web.HTTPServiceUnavailable(text="Settlement archive unavailable") from None
        except (ValueError, TypeError) as error:
            raise web.HTTPBadRequest(
                text=request_error_message(
                    error,
                    logger=_LOGGER,
                    operation="Daily savings period",
                    safe_messages=("Choose a period with one historical currency",),
                    fallback="Choose an increasing range of aligned, timezone-aware dates",
                )
            ) from None
        return web.json_response(result, headers={"Cache-Control": "no-store"})

    async def read_window(plan_id, window, *, request=None, plan=None):
        """Read the recorded plan and its independent financial comparison."""
        if plan is None:
            plan = await asyncio.to_thread(plans.get_plan, plan_id)
        if plan is None:
            raise web.HTTPNotFound(text="Original plan not found")
        views = await _expected_scenarios(request, plan, scenario_views)
        result = await _expected_window(plan, views["scenarios"], window)
        return plan, result

    app[PLAN_WINDOW] = read_window

    async def expected(request):
        """Read original comparisons or a financial period without activating advice.

        Without period parameters, return the original plan, evidence, scenarios
        and separate successful repricing. An unavailable comparison exposes its
        comparison_issue through scenarios["self_consumption"]["issue"], never
        invented reference flows.

        With view=plan, return only the original display plan. This read skips
        evidence, scenario replay and repricing so advice can appear first.
        With view=simulations, omit the repeated plan and evidence. With view=evidence, return only
        the plan identity and original evidence, without replay or repricing.
        Financial period bounds cannot be combined with these projections.

        Supplying either query bound requires both start and end as increasing,
        timezone-aware ISO timestamps. This mode returns only window_summary's
        period, original price provenance, scenario amounts/issues (including any optimizer
        ERE projection), and original valuation basis. It omits
        the plan, evidence and separate valuation data.

        Raises:
            web.HTTPBadRequest: A period bound is missing, invalid, naive or
                non-increasing (400).
            web.HTTPBadRequest: The view is unsupported, or a view is combined
                with start or end (400).
            web.HTTPNotFound: The selected original plan does not exist (404).
            web.HTTPServiceUnavailable: Period calculation cannot read usable
                original evidence (503). Its explanation never exposes raw errors.
        """
        view, window = _expected_projection(request.query)
        plan = await _read_expected_plan(request, plans, catalogue, view)
        if view == "plan":
            return await _expected_response(request, {"plan": initial_plan_view(plan)})
        if view == "evidence":
            projection = {
                "plan_id": plan["plan_id"],
                "evidence": await asyncio.to_thread(evidence, plan),
            }
            return await _expected_response(request, projection)
        if window:
            _, result = await read_window(plan["plan_id"], window, request=request, plan=plan)
            return await _expected_response(request, result)
        result = await _expected_original(plan, view, valuations, contracts)
        result.update(await _expected_scenarios(request, plan, scenario_views))
        if view == "simulations":
            result = await asyncio.to_thread(simulation_view, result)
        return await _expected_response(request, result)

    async def maintain_retained_financial_inputs(site):
        """Apply archive writes under the same lock, honoring cancellation between writes."""
        async with mutation_lock:
            if site:
                cancelled = await complete_write(
                    thin, runtime.documents, datetime.now(UTC), site.timezone
                )
                if cancelled:
                    raise cancelled

    async def maintain_financial_archive(site, last_maintenance_failure):
        """Thin plans without losing committed daily results."""
        try:
            await maintain_retained_financial_inputs(site)
            if last_maintenance_failure is not None:
                _LOGGER.info(
                    "Archive maintenance recovered. Bounded background processing continues."
                )
            return None
        except Exception as error:  # noqa: BLE001 - Isolate maintenance failures and log only sanitized traces.
            if asyncio.current_task().cancelling():
                raise asyncio.CancelledError from None
            trace = failure_trace(error)
            failure = type(error), trace
            _LOGGER.log(
                logging.ERROR if failure != last_maintenance_failure else logging.DEBUG,
                "Archive maintenance failed (%s). Unprocessed records remain retained. Daily results and planning continue independently. Inspect storage diagnostics. Next check in %d seconds.\n%s",
                type(error).__name__,
                SAVINGS_WORKER_SECONDS,
                trace if failure != last_maintenance_failure else "",
            )
            return failure

    async def maintain_forecast_archive(last_document_failure):
        """Maintain retained forecasts independently of financial or archive maintenance failures."""
        try:
            async with mutation_lock:
                cancelled = await complete_write(
                    maintain_documents, runtime.documents, datetime.now(UTC)
                )
                if cancelled:
                    raise cancelled
            if last_document_failure is not None:
                _LOGGER.info(
                    "Forecast archive maintenance recovered. Bounded processing continues."
                )
            last_document_failure = None
        except Exception as error:  # noqa: BLE001 - Isolate maintenance failures and log only sanitized traces.
            if asyncio.current_task().cancelling():
                raise asyncio.CancelledError from None
            trace = failure_trace(error)
            failure = type(error), trace
            _LOGGER.log(
                logging.ERROR if failure != last_document_failure else logging.DEBUG,
                "Forecast archive maintenance failed (%s). Unprocessed documents remain retained. Planning and financial results are unchanged. Inspect storage diagnostics. Next check in %d seconds.\n%s",
                type(error).__name__,
                SAVINGS_WORKER_SECONDS,
                trace if failure != last_document_failure else "",
            )
            last_document_failure = failure
        return last_document_failure

    async def process_daily_capture(contract, site):
        """Drain the day write and invalidate readers when the finalized boundary can move."""
        nonlocal daily_write_in_progress
        report = None

        def process():
            """Retain the persisted report for the event loop."""
            nonlocal report
            report = daily.process(contract, datetime.now(UTC), site)

        daily_write_in_progress = True
        try:
            cancelled = await complete_write(process)
            if cancelled:
                raise cancelled
        except (SavingsPrerequisiteMissing, SavingsTimezoneChanged):
            raise
        except Exception:
            invalidate_capture()
            raise
        finally:
            daily_write_in_progress = False
            if report and report["finalized_at"]:
                invalidate_capture()
        return report

    async def financial_round(pending_balance):
        """Capture configuration, then serialize one settlement day and its repricing."""
        async with lock:
            contract, book, site = contracts.current, counters.current, location()
        async with mutation_lock:
            report = await process_daily_capture(contract, site)
            if report is not None:
                _report_balance_gaps(report, pending_balance)
            cancelled = await complete_write(valuations.process, contract, book, datetime.now(UTC))
            if cancelled:
                raise cancelled
        return site

    def report_settlement_state(last_state, settlement_logger):
        """Report actual changes in settlement state without repeating identical alerts."""
        state = runtime.issue, runtime.attention
        if state != last_state:
            if runtime.issue:
                _LOGGER.log(
                    logging.WARNING if runtime.attention else logging.INFO,
                    "Settlement %s: %s. Planning continues independently. Next check in %d seconds.",
                    "needs attention" if runtime.attention else "waiting",
                    runtime.issue,
                    SAVINGS_WORKER_SECONDS,
                )
            elif last_state is not None and last_state[0] is not None:
                _LOGGER.info(
                    "Settlement evidence is usable again. Chronological processing continues."
                )
            last_state = state
        if runtime.issue is None:
            settlement_logger.success(
                "Measured settlement processing is running independently of planning."
            )
        return last_state

    def report_financial_pause(last_state, issue, verb):
        """Keep owned prerequisite guidance visible without repeating the same warning."""
        state = issue, True
        runtime.issue, runtime.attention = state
        if state != last_state:
            _LOGGER.warning("Settlement %s: %s", verb, issue)
        return state

    async def run_financial_round(last_state, settlement_logger, pending_balance):
        """Return readiness for archive maintenance and the deduplicated settlement status."""
        site, ready = None, False
        try:
            site = await financial_round(pending_balance)
            ready = True
            if runtime.issue != TIMING_ISSUE:
                last_state = report_settlement_state(last_state, settlement_logger)
        except SavingsPrerequisiteMissing as error:
            last_state = report_financial_pause(last_state, error.issue, "needs attention")
        except SavingsTimezoneChanged:
            last_state = report_financial_pause(last_state, TIMEZONE_PAUSE_MESSAGE, "paused")
        except Exception:
            if asyncio.current_task().cancelling():
                raise asyncio.CancelledError from None
            runtime.issue = "Settlement processing failed. Inspect application logs"
            runtime.attention = True
            last_state = runtime.issue, runtime.attention
            settlement_logger.exception(
                "The last successful financial results are retained. Planning continues independently. Check settlement and storage diagnostics.",
                retry_seconds=SAVINGS_WORKER_SECONDS,
            )
        return ready, site, last_state

    async def worker():
        """Advance at most one day per round. Keep errors visible without stopping planning."""
        settlement_logger = BackgroundLog(_LOGGER, "Settlement processing")
        pending_balance = {}
        last_state = None
        last_maintenance_failure = None
        last_document_failure = None
        while True:
            financial_ready, site, last_state = await run_financial_round(
                last_state, settlement_logger, pending_balance
            )
            if financial_ready:
                last_maintenance_failure = await maintain_financial_archive(
                    site, last_maintenance_failure
                )
            last_document_failure = await maintain_forecast_archive(last_document_failure)
            await asyncio.sleep(SAVINGS_WORKER_SECONDS)

    async def evaluations(request):
        """Return one bounded page of original/corrected financial evaluation descriptors."""
        try:
            versions, before = await asyncio.to_thread(
                runtime.evaluation_versions, request.query.get("before")
            )
        except FileNotFoundError:
            raise web.HTTPNotFound(text="Evaluation version not found") from None
        except ValueError:
            raise web.HTTPBadRequest(text="Invalid evaluation cursor") from None
        return web.json_response({"versions": versions, "next_evaluation": before})

    async def lifecycle(_app):
        """Cancel only between drained off-loop operations before the shared engine is disposed."""
        task = asyncio.create_task(worker())
        yield
        tasks = [task]
        if refresh_task is not None:
            tasks.append(refresh_task)
        for pending in tasks:
            pending.cancel()
        for pending in tasks:
            with suppress(asyncio.CancelledError):
                await pending

    app.cleanup_ctx.append(lifecycle)
    app.router.add_post("/v1/settlement", receive)
    app.router.add_get("/v1/savings", overview)
    app.router.add_get("/v1/evaluations", evaluations)
    app.router.add_get("/v1/plans/{plan_id}/comparison", expected)
    return capture_request, cached_capture, runtime
