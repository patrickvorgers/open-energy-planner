"""Couple a calibrated room and a water buffer through one shared heat pump."""

from dataclasses import dataclass
from math import exp, expm1

from open_energy_planner.appliances.thermal.model import (
    BUFFER_MINIMUM_DELIVERY_W,
    BufferFlow,
    BufferMode,
    active_hours,
)
from open_energy_planner.core.units import SECONDS_PER_MINUTE, WATTS_PER_KW
from open_energy_planner.planning_policy import FINE_INTERVAL_MINUTES


@dataclass(frozen=True)
class _Quarter:
    """Control expressions shared across every billing segment of a quarter."""

    direct: object
    charge: object
    use: object
    delivery: object


def _quarter(native, work, controls, start):
    """Admit one mutually exclusive mode and conserve combined source capacity."""
    if start < work.ready_at:
        return _Quarter(0, 0, 0, 0)
    key = int(start.timestamp()) // (FINE_INTERVAL_MINUTES * SECONDS_PER_MINUTE)
    if key not in controls:
        direct, charge, use = (native.addBinary() for _ in range(3))
        delivery = native.addVariable(lb=0, ub=work.buffer.delivery_w)
        native.addConstr(direct + charge + use <= 1)
        native.addConstr(delivery <= work.buffer.delivery_w * use)
        native.addConstr(delivery >= BUFFER_MINIMUM_DELIVERY_W * use)
        controls[key] = _Quarter(direct, charge, use, delivery)
    return controls[key]


def _advance_heat(previous, ambient, capacity, loss, hours, heat):
    """Advance a lumped temperature over an interval with constant heat input."""
    exponent = loss * hours / (WATTS_PER_KW * capacity)
    weight = -expm1(-exponent) / exponent if exponent else 1.0
    return ambient + (previous - ambient) * exp(-exponent) + weight * heat / capacity


def declare_buffer(context, binding, work, intervals):
    """Bind the physical store to the existing room's comfort and electrical ports."""
    native, buffer = context.native, work.buffer
    water = context.variables(binding, "buffer_temperature", lb=0, ub=buffer.maximum_c)
    room, deficits = binding.variables["temperature"], binding.variables["shortfall"]
    previous_water, previous_room = buffer.initial_c, work.initial_c
    controls, segments = {}, []
    for index, step in enumerate(intervals):
        hours = active_hours(work, step)
        start = max(step.start, work.state_at or step.start)
        control = _quarter(native, work, controls, start) if hours else _Quarter(0, 0, 0, 0)
        electrical_w = work.heater_w * control.direct + buffer.charge_w * control.charge
        delivered = control.delivery * hours / WATTS_PER_KW
        charge_heat = buffer.charge_cop * buffer.charge_w * control.charge * hours / WATTS_PER_KW
        native.addConstr(
            water[index]
            == _advance_heat(
                previous_water,
                buffer.ambient_c,
                buffer.capacity_kwh_per_c,
                buffer.loss_w_per_c,
                hours,
                charge_heat - delivered,
            )
        )
        # Quarter controls must remain executable at both ends of each segment.
        if not isinstance(control.use, int):
            native.addConstr(room[index] + work.maximum_c * (1 - control.charge) >= work.minimum_c)
            native.addConstr(
                previous_room + work.maximum_c * (1 - control.charge) >= work.minimum_c
            )
            native.addConstr(
                water[index] + buffer.maximum_c * (1 - control.use) >= buffer.minimum_c
            )
            native.addConstr(
                previous_water + buffer.maximum_c * (1 - control.use) >= buffer.minimum_c
            )
        equivalent_room_heat = (
            work.heater_w * control.direct * hours / WATTS_PER_KW + delivered / buffer.direct_cop
        )
        native.addConstr(
            room[index]
            == _advance_heat(
                previous_room,
                work.ambient_for(index),
                work.capacity_kwh_per_c,
                work.loss_w_per_c,
                hours,
                equivalent_room_heat,
            )
        )
        native.addConstr(
            deficits[index] >= work.capacity_kwh_per_c * (work.minimum_c - room[index])
        )
        segments.append((electrical_w * hours / WATTS_PER_KW, electrical_w, control, delivered))
        previous_water, previous_room = water[index], room[index]
    ac, power, modes, delivered = zip(*segments, strict=True)
    binding.ports.update(
        buffer_end_c=water,
        buffer_modes=modes,
        buffer_delivered=delivered,
        ac=ac,
        power=power,
        unmet_draw=(0,) * len(intervals),
    )
    return previous_room


def buffer_flow(ports, index, value):
    """Detach the chosen command and physical quantities from the native solution."""
    control = ports["buffer_modes"][index]
    if value(control.charge) > 0.5:
        mode = BufferMode.CHARGE
    elif value(control.use) > 0.5:
        mode = BufferMode.USE
    else:
        mode = BufferMode.DIRECT
    return BufferFlow(
        mode, value(ports["buffer_end_c"][index]), value(ports["buffer_delivered"][index])
    )
