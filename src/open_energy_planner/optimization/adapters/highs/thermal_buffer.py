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
    """Control expressions shared by billing segments on one side of the dispatch boundary."""

    direct: object
    charge: object
    use: object
    delivery: object


def _quarter(native, work, controls, start):
    """Admit one mutually exclusive mode and conserve combined source capacity."""
    if start < work.ready_at:
        return _Quarter(0, 0, 0, 0)
    quarter = int(start.timestamp()) // (FINE_INTERVAL_MINUTES * SECONDS_PER_MINUTE)
    continuing = work.continuation_until is not None and start < work.continuation_until
    key = (quarter, continuing)
    if key not in controls:
        controls[key] = _new_quarter(native, work, continuing)
    return controls[key]


def _new_quarter(native, work, continuing):
    """Declare one control group and constrain early actuation to the accepted mode."""
    direct, charge, use = (native.addBinary() for _ in BufferMode)
    delivery = native.addVariable(lb=0, ub=work.buffer.delivery_w)
    native.addConstr(direct + charge + use <= 1)
    native.addConstr(delivery <= work.buffer.delivery_w * use)
    native.addConstr(delivery >= BUFFER_MINIMUM_DELIVERY_W * use)
    allowed = work.continuation_mode
    if continuing:
        other_controls = (
            control
            for mode, control in zip(BufferMode, (direct, charge, use), strict=True)
            if mode != allowed
        )
        native.addConstr(sum(other_controls) == 0)
    return _Quarter(direct, charge, use, delivery)


@dataclass(frozen=True)
class HeatStep:
    """Physical coefficients for one constant-input temperature step.

    ambient is in °C, capacity in kWh/°C, loss in W/°C, and hours is elapsed hours.
    """

    ambient: float
    capacity: float
    loss: float
    hours: float


def _advance_heat(previous, step, heat):
    """Advance a lumped temperature over an interval with constant heat input."""
    exponent = step.loss * step.hours / (WATTS_PER_KW * step.capacity)
    weight = -expm1(-exponent) / exponent if exponent else 1.0
    return step.ambient + (previous - step.ambient) * exp(-exponent) + weight * heat / step.capacity


@dataclass
class _BufferModel:
    """Native references shared while declaring the coupled buffer and room."""

    native: object
    work: object
    water: object
    room: object
    deficits: object
    controls: dict


def _restrict_buffer_states(model, index, control, previous):
    """Keep quarter controls executable at both ends of each segment."""
    previous_water, previous_room = previous
    work, buffer, native = model.work, model.work.buffer, model.native
    native.addConstr(model.room[index] + work.maximum_c * (1 - control.charge) >= work.minimum_c)
    native.addConstr(previous_room + work.maximum_c * (1 - control.charge) >= work.minimum_c)
    native.addConstr(model.water[index] + buffer.maximum_c * (1 - control.use) >= buffer.minimum_c)
    native.addConstr(previous_water + buffer.maximum_c * (1 - control.use) >= buffer.minimum_c)


def _declare_buffer_step(model, index, step, previous):
    """Declare one interval's water, room and shortfall constraints and return its segment."""
    work, buffer = model.work, model.work.buffer
    previous_water, previous_room = previous
    hours = active_hours(work, step)
    start = max(step.start, work.state_at or step.start)
    control = _quarter(model.native, work, model.controls, start) if hours else _Quarter(0, 0, 0, 0)
    electrical_w = work.heater_w * control.direct + buffer.charge_w * control.charge
    delivered = control.delivery * hours / WATTS_PER_KW
    charge_heat = buffer.charge_cop * buffer.charge_w * control.charge * hours / WATTS_PER_KW
    model.native.addConstr(
        model.water[index]
        == _advance_heat(
            previous_water,
            HeatStep(
                buffer.ambient_c,
                buffer.capacity_kwh_per_c,
                buffer.loss_w_per_c,
                hours,
            ),
            charge_heat - delivered,
        )
    )
    if not isinstance(control.use, int):
        _restrict_buffer_states(model, index, control, previous)
    equivalent_room_heat = (
        work.heater_w * control.direct * hours / WATTS_PER_KW + delivered / buffer.direct_cop
    )
    model.native.addConstr(
        model.room[index]
        == _advance_heat(
            previous_room,
            HeatStep(work.ambient_for(index), work.capacity_kwh_per_c, work.loss_w_per_c, hours),
            equivalent_room_heat,
        )
    )
    model.native.addConstr(
        model.deficits[index] >= work.capacity_kwh_per_c * (work.minimum_c - model.room[index])
    )
    segment = (electrical_w * hours / WATTS_PER_KW, electrical_w, control, delivered)
    return segment, (model.water[index], model.room[index])


def declare_buffer(context, binding, work, intervals):
    """Bind the physical store to the existing room's comfort and electrical ports."""
    native, buffer = context.native, work.buffer
    water = context.variables(binding, "buffer_temperature", lb=0, ub=buffer.maximum_c)
    room, deficits = binding.variables["temperature"], binding.variables["shortfall"]
    model = _BufferModel(native, work, water, room, deficits, {})
    previous = (buffer.initial_c, work.initial_c)
    segments = []
    for index, step in enumerate(intervals):
        segment, previous = _declare_buffer_step(model, index, step, previous)
        segments.append(segment)
    ac, power, modes, delivered = zip(*segments, strict=True)
    binding.ports.update(
        buffer_end_c=water,
        buffer_modes=modes,
        buffer_delivered=delivered,
        ac=ac,
        power=power,
        unmet_draw=(0,) * len(intervals),
    )
    return previous[1]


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
