"""Select one conservative charge-only follower using the validated original forecast."""

from datetime import timedelta
from math import floor

from open_energy_planner.core.units import WATTS_PER_KW

from .soc_limits import direction_caps

ENERGY_TOLERANCE_KWH = 1e-7


def _saturated_charge(unit, flow, power_w):
    """Prove that extra DC charging would violate a directional or storage ceiling."""
    if power_w >= 0:
        return False
    battery = unit.battery
    if flow.end_kwh >= battery.charging_limit_kwh - ENERGY_TOLERANCE_KWH:
        return True
    if not unit.charge_soc_limits:
        return -power_w >= floor(battery.charge_limit_w)
    caps = direction_caps(unit, flow.end_kwh, ENERGY_TOLERANCE_KWH, charging=True)
    return bool(caps) and -power_w >= max(caps)


def _stock_floor(unit, discharge_w):
    """Leave enough end-of-interval stock for reserve and the scheduled discharge wattage."""
    battery = unit.battery
    if not discharge_w or not unit.discharge_soc_limits:
        return battery.minimum_kwh
    capacity = battery.capacity_kwh
    depletion = max(
        (end for _, end, cap in unit.soc_bands(charging=False) if cap >= discharge_w), default=0
    )
    return max(battery.minimum_kwh, capacity - depletion)


def _device_flow(flow, identity):
    """Read the unique battery flow from an already validated interval."""
    return next(item for item in flow.batteries if item.device_id == identity)


def _scheduled_energy_margin(problem, flows, unit):
    """Find the smallest stock slack with no extra charging or lost terminal value."""
    margin = unit.battery.capacity_kwh
    for interval, flow in zip(problem.intervals, flows, strict=True):
        battery_flow = _device_flow(flow, unit.device_id)
        power = round(battery_flow.discharge_kwh * WATTS_PER_KW / interval.duration_h)
        margin = min(margin, battery_flow.end_kwh - _stock_floor(unit, power))
    valued_stock = max(
        (
            valuation.reserve_kwh + valuation.usable_kwh
            for valuation in problem.terminal_valuations
            if valuation.device_id == unit.device_id and valuation.rate
        ),
        default=0,
    )
    return min(margin, battery_flow.end_kwh - valued_stock)


def _available_for_following(unit):
    """Keep calibration and batteries without the configured following permission on plan."""
    return unit.can_follow_grid and not (
        unit.calibration_charge
        or unit.calibration_hold_until
        or unit.calibration_due_at is not None
    )


def _surplus_candidate(problem, flows, step, unit):
    """Require a binding charge cap and enough stock after a total miss."""
    battery_flow = _device_flow(flows[0], unit.device_id)
    if not _saturated_charge(unit, battery_flow, step["devices"][unit.device_id]["power_w"]):
        return False
    lost = battery_flow.charge_kwh * unit.battery.charge_efficiency
    return _scheduled_energy_margin(problem, flows, unit) >= lost + ENERGY_TOLERANCE_KWH


def _has_pv_surplus(interval, flow, grid_margin_w):
    """Require positive net export from solar with no concurrent battery discharge."""
    return (
        flow.grid_export > grid_margin_w * interval.duration_h / WATTS_PER_KW
        and flow.grid_import <= ENERGY_TOLERANCE_KWH
        and any(source.used_kwh > ENERGY_TOLERANCE_KWH for source in flow.solar)
        and all(battery.discharge_kwh <= ENERGY_TOLERANCE_KWH for battery in flow.batteries)
    )


def _first_control_interval(problem, step):
    """Restrict the proof to one forecast interval with no merged or split command."""
    first = problem.intervals[0]
    end = first.start + timedelta(hours=first.duration_h)
    if step["end"] != end.isoformat():
        return False
    if first.control_group is None or len(problem.intervals) == 1:
        return True
    return first.control_group != problem.intervals[1].control_group


def mark_solar_surplus_step(problem, flows, steps, *, grid_margin_w):
    """Enable a single follower in the first unsplit interval and retain its fixed fallback."""
    interval, flow, step = problem.intervals[0], flows[0], steps[0]
    if step["grid_control_mode"] != "inactive" or interval.buy_price <= 0 or problem.ere_credits:
        return
    if _first_control_interval(problem, step) and _has_pv_surplus(interval, flow, grid_margin_w):
        _select_follower(problem, flows, step)


def _select_follower(problem, flows, step):
    """Apply the proposal once, in stable device order."""
    for unit in sorted(problem.batteries, key=lambda item: item.device_id):
        if _available_for_following(unit) and _surplus_candidate(problem, flows, step, unit):
            target = step["devices"][unit.device_id]
            target["fallback_power_w"] = target["power_w"]
            target["power_w"] = None
            target["mode"] = "follow_grid_target"
            step["grid_control_mode"] = "solar_surplus"
            return


def _follower(step):
    """Read the one charge-only command in a planner-owned surplus step."""
    return next(
        (identity, target)
        for identity, target in step["devices"].items()
        if "fallback_power_w" in target
    )


def project_solar_surplus(step, supported):
    """Project the typed follower when supported or retain the original fixed command."""
    if step.get("grid_control_mode") == "solar_surplus":
        if supported:
            _follower(step)[1]["mode"] = "follow_solar_surplus"
        else:
            _restore_fixed_command(step)


def _restore_fixed_command(step):
    """Restore the validated ordinary command for older peers or newer lower SoC."""
    _, target = _follower(step)
    target["power_w"] = target.pop("fallback_power_w")
    target["mode"] = "fixed_power"
    step["grid_control_mode"] = "inactive"


def _starting_stock(snapshot, identity):
    """Read stock from the selected battery if the snapshot still has it."""
    return next(
        (
            unit.battery.initial_kwh
            for unit in snapshot.problem.batteries
            if unit.device_id == identity
        ),
        None,
    )


def preserve_surplus_authority(document, original, current):
    """Use fixed power when a newer measurement invalidates the available-stock proof."""
    if original is None or current is None or not document.get("steps"):
        return
    step = document["steps"][0]
    if step.get("grid_control_mode") != "solar_surplus":
        return
    identity, _ = _follower(step)
    before = _starting_stock(original, identity)
    measured = _starting_stock(current, identity)
    if measured is None or before is None or measured < before - ENERGY_TOLERANCE_KWH:
        _restore_fixed_command(step)
