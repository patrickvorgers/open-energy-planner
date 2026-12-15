"""Verify a proposed buffer plan independently of its native solver model."""

from dataclasses import dataclass
from math import exp, isfinite

from open_energy_planner.appliances.thermal.model import BUFFER_MINIMUM_DELIVERY_W, BufferMode
from open_energy_planner.core.units import WATTS_PER_KW


@dataclass(frozen=True)
class BufferIntervalCheck:
    """Inputs for checking one active proposed buffer interval independently."""

    work: object
    row: object
    active: object
    before_room_c: float
    before_buffer_c: float
    tolerance: float


@dataclass(frozen=True)
class _HeatBalance:
    """Constant-rate heat balance inputs for one room or buffer."""

    previous_c: float
    ambient_c: float
    capacity_kwh_per_c: float
    loss_w_per_c: float
    hours: float
    heat_kwh: float


def _temperature(balance):
    """Reconstruct constant-rate heat balance, including the zero-loss limit."""
    decay_rate = balance.loss_w_per_c * balance.hours / (WATTS_PER_KW * balance.capacity_kwh_per_c)
    decay = exp(-decay_rate)
    factor = (1 - decay) / decay_rate if decay_rate > 1e-6 else 1 - decay_rate / 2
    return (
        balance.ambient_c
        + (balance.previous_c - balance.ambient_c) * decay
        + balance.heat_kwh / balance.capacity_kwh_per_c * factor
    )


def validate_buffer_interval(check):
    """Return the independently predicted temperatures after checking the chosen mode."""
    work, row = check.work, check.row
    buffer, result = work.buffer, row.buffer
    hours = check.active.duration_hours
    mode = _validated_buffer_result(work, row, hours, check.tolerance)
    charge = _validate_mode(check, mode)
    room_heat = (
        row.ac_kwh if mode is BufferMode.DIRECT else result.delivered_kwh / buffer.direct_cop
    )
    expected_buffer = _temperature(
        _HeatBalance(
            previous_c=check.before_buffer_c,
            ambient_c=buffer.ambient_c,
            capacity_kwh_per_c=buffer.capacity_kwh_per_c,
            loss_w_per_c=buffer.loss_w_per_c,
            hours=hours,
            heat_kwh=charge - result.delivered_kwh,
        )
    )
    if abs(expected_buffer - result.end_c) * buffer.capacity_kwh_per_c > check.tolerance:
        raise ValueError("Buffer heat balance")
    expected_room = _temperature(
        _HeatBalance(
            previous_c=check.before_room_c,
            ambient_c=work.ambient_for(check.active.index),
            capacity_kwh_per_c=work.capacity_kwh_per_c,
            loss_w_per_c=work.loss_w_per_c,
            hours=hours,
            heat_kwh=room_heat,
        )
    )
    _require_room_buffer_charge(check, mode, expected_room)
    return expected_room


def _validated_buffer_result(work, row, hours, tolerance):
    """Return the chosen mode after checking finite physical evidence and equipment limits."""
    buffer, result = work.buffer, row.buffer
    if result is None or any(
        type(item) not in (int, float) or not isfinite(item)
        for item in (result.end_c, result.delivered_kwh)
    ):
        raise ValueError("Buffer physical evidence")
    if not -tolerance <= result.end_c <= buffer.maximum_c + tolerance:
        raise ValueError("Buffer temperature limits")
    if (
        not -tolerance
        <= result.delivered_kwh
        <= buffer.delivery_w * hours / WATTS_PER_KW + tolerance
    ):
        raise ValueError("Buffer delivery limit")
    if row.unmet_draw_kwh != 0:
        raise ValueError("Buffer cannot claim an independent heat draw")
    try:
        return BufferMode(result.mode)
    except ValueError:
        raise ValueError("Invalid buffer mode") from None


def _require_room_buffer_charge(check, mode, expected_room):
    """Reject charging that would lower the room below its planning minimum."""
    work = check.work
    if (
        mode is BufferMode.CHARGE
        and min(check.before_room_c, expected_room) < work.minimum_c - check.tolerance
    ):
        raise ValueError("Buffer charging would take the room below its target")


def validate_idle_buffer(result, temperature, tolerance):
    """Inactive intervals carry only the unchanged buffer state and zero delivery."""
    if result is None or result.mode != BufferMode.DIRECT:
        raise ValueError("Buffer mode before state admission")
    if not abs(result.end_c - temperature) <= tolerance or result.delivered_kwh != 0:
        raise ValueError("Buffer physical evidence before state admission")


def _validate_mode(check, mode):
    """Check electrical provenance and prevent authorizing a cold or depleted buffer."""
    work, row, active = check.work, check.row, check.active
    buffer, result = work.buffer, row.buffer
    tolerance = check.tolerance
    if active.start < work.ready_at and (mode is not BufferMode.DIRECT or row.power_w > tolerance):
        raise ValueError("Buffer control before readiness")
    if mode is BufferMode.USE:
        _require_buffer_supply(check, buffer, result)
        return 0
    if abs(result.delivered_kwh) > tolerance:
        raise ValueError("Buffer delivery requires use mode")
    _require_mode_power(work, buffer, row, mode, tolerance)
    return buffer.charge_cop * row.ac_kwh if mode is BufferMode.CHARGE else 0


def _require_buffer_supply(check, buffer, result):
    """Require an idle compressor and enough stored temperature and heat for use mode."""
    row = check.row
    tolerance = check.tolerance
    if (
        abs(row.power_w) > tolerance
        or min(check.before_buffer_c, result.end_c) < buffer.minimum_c - tolerance
        or result.delivered_kwh + tolerance
        < BUFFER_MINIMUM_DELIVERY_W * check.active.duration_hours / WATTS_PER_KW
    ):
        raise ValueError("Buffer cannot supply this interval")


def _require_mode_power(work, buffer, row, mode, tolerance):
    """Require the measured compressor power that matches the selected non-use mode."""
    allowed = (buffer.charge_w,) if mode is BufferMode.CHARGE else (0, work.heater_w)
    if not any(abs(row.power_w - watts) <= tolerance for watts in allowed):
        raise ValueError("Buffer compressor power")
