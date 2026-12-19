"""Bound and refine appliance phase grids without changing their parent intervals."""

from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from itertools import pairwise
from math import fsum

from open_energy_planner.appliances.cycles.learning import SAMPLE_SECONDS
from open_energy_planner.appliances.cycles.model import ApplianceWork
from open_energy_planner.installation.model import slice_interval

MAX_REFINED_PLAN_INTERVALS = 8192
MAX_PHASE_BOUNDARY_CHECKS = 8 * MAX_REFINED_PLAN_INTERVALS


@dataclass(frozen=True)
class PhaseWindow:
    """An appliance's candidate origins and their combined occupied period."""

    work: ApplianceWork
    first: datetime
    last: datetime
    origins: tuple[datetime, ...]

    def overlaps(self, step):
        """Return whether the open interior overlaps this parent interval."""
        return step.start < self.last and _end(step) > self.first


@dataclass
class _PhaseBudget:
    """Count distinct off-grid edges and cap work spent discovering them."""

    remaining_edges: int
    parent_boundaries: set[datetime]
    remaining_checks: int
    boundaries: set[datetime] = field(default_factory=set)

    def take(self, window, intervals):
        """Charge performed checks even when a uniform grid is rejected."""
        overlapping = (step for step in intervals if window.overlaps(step))
        if window.work.profile.phase_durations_seconds is not None:
            additions, checks, edges = self._variable(window, sum(1 for _ in overlapping))
        else:
            additions, checks, edges = self._uniform(window.work, overlapping)
        self.remaining_checks -= min(checks, self.remaining_checks)
        if additions is None:
            return False
        self.remaining_edges -= edges
        self.boundaries.update(additions)
        return True

    def _variable(self, window, interval_count):
        """Charge bounded explicit edges at each admitted candidate origin."""
        edges = (len(window.work.profile.power_w) + 1) * len(window.origins)
        checks = edges * interval_count
        if edges > self.remaining_edges or checks > self.remaining_checks:
            return None, 0, edges
        return (), checks, edges

    def _uniform(self, work, intervals):
        """Stop scanning uniform edges as soon as either limit is reached."""
        additions, extra_edges = set(), 0
        boundaries = (edge for step in intervals for edge in _uniform_phase_boundaries(work, step))
        checks = 0
        for checks, edge in enumerate(boundaries, 1):
            if checks > self.remaining_checks:
                return None, checks, extra_edges
            if edge in self.boundaries or edge in additions:
                continue
            additions.add(edge)
            if _off_grid(edge, self.parent_boundaries):
                extra_edges += 1
            if self._exceeds_edges(additions, extra_edges):
                return None, checks, extra_edges
        return additions, checks, extra_edges

    def _exceeds_edges(self, additions, extra_edges):
        """Cap off-grid additions and total distinct uniform edges independently."""
        return (
            extra_edges > self.remaining_edges
            or len(self.boundaries) + len(additions) > MAX_REFINED_PLAN_INTERVALS
        )


def _off_grid(boundary, parent_boundaries):
    """Only a new non-parent edge outside the regular sample grid consumes its budget."""
    return boundary not in parent_boundaries and boundary.timestamp() % SAMPLE_SECONDS != 0


def _end(step):
    """Compute the existing parent interval's endpoint."""
    return step.start + timedelta(hours=step.duration_h)


def admit_windows(intervals, windows):
    """Decide which phase grids fit the overall horizon in task order."""
    horizon_seconds = sum(step.duration_h for step in intervals) * 3600
    available = MAX_REFINED_PLAN_INTERVALS - len(intervals) - int(horizon_seconds / SAMPLE_SECONDS)
    parents = {boundary for step in intervals for boundary in (step.start, _end(step))}
    budget = _PhaseBudget(available, parents, MAX_PHASE_BOUNDARY_CHECKS)
    accepted, rejected = [], set()
    for window in windows:
        if budget.take(window, intervals):
            accepted.append(window)
        else:
            rejected.add(window.work.entity_id)
    return accepted, sorted(budget.boundaries), rejected


def _uniform_phase_boundaries(work, step):
    """Yield the existing absolute grid plus actual fixed or partial phase edges within one parent interval."""
    end = step.start + timedelta(hours=step.duration_h)
    phase_seconds = work.profile.phase_seconds
    boundary = (int(step.start.timestamp()) // phase_seconds + 1) * phase_seconds
    while boundary < end.timestamp():
        yield datetime.fromtimestamp(boundary, step.start.tzinfo)
        boundary += phase_seconds
    if work.fixed_start:
        for offset in work.profile.phase_boundaries:
            boundary = work.fixed_start + timedelta(seconds=offset)
            if step.start < boundary < end:
                yield boundary
    elif work.profile.duration_seconds % phase_seconds:
        remainder = work.profile.duration_seconds % phase_seconds
        boundary = int(step.start.timestamp()) // phase_seconds * phase_seconds + remainder
        if boundary <= step.start.timestamp():
            boundary += phase_seconds
        while boundary < end.timestamp():
            yield datetime.fromtimestamp(boundary, step.start.tzinfo)
            boundary += phase_seconds


def _variable_phase_boundaries(window, start, end):
    """Yield admitted explicit phase edges strictly within their parent interval."""
    for origin in window.origins:
        for offset in window.work.profile.phase_boundaries:
            boundary = origin + timedelta(seconds=offset)
            if start < boundary < end:
                yield boundary


def _within_parent(boundaries, start, end):
    """Select only the sorted candidate boundaries strictly inside one parent."""
    return boundaries[bisect_right(boundaries, start) : bisect_left(boundaries, end)]


def _step_edges(step, component_boundaries, uniform_boundaries, task_windows):
    """Combine forecast and device boundaries for one original interval."""
    start, end = step.start, _end(step)
    boundaries = {start, end}
    boundaries.update(_within_parent(component_boundaries, start, end))
    boundaries.update(_within_parent(uniform_boundaries, start, end))
    for window in task_windows:
        if window.overlaps(step):
            boundaries.update(_variable_phase_boundaries(window, start, end))
    return sorted(boundaries)


def refine_intervals(intervals, components, uniform_boundaries, task_windows):
    """Keep original parent indices while retaining physical device phase peaks."""
    component_boundaries = sorted(
        {part.start for component in components for part in component.steps}
    )
    variable_windows = [
        window for window in task_windows if window.work.profile.phase_durations_seconds is not None
    ]
    refined, parents = [], []
    for index, step in enumerate(intervals):
        edges = _step_edges(step, component_boundaries, uniform_boundaries, variable_windows)
        for left, right in pairwise(edges):
            refined.append(step if len(edges) == 2 else slice_interval(step, left, right))
            parents.append(index)
            if len(refined) > MAX_REFINED_PLAN_INTERVALS:
                raise ValueError("Appliance phase refinement exceeds bounded planning complexity")
    return refined, parents


def compose_problem(problem, grid, works, components):
    """Refine the household basis and retain the original tariff rules.

    Appliance preparation builds this grid before EV and thermal work are
    attached. Final publication validates those workloads and their meter
    ownership against the same household components.
    """
    from open_energy_planner.appliances.cycles.model import ENERGY_TOLERANCE_KWH
    from open_energy_planner.demand.calculation.composition import integrals, validate_components

    intervals, parents = grid
    windows = tuple(
        (part.start, part.start + timedelta(hours=part.duration_h)) for part in intervals
    )
    contributions = [integrals(component.steps, windows) for component in components]
    for index, part in enumerate(intervals):
        residual = fsum(series[index] for series in contributions)
        if residual < -ENERGY_TOLERANCE_KWH:
            raise ValueError("Appliance forecast exceeds household boundary")
        intervals[index] = replace(part, load_kwh=max(0, residual))
    refined = replace(
        problem,
        intervals=tuple(intervals),
        appliances=tuple(works),
        export_bonuses=tuple(
            replace(
                rule,
                rates=tuple(rule.rates[index] for index in parents),
                caps_kwh=tuple(rule.caps_kwh[index] for index in parents),
                periods=tuple(rule.periods[index] for index in parents),
                prevent_battery_export=tuple(
                    rule.prevent_battery_export[index] for index in parents
                )
                if rule.prevent_battery_export
                else (),
            )
            for rule in problem.export_bonuses
        ),
    )
    validate_components(refined, components)
    return refined
