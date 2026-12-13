"""Project the accepted physical intervals into signed Home Assistant grid power."""

from datetime import datetime, timedelta

from open_energy_planner.core.units import WATTS_PER_KW

MAX_GRID_POWER_POINTS = 1024


def grid_power_projection(plan):
    """Return optional display-only AC watts, positive for import and negative for export."""
    try:
        intervals = plan["input_snapshot"]["problem"]["intervals"]
        if not 1 <= len(intervals) <= MAX_GRID_POWER_POINTS:
            return None
        return _project_intervals(intervals, plan["expected_flows"])
    except (KeyError, TypeError, ValueError, OverflowError, ZeroDivisionError):
        # Older archives can lack the evidence without invalidating their commands.
        return None


def _project_intervals(intervals, flows):
    """Keep each original physical interval even if consecutive commands were compacted."""
    ends, watts = [], []
    for interval, flow in zip(intervals, flows, strict=True):
        start = datetime.fromisoformat(interval["start"])
        duration = interval["duration_h"]
        if duration <= 0 or (ends and start != ends[-1]):
            return None
        ends.append(start + timedelta(hours=duration))
        watts.append(round((flow["grid_import"] - flow["grid_export"]) * WATTS_PER_KW / duration))
    return {"ends": [end.isoformat() for end in ends], "watts": watts}
