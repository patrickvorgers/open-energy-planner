"""Read-only accuracy views and authenticated existing-HA Recorder transport."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from aiohttp import web

from open_energy_planner.forecast_quality.bindings import bindings, bindings_and_names
from open_energy_planner.forecast_quality.history import HistoryArchive
from open_energy_planner.home_assistant.names import display_plan, energy_source_names
from open_energy_planner.runtime.diagnostics.logging import BackgroundLog, request_error_message

from ..storage.adapters.documents import SqlDocuments
from ..storage.writes import complete_write
from .daily import (
    DAILY_CAPTURE_POLL_SECONDS,
    DailyForecastArchive,
    controlled_consumers,
    daily_evidence,
    day_window,
    forecast_context,
)
from .evidence import ForecastEvidenceArchives, evidence
from .radiation import RadiationArchive, radiation_view

if TYPE_CHECKING:
    from ..demand.runtime import DemandRuntime
    from ..home_assistant.catalogue import HACatalogue
    from ..solar.runtime import SolarRuntime

# Only these reviewed owned literals may cross the public error boundary.
PUBLIC_VALIDATION_MESSAGES = (
    "Expected bounded immutable hourly history",
    "Expected forecast-history object",
    "Expected normalized energy hours",
    "Export statistics decrease. Confirm a manual baseline",
    "Forecast history request changed",
    "Forecast history source or range changed",
    "Forecast measurement binding changed",
    "History boundary is not a completed hour",
    "History components do not match aggregate meter",
    "History must use UTC hour boundaries",
    "History requires a sensor identity",
    "Incomplete export history. Confirm a manual baseline",
    "Invalid energy history value",
    "Invalid export meter",
    "Invalid history component",
    "Invalid history components",
    "Invalid history fields",
    "Invalid history row",
    "Invalid history size",
    "Invalid history timestamp",
    "Price timestamps require a timezone",
    "Unordered or duplicate history",
    "Unsupported history unit/request",
)

MAX_HISTORY_BODY_BYTES = 1024 * 1024
DAILY_FORECAST_EVIDENCE = web.AppKey("daily_forecast_evidence", Callable)


@dataclass(frozen=True, kw_only=True)
class ForecastQualitySources:
    """Identify the recorded and current demand and solar forecasts with their HA names."""

    demand: DemandRuntime
    solar: SolarRuntime
    catalogue: HACatalogue


def capture_sources(plan, forecasts: ForecastQualitySources, ev, thermal=None):
    """Freeze source identities outside the solver snapshot without altering its hash or old plans."""
    demand, solar = forecasts.demand, forecasts.solar
    sources, names = bindings_and_names(
        demand.configuration,
        solar.configuration,
        demand.consumers.selected,
        forecasts.catalogue.value,
    )
    plan["forecast_quality_sources"] = sources
    plan["forecast_quality_names"] = names
    plan["display_sources"] = {
        **{
            row["source_id"]: row["entity_id"]
            for row in plan.get("comparison_bindings", {}).get("solar", ())
        },
        **{
            row["device_id"]: row["energy_entity"]
            for row in plan.get("comparison_bindings", {}).get("batteries", ())
        },
        **{row["id"]: row["energy_entity"] for row in ev.state["points"]},
        **{row["id"]: row["energy_entity"] for row in (thermal.state["stores"] if thermal else ())},
    }
    problem = plan["input_snapshot"]["problem"]
    active_points = {row["point_id"] for row in problem.get("ev_work", [])}
    plan["forecast_quality_controlled"] = sorted(
        {row["entity_id"] for row in problem.get("appliances", [])}
        | {row["energy_entity"] for row in ev.state["points"] if row["id"] in active_points}
    )

    if thermal:
        active_stores = {
            row["id"]: row["energy_entity"]
            for row in plan.get("thermal_context", {}).get("devices", [])
        }
        plan["display_sources"].update(active_stores)
        plan["forecast_quality_controlled"] = sorted(
            set(plan["forecast_quality_controlled"]) | set(active_stores.values())
        )


async def _attach_satellite_radiation(series, read_satellite, window, now):
    """Add independent satellite evidence to eligible daily solar comparisons."""
    start, end = window
    for source in series:
        location = source.pop("weather_location", None)
        if source.get("scope") != "solar" or not location:
            continue
        original = source["radiation"]
        forecast = {
            datetime.fromisoformat(row["start"]): row["forecast_w_m2"] for row in original["rows"]
        }
        try:
            satellite, issue = await read_satellite(location, start, end, now)
            source["radiation"] = radiation_view(
                forecast,
                satellite,
                window,
                now,
                issue=": ".join(filter(None, (original["issue"], issue))) or None,
            )
        except (OSError, KeyError, TypeError, ValueError):
            source["radiation"] = {
                **original,
                "issue": "Satellite archive unavailable. Check application storage and refresh.",
            }


def register(
    app,
    plans,
    forecasts: ForecastQualitySources,
    lock,
    satellite_factory=None,
    *,
    weather_documents,
    installation=None,
):
    """Reuse the active engine and paired integration, without opening another HA connection."""
    demand, solar, catalogue = forecasts.demand, forecasts.solar, forecasts.catalogue
    archive = HistoryArchive(SqlDocuments(plans.engine, "demand"))
    daily = DailyForecastArchive(archive.documents)
    radiation = RadiationArchive(weather_documents)

    if satellite_factory is not None:

        async def satellite_lifecycle(_app):
            """Keep optional satellite fetching independent of planning weather and its state lock."""
            async with satellite_factory() as source:
                radiation.source = source
                try:
                    yield
                finally:
                    radiation.source = None

        app.cleanup_ctx.append(satellite_lifecycle)

    from ..activities.api import EVENTS

    events = app.get(EVENTS)
    daily.events = events

    def timezone():
        """Use only the discovered Home Assistant timezone, never the server or browser timezone."""
        value = (catalogue.value or {}).get("timezone")
        if not value:
            raise web.HTTPServiceUnavailable(text="Home Assistant timezone unavailable")
        return value

    def feedback_snapshot():
        """Copy source-bound immutable feedback while the caller holds the shared state lock."""
        return {
            (source.source_id, source.entity_id, source.curtailment_entity_id): (
                solar.feedback.get(source.curtailment_entity_id)
                if source.curtailment_entity_id not in solar.feedback_issues
                else None
            )
            for source in (solar.configuration.sources if solar.configuration else ())
            if source.curtailment_entity_id
        }

    async def capture_lifecycle(_app):
        """Observe midnight independently of solver success and finish durable writes before shutdown."""
        capture_logger = BackgroundLog(logging.getLogger(__name__), "Daily forecast capture")

        async def capture():
            """Retain the last pre-midnight reference set, with failures isolated from planning."""
            while True:
                try:
                    async with lock:
                        zone = (catalogue.value or {}).get("timezone")
                        if zone:
                            now = datetime.now(UTC)
                            context = forecast_context(
                                demand, solar, catalogue.value, plans.state.get("plan")
                            )
                    if zone:
                        if events:
                            local_zone = await asyncio.to_thread(ZoneInfo, zone)
                            local_day = now.astimezone(local_zone).date()
                            next_midnight = datetime.combine(
                                local_day + timedelta(days=1), datetime.min.time(), local_zone
                            )
                            forecast_start, forecast_end = await asyncio.to_thread(
                                day_window, next_midnight.date().isoformat(), zone
                            )
                            events.scheduled(
                                "forecast-quality",
                                "quality",
                                "Archive daily forecast",
                                next_midnight,
                                context={
                                    "start": forecast_start.isoformat(),
                                    "end": forecast_end.isoformat(),
                                },
                            )
                        cancellation = await complete_write(daily.observe, now, zone, context)
                        if cancellation:
                            raise cancellation
                        capture_logger.success(
                            "The daily forecast watcher is running. Baselines are archived only at an observed midnight."
                        )
                except Exception:
                    capture_logger.exception(
                        "Daily forecast retention is delayed. Planning continues. Check archive storage if this persists.",
                        retry_seconds=DAILY_CAPTURE_POLL_SECONDS,
                    )
                await asyncio.sleep(DAILY_CAPTURE_POLL_SECONDS)

        task = asyncio.create_task(capture())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    app.cleanup_ctx.append(capture_lifecycle)

    def pending(now):
        """Capture the request and retry state while the caller holds the app state lock."""
        sources = bindings(
            demand.configuration, solar.configuration, demand.consumers.selected, catalogue.value
        )
        batteries = installation.current.batteries if installation and installation.current else ()
        return archive.service_request(now, sources, batteries=batteries)

    async def receive(request):
        """Complete one validated durable receipt before acknowledging or propagating cancellation."""
        try:
            body = await request.clone(client_max_size=MAX_HISTORY_BODY_BYTES).json()
            if not isinstance(body, dict):
                raise TypeError("Expected forecast-history object")
            async with lock:
                now = datetime.now(UTC)
                expected, _history_pending = pending(now)
                if expected is None or body.get("request_version") != expected["version"]:
                    raise web.HTTPConflict(
                        text="Forecast history request changed",
                        headers={"X-OEP-Conflict": "forecast-history-stale"},
                    )
                cancellation = await complete_write(archive.receive, expected, body, now)
                if cancellation:
                    raise cancellation
        except (KeyError, TypeError, ValueError, OverflowError) as error:
            raise web.HTTPBadRequest(
                text=request_error_message(
                    error,
                    logger=logging.getLogger(__name__),
                    operation="Forecast history",
                    safe_messages=PUBLIC_VALIDATION_MESSAGES,
                    fallback="Forecast history could not be accepted. Refresh the requested history and inspect application diagnostics.",
                )
            ) from None
        return web.json_response({"accepted": True})

    def comparison_archives():
        """Bind the same archive owners for original plans and complete calendar days."""
        return ForecastEvidenceArchives(
            archive, demand.store.documents, solar.store.documents, weather_documents
        )

    async def view(request):
        """Read original forecast evidence. Current model status is a separately labeled observation."""
        original = await asyncio.to_thread(plans.get_plan, request.match_info["plan_id"])
        if original is None:
            raise web.HTTPNotFound(text="Original plan not found")
        async with lock:
            now = datetime.now(UTC)
            solar_feedback = feedback_snapshot()
        try:
            result = await asyncio.to_thread(
                evidence,
                display_plan(original, catalogue.value),
                comparison_archives(),
                now,
                names=energy_source_names(catalogue.value),
                solar_feedback=solar_feedback,
            )
        except (OSError, KeyError, TypeError, ValueError):
            raise web.HTTPServiceUnavailable(text="Forecast-quality evidence unavailable") from None
        for source in result["series"]:
            source.pop("weather_location", None)
        return await response_with_models(result)

    async def response_with_models(result):
        """Keep current model readiness separate from the immutable evaluated prediction."""
        async with lock:
            result.setdefault("timezone", (catalogue.value or {}).get("timezone"))
            result["current_models"] = {
                "household": {
                    "model": demand.forecast.model if demand.forecast else None,
                    "status": demand.model_status,
                    "model_selection": demand.daily_selection
                    or (demand.consumers.result or {}).get("residual_selection"),
                    "issue": demand.issue,
                },
                "consumers": demand.consumers.document(now=datetime.now(UTC)),
                "solar": {
                    **solar.document(datetime.now(UTC), series=False),
                    "source_names": {
                        source.source_id: energy_source_names(catalogue.value).get(
                            source.entity_id, f"Solar {index + 1}"
                        )
                        for index, source in enumerate(
                            solar.configuration.sources if solar.configuration else ()
                        )
                    },
                },
            }
        return web.json_response(result, headers={"Cache-Control": "no-store"})

    async def days(request):
        """Page retained HA calendar days without substituting the latest intraday plan."""
        async with lock:
            zone = timezone()
        before = request.query.get("before")
        try:
            if before is not None:
                await asyncio.to_thread(day_window, before, zone)
        except ValueError:
            raise web.HTTPBadRequest(text="Invalid calendar day") from None
        try:
            result = await asyncio.to_thread(daily.page, datetime.now(UTC), zone, before)
        except (OSError, KeyError, TypeError, ValueError):
            raise web.HTTPServiceUnavailable(text="Daily forecast index unavailable") from None
        return await response_with_models(result)

    async def read_day(day=None):
        """Evaluate only the frozen midnight baseline and completed-day measurements."""
        async with lock:
            zone = timezone()
            now = datetime.now(UTC)
            solar_feedback = feedback_snapshot()
        if day is None:
            local_zone = await asyncio.to_thread(ZoneInfo, zone)
            day = (now.astimezone(local_zone).date() - timedelta(days=1)).isoformat()
        try:
            await asyncio.to_thread(day_window, day, zone)
        except ValueError:
            raise web.HTTPBadRequest(text="Invalid calendar day") from None
        try:
            record = await asyncio.to_thread(daily.read, day, zone)
            if record.get("context"):
                context = display_plan(record["context"], catalogue.value)
                labels = {**context["forecast_quality_names"], **context["comparison_names"]}
                context["expected_sources"] = [
                    {**row, "title": labels.get(row["id"], row["title"])}
                    for row in context.get("expected_sources", ())
                ]
                record = {**record, "context": context}
            return await asyncio.to_thread(
                daily_evidence,
                record,
                comparison_archives(),
                now,
                await asyncio.to_thread(
                    controlled_consumers,
                    plans,
                    datetime.fromisoformat(record["start"]),
                    datetime.fromisoformat(record["end"]),
                ),
                names=energy_source_names(catalogue.value),
                solar_feedback=solar_feedback,
            )
        except (OSError, KeyError, TypeError, ValueError):
            raise web.HTTPServiceUnavailable(text="Daily forecast evidence unavailable") from None

    async def day_view(request):
        """Add browser-specific model diagnostics and optional satellite context to a read."""
        result = await read_day(request.match_info["day"])
        start, end = (datetime.fromisoformat(result[key]) for key in ("start", "end"))
        await _attach_satellite_radiation(
            result["series"], radiation.read, (start, end), datetime.now(UTC)
        )
        return await response_with_models(result)

    async def read_mcp_day(day, *, source_id=None):
        """Read one selected source and only its already retained satellite evidence."""
        result = await read_day(day)
        if source_id is None:
            return result
        selected = next((row for row in result["series"] if row["id"] == source_id), None)
        if selected is None:
            raise web.HTTPBadRequest(
                text="Choose a source ID from the selected day's forecast summary."
            )
        if selected.get("scope") == "solar":
            start, end = (datetime.fromisoformat(result[key]) for key in ("start", "end"))
            await _attach_satellite_radiation(
                [selected], radiation.read_cached, (start, end), datetime.now(UTC)
            )
        return {**result, "series": [selected]}

    app[DAILY_FORECAST_EVIDENCE] = read_mcp_day
    app.router.add_post("/v1/forecast-quality/history", receive)
    app.router.add_get("/v1/forecast-quality/days", days)
    app.router.add_get("/v1/forecast-quality/days/{day}", day_view)
    app.router.add_get("/v1/forecast-quality/{plan_id}", view)
    return pending
