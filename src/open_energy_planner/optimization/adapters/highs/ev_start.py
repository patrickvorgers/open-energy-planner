"""Find a full EV start on an auxiliary copy of the locked installation model."""

import logging
from datetime import timedelta
from time import perf_counter

import highspy
import numpy as np

from open_energy_planner.appliances.ev.model import EV_ENERGY_TOLERANCE_KWH, delivered_power
from open_energy_planner.core.units import MINUTES_PER_HOUR, SECONDS_PER_HOUR, WATTS_PER_KW
from open_energy_planner.planning_policy import FINE_INTERVAL_MINUTES

from .priority_candidate import satisfies_locked_model
from .priority_seed import _copy_model, _run_with_budget, ev_target_seed

EV_START_SECONDS = 10.0
_RELAXATION_SECONDS = 1.0
_QUARTER_HOURS = FINE_INTERVAL_MINUTES / MINUTES_PER_HOUR
_LOGGER = logging.getLogger(__name__)


def offer_ev_start(context, problem, goal, deadline):
    """Try a bounded start for a single on/off car and preserve the other EV paths."""
    expression, target = goal
    if len(problem.ev_work) != 1 or problem.ev_work[0].control != "on_off":
        return ev_target_seed(context, expression, target, deadline)
    started = perf_counter()
    if started >= deadline:
        return None
    work = problem.ev_work[0]
    end = min(deadline, started + EV_START_SECONDS)
    controls = context.binding("ev:" + work.session_id).ports["controls"]
    chosen = _choose_controls(problem, work, controls, target)
    candidate = None
    if chosen is not None and perf_counter() < end:
        fixes = _control_bounds(controls, chosen)
        candidate = _checked_start(context.native, fixes, goal, end)
    if candidate is None:
        candidate = ev_target_seed(context, expression, target, end)
    _LOGGER.debug(
        "EV start %s after %.3fs",
        "validated" if candidate is not None else "unavailable",
        perf_counter() - started,
    )
    return candidate


def _choose_controls(problem, work, controls, target):
    """Choose whole quarters and at most one exact final pulse in ranked windows."""
    kw = delivered_power(work.maximum_w, work.delivery_points) / WATTS_PER_KW
    if kw <= 0:
        return None
    quarters = _ranked_quarters(problem, work, controls)
    energy = kw * _QUARTER_HOURS
    count = int((target + EV_ENERGY_TOLERANCE_KWH) // energy)
    if count > len(quarters):
        return None
    selected = {int(row[1]) for row in quarters[:count]}
    remainder = target - count * energy
    if remainder <= EV_ENERGY_TOLERANCE_KWH:
        return selected
    tail = _matching_pulse(quarters[count:], work, remainder)
    return selected | {tail} if tail is not None else None


def _ranked_quarters(problem, work, controls):
    """Prefer windows with load headroom, then rank them by effective import price."""
    ranked = []
    for window, on, _, _, tails in controls:
        if abs(window.duration_h - _QUARTER_HOURS) > EV_ENERGY_TOLERANCE_KWH:
            continue
        steps = [
            step
            for step in problem.intervals
            if step.start < window.end
            and step.start + timedelta(hours=step.duration_h) > window.start
        ]
        if steps:
            peak_w = max(WATTS_PER_KW * step.load_kwh / step.duration_h for step in steps)
            excess = max(0, peak_w + work.maximum_w - problem.grid_import_limit_w)
            ranked.append(((excess > 0, excess or steps[0].buy_price, window.start), on, tails))
    return sorted(ranked, key=lambda row: row[0])


def _matching_pulse(quarters, work, remainder):
    """Use only the actual declared power and duration of an existing pulse."""
    for _, _, tails in quarters:
        for watts, seconds, choice in tails:
            kwh = (
                delivered_power(watts, work.delivery_points)
                * seconds
                / (WATTS_PER_KW * SECONDS_PER_HOUR)
            )
            if abs(kwh - remainder) <= EV_ENERGY_TOLERANCE_KWH:
                return int(choice)
    return None


def _control_bounds(controls, chosen):
    """Translate the proposed full windows and pulse into bounds on the auxiliary copy."""
    bounds = {}
    for _, on, _, _, tails in controls:
        indices = [int(on), *(int(tail[2]) for tail in tails)]
        bounds.update({index: int(index in chosen) for index in indices})
    return bounds


def _checked_start(native, fixes, goal, deadline):
    """Return a full column vector only if it meets the target and original priority locks."""
    auxiliary = _fixed_model(native, fixes)
    if auxiliary is None:
        return None
    solution = _find_candidate(native, auxiliary, deadline)
    if solution is None or perf_counter() > deadline:
        return None
    expression, target = goal
    if (
        satisfies_locked_model(native, solution)
        and expression.evaluate(solution.col_value) >= target - EV_ENERGY_TOLERANCE_KWH
        and perf_counter() <= deadline
    ):
        return list(solution.col_value)
    return None


def _find_candidate(native, auxiliary, deadline):
    """Accept an integral relaxation or complete discrete choices with the remaining time."""
    auxiliary.setOptionValue("solve_relaxation", True)
    if not _run_with_budget(auxiliary, min(_RELAXATION_SECONDS, deadline - perf_counter())):
        return None
    solution = auxiliary.getSolution()
    if not solution.value_valid:
        return None
    if satisfies_locked_model(native, solution):
        return solution
    return _complete_integer_start(auxiliary, solution, deadline)


def _fixed_model(native, fixes):
    """Fix proposed car controls only in the copied model."""
    auxiliary = _copy_model(native)
    if auxiliary is None:
        return None
    for option in ("primal_feasibility_tolerance", "mip_feasibility_tolerance"):
        auxiliary.setOptionValue(option, native.getOptionValue(option)[1])
    for column, value in fixes.items():
        if auxiliary.changeColBounds(column, value, value) != highspy.HighsStatus.kOk:
            return None
    auxiliary.setObjective(highspy.highs_linear_expression())
    return auxiliary


def _complete_integer_start(auxiliary, relaxed, deadline):
    """Offer already integral choices and let HiGHS complete the remaining ones."""
    values = np.asarray(relaxed.col_value)
    types = np.asarray(auxiliary.getLp().integrality_, dtype=int)
    rounded = np.rint(values)
    integer = types == int(highspy.HighsVarType.kInteger)
    indices = np.flatnonzero(integer & (np.abs(values - rounded) <= 1e-8)).astype(np.int32)
    if not len(indices) or perf_counter() >= deadline:
        return None
    auxiliary.setOptionValue("solve_relaxation", False)
    auxiliary.clearSolver()
    if auxiliary.setSolution(len(indices), indices, rounded[indices]) != highspy.HighsStatus.kOk:
        return None
    if not _run_with_budget(auxiliary, deadline - perf_counter()):
        return None
    return auxiliary.getSolution()
