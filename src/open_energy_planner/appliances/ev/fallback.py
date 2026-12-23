"""Rebuild a safe planning input with charging treated as uncontrolled load."""

from dataclasses import dataclass, replace
from datetime import timedelta
from math import fsum
from typing import TYPE_CHECKING

from open_energy_planner.core.units import WATTS_PER_KW
from open_energy_planner.demand.calculation.composition import integrals

if TYPE_CHECKING:
    from open_energy_planner.optimization.domain import ReserveProof, SolveProgress

EV_SERVICE_UNPROVEN = "ev_service_unproven"
EV_FALLBACK_REASONS = (EV_SERVICE_UNPROVEN, "ev_service_time_limit")
EV_CONTROL_DEFERRED = "ev_control_deferred"
EV_FALLBACK_BUDGET_SECONDS = 30
EV_BASE_DELAY_SECONDS = 5


@dataclass(frozen=True)
class EVFallbackAttempt:
    """Retain bounded evidence for each child, including startup and result transport."""

    primary_reason: str
    primary_seconds: float
    primary_budget_seconds: float
    fallback_reason: str
    fallback_seconds: float
    fallback_budget_seconds: float
    used: bool
    fallback_timeout_progress: "SolveProgress | None" = None
    primary_timeout_progress: "SolveProgress | None" = None
    primary_reserve_proof: "ReserveProof | None" = None
    fallback_reserve_proof: "ReserveProof | None" = None


def eligible_ev_stop(result):
    """Only fall back when controlled charging remained unproved at its own solve phase."""
    return result.plan is None and (
        result.stop_reason in EV_FALLBACK_REASONS
        or (
            result.stop_reason == "worker_timeout"
            and result.timeout_progress is not None
            and result.timeout_progress.phase == "ev"
        )
    )


def _charging_series(chargers, bounds, intervals, windows):
    """Return original charge and the portion still present in the prepared household load."""
    expected, retained = [], []
    for component in chargers:
        forecast = integrals(component.forecast_steps, windows)
        if any(
            energy * WATTS_PER_KW / interval.duration_h > bounds[component.entity_id]
            for energy, interval in zip(forecast, intervals, strict=True)
        ):
            raise ValueError("Charging forecast exceeds the configured charge-point power")
        expected.append(forecast)
        retained.append(integrals(component.steps, windows))
    return tuple(map(fsum, zip(*expected, strict=True))), tuple(
        map(fsum, zip(*retained, strict=True))
    )


def _uncontrolled_problem(problem, expected, retained, bounds):
    """Replace the EV load already included in each interval with its forecast.

    Expected and retained loads are interval energy in kWh. Charger bounds are
    maximum power in W. Reserve grid headroom from zero to maximum charger draw
    across the whole horizon. Return None if either grid limit cannot cover
    that reserve. The fallback removes controlled EV work and battery grid following.
    """
    expected_w = [
        energy * WATTS_PER_KW / interval.duration_h
        for interval, energy in zip(problem.intervals, expected, strict=True)
    ]
    # One conservative pair of limits covers every interval, including zero charging.
    import_limit = problem.grid_import_limit_w - (sum(bounds.values()) - min(expected_w))
    export_limit = problem.grid_export_limit_w - max(expected_w)
    if min(import_limit, export_limit) < 0:
        return None
    intervals = tuple(
        replace(interval, load_kwh=interval.load_kwh + forecast - existing)
        for interval, forecast, existing in zip(problem.intervals, expected, retained, strict=True)
    )
    return replace(
        problem,
        intervals=intervals,
        grid_import_limit_w=import_limit,
        grid_export_limit_w=export_limit,
        batteries=tuple(replace(battery, can_follow_grid=False) for battery in problem.batteries),
        ev_work=(),
        ere_credits=(),
    )


def uncontrolled_snapshot(snapshot):
    """Restore charging forecasts and reserve headroom for their zero-to-maximum power range."""
    problem = snapshot.problem
    if not problem.ev_work or not snapshot.ev_power_bounds:
        return None
    if problem.ev_phase_configured or any(work.phase for work in problem.ev_work):
        # Forecasts cover all configured points, even those without admitted work.
        # Redistributing a mapped point would lose its phase assignment.
        return None
    bounds = dict(snapshot.ev_power_bounds)
    evidence = _uncontrolled_charging(snapshot.load_components, bounds, problem.intervals)
    if evidence is None:
        return None
    expected, retained = evidence
    fallback_problem = _uncontrolled_problem(problem, expected, retained, bounds)
    if fallback_problem is None:
        return None
    return replace(
        snapshot,
        problem=fallback_problem,
        ev_evidence=(),
        load_components=tuple(
            replace(component, steps=component.forecast_steps)
            if component.entity_id in bounds
            else component
            for component in snapshot.load_components
        ),
    )


def _uncontrolled_charging(components, bounds, intervals):
    """Require one complete, bounded original and retained series for every charger."""
    chargers = [component for component in components if component.entity_id in bounds]
    if (
        len(chargers) != len(bounds)
        or {component.entity_id for component in chargers} != bounds.keys()
    ):
        return None
    windows = tuple(
        (interval.start, interval.start + timedelta(hours=interval.duration_h))
        for interval in intervals
    )
    try:
        return _charging_series(chargers, bounds, intervals, windows)
    except ValueError:
        return None
