"""Bound the search for validated island plans to complete control intervals."""

from dataclasses import replace
from datetime import timedelta
from time import monotonic


def _prefix(problem, count):
    """Crop interval-aligned inputs and checkpoints while retaining device work and limits."""
    intervals = problem.intervals[:count]
    cutoff = intervals[-1].start + timedelta(hours=intervals[-1].duration_h)
    return replace(
        problem,
        intervals=intervals,
        reserve_checkpoints=tuple(
            point for point in problem.reserve_checkpoints if point <= cutoff
        ),
        export_bonuses=tuple(
            replace(
                bonus,
                rates=bonus.rates[:count],
                caps_kwh=bonus.caps_kwh[:count],
                periods=bonus.periods[:count],
                prevent_battery_export=bonus.prevent_battery_export[:count],
            )
            for bonus in problem.export_bonuses
        ),
        thermal_work=tuple(
            replace(
                work,
                demand_kwh=work.demand_kwh[:count],
                ambient_profile_c=work.ambient_profile_c[:count],
            )
            for work in problem.thermal_work
        ),
    )


def _control_prefix_ends(intervals):
    """Keep billing subdivisions of the same control interval together."""
    return [
        index
        for index in range(1, len(intervals))
        if not intervals[index].control_group
        or intervals[index].control_group != intervals[index - 1].control_group
    ]


async def shorter_island_plan(snapshot, budget, attempt):
    """Keep the longest validated prefix found within a fresh calculation budget."""
    deadline = monotonic() + budget
    ends = _control_prefix_ends(snapshot.problem.intervals)
    ranges = [(0, len(ends) - 1)]
    best_index, best = -1, None
    while ranges and (remaining := deadline - monotonic()) > 0:
        low, high = ranges.pop()
        low = max(low, best_index + 1)
        if low > high:
            continue
        probe = (low + high) // 2
        candidate = replace(snapshot, problem=_prefix(snapshot.problem, ends[probe]))
        checked = await attempt(candidate, remaining / 2)
        if monotonic() >= deadline:
            break
        if checked is not None:
            best_index, best = probe, checked
        # A rejected horizon cannot rule out a longer one with different device options.
        ranges.extend(((probe + 1, high), (low, probe - 1)))
    return best
