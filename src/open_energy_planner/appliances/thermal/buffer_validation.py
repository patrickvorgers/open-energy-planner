"""Verify a proposed buffer plan independently of its native solver model."""

from math import exp, isfinite

from open_energy_planner.appliances.thermal.model import BUFFER_MINIMUM_DELIVERY_W, BufferMode
from open_energy_planner.core.units import WATTS_PER_KW


def _temperature(previous, ambient, capacity, loss, hours, heat):
    """Reconstruct constant-rate heat balance, including the zero-loss limit."""
    decay_rate = loss * hours / (WATTS_PER_KW * capacity)
    decay = exp(-decay_rate)
    factor = (1 - decay) / decay_rate if decay_rate > 1e-6 else 1 - decay_rate / 2
    return ambient + (previous - ambient) * decay + heat / capacity * factor


def validate_buffer_interval(work, row, active, before_room, before_buffer, tolerance):
    """Return the independently predicted temperatures after checking the chosen mode."""
    buffer, result = work.buffer, row.buffer
    hours = active.duration_hours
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
        mode = BufferMode(result.mode)
    except ValueError:
        raise ValueError("Invalid buffer mode") from None
    charge = _validate_mode(work, row, active, before_buffer, mode, tolerance)
    room_heat = (
        row.ac_kwh if mode is BufferMode.DIRECT else result.delivered_kwh / buffer.direct_cop
    )
    expected_buffer = _temperature(
        before_buffer,
        buffer.ambient_c,
        buffer.capacity_kwh_per_c,
        buffer.loss_w_per_c,
        hours,
        charge - result.delivered_kwh,
    )
    if abs(expected_buffer - result.end_c) * buffer.capacity_kwh_per_c > tolerance:
        raise ValueError("Buffer heat balance")
    expected_room = _temperature(
        before_room,
        work.ambient_for(active.index),
        work.capacity_kwh_per_c,
        work.loss_w_per_c,
        hours,
        room_heat,
    )
    if mode is BufferMode.CHARGE and min(before_room, expected_room) < work.minimum_c - tolerance:
        raise ValueError("Buffer charging would take the room below its target")
    return expected_room


def validate_idle_buffer(result, temperature, tolerance):
    """Inactive intervals carry only the unchanged buffer state and zero delivery."""
    if result is None or result.mode != BufferMode.DIRECT:
        raise ValueError("Buffer mode before state admission")
    if not abs(result.end_c - temperature) <= tolerance or result.delivered_kwh != 0:
        raise ValueError("Buffer physical evidence before state admission")


def _validate_mode(work, row, active, before, mode, tolerance):
    """Check electrical provenance and prevent authorizing a cold or depleted buffer."""
    buffer, result = work.buffer, row.buffer
    if active.start < work.ready_at and (mode is not BufferMode.DIRECT or row.power_w > tolerance):
        raise ValueError("Buffer control before readiness")
    if mode is BufferMode.USE:
        if (
            abs(row.power_w) > tolerance
            or min(before, result.end_c) < buffer.minimum_c - tolerance
            or result.delivered_kwh + tolerance
            < BUFFER_MINIMUM_DELIVERY_W * active.duration_hours / WATTS_PER_KW
        ):
            raise ValueError("Buffer cannot supply this interval")
        return 0
    if abs(result.delivered_kwh) > tolerance:
        raise ValueError("Buffer delivery requires use mode")
    allowed = (buffer.charge_w,) if mode is BufferMode.CHARGE else (0, work.heater_w)
    if not any(abs(row.power_w - watts) <= tolerance for watts in allowed):
        raise ValueError("Buffer compressor power")
    return buffer.charge_cop * row.ac_kwh if mode is BufferMode.CHARGE else 0
