"""Project frozen planning evidence separately from current Thermal readings."""

from copy import deepcopy
from datetime import timedelta

from open_energy_planner.appliances.thermal.applications import ApplicationKind
from open_energy_planner.appliances.thermal.telemetry import fresh_reading, instant


def boiler_evidence(plan, revision, identity):
    """Project only a matching plan revision, preserving absent and incomplete evidence."""
    if not plan or plan.get("thermal_context", {}).get("revision") != revision:
        return [], None, None
    flows = plan.get("expected_flows", [])
    problem = plan.get("input_snapshot", {}).get("problem", {})
    unmet_draw = _total_unmet_draw(flows, identity)
    work = next(
        (row for row in problem.get("thermal_work", []) if row["device_id"] == identity), None
    )
    return _planned_intervals(problem.get("intervals", []), flows, identity), unmet_draw, work


def _total_unmet_draw(flows, identity):
    """Sum historic unmet draw, retaining unknown if this device had no flow."""
    unmet = [
        result.get("unmet_draw_kwh", 0)
        for flow in flows
        for result in _device_results(flow, identity)
    ]
    return sum(unmet) if unmet else None


def _planned_intervals(intervals, flows, identity):
    """Match plan intervals and results strictly before returning the selected device evidence."""
    return [
        _boiler_interval(step, result)
        for step, flow in zip(intervals, flows, strict=True)
        for result in _device_results(flow, identity)
    ]


def _device_results(flow, identity):
    """Iterate evidence belonging to this device without deduplicating earlier records."""
    return (result for result in flow.get("thermal", []) if result["device_id"] == identity)


def _boiler_interval(step, result):
    """Use the plan's original start and duration for one planned operating sample."""
    return {
        "start": step["start"],
        "end": (instant(step["start"]) + timedelta(hours=step["duration_h"])).isoformat(),
        **{key: result[key] for key in ("power_w", "end_c", "shortfall_kwh")},
    }


def planned_buffer(plan, revision, identity):
    """Expose the matching archive's hydraulic mode, temperature and delivered heat."""
    if not plan or plan.get("thermal_context", {}).get("revision") != revision:
        return []
    intervals = plan.get("input_snapshot", {}).get("problem", {}).get("intervals", [])
    flows = plan.get("expected_flows", [])
    return [
        {
            "start": step["start"],
            "end": (instant(step["start"]) + timedelta(hours=step["duration_h"])).isoformat(),
            "power_w": result["power_w"],
            **result["buffer"],
        }
        for step, flow in zip(intervals, flows, strict=True)
        for result in _device_results(flow, identity)
        if result.get("buffer")
    ]


def actual_boiler(reading, now):
    """Expose the current physical measurement without substituting a planned value."""
    reading = fresh_reading(reading, now)
    if reading is None:
        return None
    return {field: reading[field] for field in ("id", "temperature_c", "power_w", "observed_at")}


def planned_boiler(plan, revision, identity):
    """Expose frozen forecast deficits, retaining unknown values when work is absent."""
    planned, unmet_draw, work = boiler_evidence(plan, revision, identity)
    return {
        "planned": planned,
        "unmet_draw_kwh": unmet_draw,
        "ending_target_c": work["terminal_c"] if work else None,
        "ending_stock_shortfall_kwh": _terminal_shortfall(work, planned),
        "comfort_shortfall_kwh": max((row["shortfall_kwh"] for row in planned), default=None),
    }


def _terminal_shortfall(work, planned):
    """Compare the final planned sample to the original stored terminal target."""
    if not work or not planned:
        return None
    return max(0, work["terminal_c"] - planned[-1]["end_c"]) * work["capacity_kwh_per_c"]


def room_status(application, reading, active):
    """Explain forecast-only operation and disclose the effective current preheat limit."""
    if application["kind"] != ApplicationKind.SPACE_HEATING:
        return {}
    sources = application["sources"]
    allows = any(source["allow_scheduling"] for source in sources)
    return {
        "actual": deepcopy(reading),
        "preheat_limit_c": reading["target_c"] + application["maximum_preheat_c"]
        if reading and allows
        else None,
        "planning_status": _room_status_text(sources, allows, reading, active),
    }


def _room_status_text(sources, allows, reading, active):
    """Explain the first applicable thermal admission or waiting condition."""
    if not allows:
        return "Forecast only"
    if len(sources) != 1:
        return "Forecast only. Active planning requires one independent heat source."
    if "full_load_power_w" not in sources[0]:
        return "Forecast only. Enter the heat source's electrical input at full load."
    if not reading:
        return "Waiting for a current thermostat target"
    if active:
        return "Included in planning"
    return "Waiting for validated thermal evidence or an unshared source"
