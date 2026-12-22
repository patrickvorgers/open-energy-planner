"""Authenticated model status and a background lifecycle independent of real commands."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from aiohttp import web

from open_energy_planner.core.electrical import DEFAULT_PHASE_VOLTAGE_V
from open_energy_planner.forecast_quality.policy import FORECAST_MODELS
from open_energy_planner.runtime.diagnostics.logging import BackgroundLog

from ..storage.writes import complete_write
from .runtime import FamilyRevisions, ModelSelection, variants

if TYPE_CHECKING:
    from ..demand.runtime import DemandRuntime
    from ..installation.storage import InstallationStore
    from ..optimization.storage import StrategyStore
    from ..solar.runtime import SolarRuntime

MODEL_WORKER_POLL_SECONDS = 30
_INVERTER_CURVE_FIELDS = ("charge_stages", "discharge_stages")
_BATTERY_LIMIT_FIELDS = ("charge_soc_limits", "discharge_soc_limits")


def _comparison_settings(record, optional_curves):
    """Normalize new optional curves without supplying any historical setting values."""
    normalized = dict(record)
    for field in optional_curves:
        curve = record.get(field, ())
        normalized[field] = list(curve) if isinstance(curve, tuple) else curve
    return normalized


def _battery_comparison_settings(record):
    """Treat legacy batteries without maximum_soc as the original 100% ceiling."""
    normalized = _comparison_settings(record, _BATTERY_LIMIT_FIELDS)
    normalized.setdefault("maximum_soc", 100)
    return normalized


@dataclass(frozen=True, kw_only=True)
class ForecastModelSources:
    """Identify the live definitions used to match each plan to its model comparison family."""

    installation: InstallationStore
    demand: DemandRuntime
    solar: SolarRuntime
    strategy: StrategyStore


def register(app, runtime: ModelSelection, sources: ForecastModelSources, lock, *, enabled):
    """Expose existing forecasts and run owned comparisons without opening another HA connection."""
    plans, contracts, counters = runtime.plans, runtime.contracts, runtime.counters
    installation, demand, solar, strategy = (
        sources.installation,
        sources.demand,
        sources.solar,
        sources.strategy,
    )
    from ..activities.api import EVENTS

    runtime.events = app.get(EVENTS)

    def current_choices():
        """Scope preferences to the current physical, contract, strategy and model-feature definitions."""
        if demand.daily_selection is not None or demand.consumers.selected:
            return []
        if not enabled or not all(
            (installation.current, demand.configuration, solar.configuration, contracts.current)
        ):
            return []
        stores = (installation, demand.store, solar.store, contracts, counters, strategy)
        if any(store.issue for store in stores):
            return []
        return [
            row
            for row in variants(
                demand,
                solar,
                FamilyRevisions(
                    installation.current.version,
                    contracts.current.version,
                    strategy.current,
                    counters.current.version if counters.current else None,
                ),
            )
            if row["kind"] == "demand"
        ]

    def apply_preferences():
        """Apply only current-family evidence. Keep baseline fallback immediate and model work off-loop."""
        choices = current_choices()
        chosen = [
            row
            for row in choices
            if runtime.preferences.get(row["family_id"]) and row["candidate"] is not None
        ]
        demand.select_learned(any(row["kind"] == "demand" for row in chosen))
        return choices

    async def state(_request):
        """Expose actual current model names separately from the validated candidate preference."""
        async with lock:
            choices = current_choices()
            active = {"demand": demand.forecast.model if demand.forecast else None}
            active.update(
                {
                    "solar:" + source.source_id: solar.active_model(source.source_id)
                    for source in solar.configuration.sources
                }
                if solar.configuration
                else {}
            )
            document = runtime.document(active)
            for row in document["models"]:
                row["active_model_label"] = FORECAST_MODELS.get(
                    row["active_model"], row["active_model"]
                )
            identities = {row["family_id"] for row in choices}
            document["models"] = [
                row for row in document["models"] if row["family_id"] in identities
            ]
            return web.json_response(document)

    def matches_current_sources(snapshot):
        """Keep both current source revisions tied to the original forecast evidence."""
        return all(
            row["configuration_version"] == demand.configuration.version
            for row in snapshot.get("demand_evidence", ())
        ) and all(
            row["configuration_version"] == solar.configuration.version
            for row in snapshot.get("solar_evidence", ())
        )

    def matches_physical_definition(snapshot, original):
        """Keep the original grid, inverter and battery definitions on the current installation."""
        problem = snapshot["problem"]
        current = installation.current
        converters = {
            row.inverter_id: _comparison_settings(row.record(), _INVERTER_CURVE_FIELDS)
            for row in (*current.inverters, *solar.configuration.inverters)
        }
        return (
            problem["grid_import_limit_w"] == current.import_limit_w
            and problem["grid_export_limit_w"] == current.export_limit_w
            and problem.get("connection_phases", current.effective_connection_phases)
            == current.effective_connection_phases
            and problem.get("fuse_a") == current.fuse_a
            and problem.get("phase_voltage_v", DEFAULT_PHASE_VOLTAGE_V)
            == (current.phase_voltage_v or DEFAULT_PHASE_VOLTAGE_V)
            and {
                row.get("inverter_id"): _comparison_settings(
                    row, (*_INVERTER_CURVE_FIELDS, "phase")
                )
                for row in problem["inverters"]
            }
            == converters
            and [
                _battery_comparison_settings(row)
                for row in original["comparison_bindings"]["batteries"]
            ]
            == [_battery_comparison_settings(asdict(row)) for row in current.batteries]
        )

    def matches_current_plan(original):
        """Reject old definitions while retaining their immutable historical evidence."""
        snapshot = original["input_snapshot"]
        counter_version = counters.current.version if counters.current else None
        return (
            snapshot.get("contract_version") == contracts.current.version
            and original["strategy"] == strategy.current
            and matches_current_sources(snapshot)
            and matches_physical_definition(snapshot, original)
            and all(
                row["counter_version"] == counter_version
                for row in snapshot.get("bonus_evidence", ())
            )
        )

    async def process_comparison(comparison_logger):
        """Capture a matching plan under the lock and settle it outside the lock."""
        async with lock:
            choices = apply_preferences()
            plan = plans.state["plan"] if choices else None
            if not plan or not matches_current_plan(plan):
                return
            original = deepcopy(plan)
        cancelled = await complete_write(runtime.process, original, choices, datetime.now(UTC))
        if cancelled:
            raise cancelled
        async with lock:
            apply_preferences()
        if runtime.store.issue or runtime.issue:
            comparison_logger.unavailable(
                "Baseline models remain active. Check comparison archive storage before expecting learned-model decisions.",
                reason="comparison archive unavailable",
                retry_seconds=MODEL_WORKER_POLL_SECONDS,
            )
        else:
            comparison_logger.success(
                "Shadow comparison processing is running. Models change only after checked decision evidence."
            )

    async def worker():
        """Coalesce numerical evidence work. Ordinary measurements never cancel a captured pair."""
        comparison_logger = BackgroundLog(logging.getLogger(__name__), "Forecast model comparison")
        while True:
            try:
                await process_comparison(comparison_logger)
            except Exception:
                comparison_logger.exception(
                    "Baseline models are retained. Planning continues independently. Check comparison and storage diagnostics.",
                    retry_seconds=MODEL_WORKER_POLL_SECONDS,
                )
                runtime.preferences = {}
                runtime.issue = "Model comparison unavailable. Inspect application logs"
                async with lock:
                    apply_preferences()
            await asyncio.sleep(MODEL_WORKER_POLL_SECONDS)

    async def lifecycle(_app):
        """Drain owned SQL/process work before the app releases its engine, including repeated cancellation."""
        task = asyncio.create_task(worker())
        try:
            yield
        finally:
            runtime.stop.set()
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    if enabled:
        app.cleanup_ctx.append(lifecycle)
    app.router.add_get("/v1/models", state)
    return apply_preferences
