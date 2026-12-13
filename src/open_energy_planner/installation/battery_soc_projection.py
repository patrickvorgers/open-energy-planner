"""Project validated battery energy into a compact Home Assistant forecast."""

from datetime import datetime, timedelta
from math import isfinite

from open_energy_planner.core.units import FULL_SOC_PERCENT

MAX_BATTERY_SOC_POINTS = 1024


def battery_soc_projection(plan):
    """Derive optional chart data from the published flows and their original capacities."""
    try:
        problem = plan["input_snapshot"]["problem"]
        capacities = {
            unit["device_id"]: unit["battery"]["capacity_kwh"] for unit in problem["batteries"]
        }
        if not capacities:
            return None
        return _project_intervals(problem["intervals"], plan["expected_flows"], capacities)
    except (KeyError, TypeError, ValueError, OverflowError):
        # A retained plan may lack forecast evidence. Its commands remain usable.
        return None


def _project_intervals(intervals, flows, capacities):
    """Project the final stored energy of each control group."""
    samples = _control_samples(intervals, flows)
    if not 1 <= len(samples) <= MAX_BATTERY_SOC_POINTS:
        return None

    values = {device: [] for device in capacities}
    for _, batteries in samples:
        row = {battery["device_id"]: battery["end_kwh"] for battery in batteries}
        if row.keys() != capacities.keys():
            return None
        for device, stored in row.items():
            values[device].append(_percent(stored, capacities[device]))
    return {"ends": [end for end, _ in samples], "percent": values}


def _control_samples(intervals, flows):
    """Keep the final flow and timestamp for each control group."""
    samples = []
    previous_group = None
    for interval, flow in zip(intervals, flows, strict=True):
        end = datetime.fromisoformat(interval["start"]) + timedelta(hours=interval["duration_h"])
        group = interval.get("control_group")
        sample = (end.isoformat(), flow["batteries"])
        if samples and group is not None and group == previous_group:
            samples[-1] = sample
        else:
            samples.append(sample)
        previous_group = group
    return samples


def _percent(stored, capacity):
    """Convert stored kWh to percent, enclosing validated solver roundoff within the gauge."""
    if not (isfinite(stored) and isfinite(capacity) and capacity > 0):
        raise ValueError("Invalid planned battery energy or capacity")
    return round(min(FULL_SOC_PERCENT, max(0, stored / capacity * FULL_SOC_PERCENT)), 2)
