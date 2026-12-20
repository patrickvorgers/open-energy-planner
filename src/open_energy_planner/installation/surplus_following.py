"""Select one conservative charge-only follower using the validated original forecast."""

from math import floor

from open_energy_planner.core.units import WATTS_PER_KW

from .soc_limits import direction_caps

ENERGY_TOLERANCE_KWH = 1e-7


def _saturated_charge(unit, flow, fixed_w):
    """Prove that extra DC charging would violate a directional or storage ceiling."""
    if fixed_w >= 0:
        return False
    battery = unit.battery
    ceiling = battery.charging_limit_kwh
    if flow.end_kwh >= ceiling - ENERGY_TOLERANCE_KWH:
        return True
    if not unit.charge_soc_limits:
        return -fixed_w >= floor(battery.charge_limit_w)
    cap = max(direction_caps(unit, flow.end_kwh, ENERGY_TOLERANCE_KWH, charging=True), default=0)
    if not cap:
        return False
    return -fixed_w >= cap


def _scheduled_energy_margin(problem, flows, unit):
    """Find the smallest stock slack with no extra charging or lost terminal value."""
    battery = unit.battery
    margin = battery.capacity_kwh
    for interval, flow in zip(problem.intervals, flows, strict=True):
        battery_flow = next(item for item in flow.batteries if item.device_id == unit.device_id)
        available = battery_flow.end_kwh - battery.minimum_kwh
        power = round(battery_flow.discharge_kwh * WATTS_PER_KW / interval.duration_h)
        if power and unit.discharge_soc_limits:
            minimum_end = next(
                (
                    battery.capacity_kwh - end
                    for _, end, cap in reversed(unit.soc_bands(charging=False))
                    if cap >= power
                ),
                battery_flow.end_kwh,
            )
            available = min(available, battery_flow.end_kwh - minimum_end)
        margin = min(margin, available)
    for valuation in problem.terminal_valuations:
        if valuation.device_id == unit.device_id and valuation.rate:
            margin = min(
                margin, battery_flow.end_kwh - valuation.reserve_kwh - valuation.usable_kwh
            )
    return margin


def _surplus_candidate(problem, flows, step, unit):
    """Check current permission, binding charge cap and enough stock after a total miss."""
    if (
        not unit.can_follow_grid
        or unit.calibration_charge
        or unit.calibration_hold_until
        or unit.calibration_due_at is not None
    ):
        return False
    flow = flows[0]
    target = step["devices"][unit.device_id]
    battery_flow = next(item for item in flow.batteries if item.device_id == unit.device_id)
    if not _saturated_charge(unit, battery_flow, target["power_w"]):
        return False
    lost = battery_flow.charge_kwh * unit.battery.charge_efficiency
    return _scheduled_energy_margin(problem, flows, unit) >= lost + ENERGY_TOLERANCE_KWH


def mark_solar_surplus_step(problem, flows, steps, *, grid_margin_w):
    """Enable a single follower in the first unsplit interval and retain its fixed fallback."""
    interval, flow, step = problem.intervals[0], flows[0], steps[0]
    if step["grid_control_mode"] != "inactive" or interval.buy_price <= 0 or problem.ere_credits:
        return
    if (
        flow.grid_export <= grid_margin_w * interval.duration_h / WATTS_PER_KW
        or flow.grid_import > ENERGY_TOLERANCE_KWH
        or not any(source.used_kwh > ENERGY_TOLERANCE_KWH for source in flow.solar)
        or any(battery.discharge_kwh > ENERGY_TOLERANCE_KWH for battery in flow.batteries)
    ):
        return
    if len(problem.intervals) > 1 and step["end"] != problem.intervals[1].start.isoformat():
        return
    for unit in sorted(problem.batteries, key=lambda item: item.device_id):
        if _surplus_candidate(problem, flows, step, unit):
            target = step["devices"][unit.device_id]
            target["fallback_power_w"] = target["power_w"]
            target["power_w"] = None
            target["mode"] = "follow_grid_target"
            step["grid_control_mode"] = "solar_surplus"
            return


def fixed_solar_surplus_fallback(step):
    """Restore the validated ordinary command for older peers or newer lower SoC."""
    if step.get("grid_control_mode") != "solar_surplus":
        return
    for target in step["devices"].values():
        if "fallback_power_w" in target:
            target["power_w"] = target.pop("fallback_power_w")
            target["mode"] = "fixed_power"
    step["grid_control_mode"] = "inactive"


def preserve_surplus_authority(document, original, current):
    """Use fixed power when a newer measurement invalidates the available-stock proof."""
    if original is None or current is None or not document.get("steps"):
        return
    step = document["steps"][0]
    if step.get("grid_control_mode") != "solar_surplus":
        return
    follower = next(key for key, target in step["devices"].items() if "fallback_power_w" in target)
    before = next(
        unit.battery.initial_kwh
        for unit in original.problem.batteries
        if unit.device_id == follower
    )
    measured = next(
        (
            unit.battery.initial_kwh
            for unit in current.problem.batteries
            if unit.device_id == follower
        ),
        None,
    )
    if measured is None or measured < before - ENERGY_TOLERANCE_KWH:
        fixed_solar_surplus_fallback(step)
