"""Deterministic self-consumption simulation, independent of prices and optimizer."""

from dataclasses import dataclass
from math import fsum
from typing import NamedTuple

from open_energy_planner.core.units import WATTS_PER_KW
from open_energy_planner.solar.calculation.model import SolarInverter

from .model import ENERGY_TOLERANCE_KWH


@dataclass
class _Converter:
    """Track one converter's remaining DC and signed AC energy in the interval."""

    inverter: SolarInverter
    duration_h: float
    dc: float
    ac: float

    @property
    def ac_limit(self):
        """Return the shared AC rating over this interval, in kWh."""
        return self.inverter.ac_limit_w * self.duration_h / WATTS_PER_KW


class _ChargeSpace(NamedTuple):
    """Keep terminal stock room, charge rating and already allocated charge together."""

    room: float
    limit: float
    charge: float


def dispatch(problem, step, stored):
    """Follow household demand with stable battery ordering and actual shared AC/DC limits.

    PV remains enabled at negative prices. Absorb local DC clipping first, then
    surplus production, and discharge only against household deficits. This is a
    counterfactual simulation, never a command or a second price optimizer.
    """
    converters = _initial_solar_supply(problem, step)
    surplus = fsum(converter.ac for converter in converters.values()) - step.load_kwh
    states, wear = dict(stored), 0.0
    flows = {}
    for unit in sorted(problem.batteries, key=lambda battery_unit: battery_unit.device_id):
        battery, converter = unit.battery, converters[unit.inverter_id]
        old = states[unit.device_id]
        charge, discharge, surplus = _dispatch_battery(unit, converter, old, surplus)
        states[unit.device_id] = (
            old + charge * battery.charge_efficiency - discharge / battery.discharge_efficiency
        )
        wear += discharge / battery.discharge_efficiency * battery.wear_cost_per_kwh
        flows[unit.device_id] = {
            "charge_kwh": charge,
            "discharge_kwh": discharge,
            "end_kwh": states[unit.device_id],
        }
    imported, exported = _reference_grid_exchange(problem, step, surplus)
    return {
        "import_kwh": imported,
        "export_kwh": exported,
        "wear": wear,
        "stored": states,
        "batteries": flows,
        "inverters": [
            {
                "inverter_id": key,
                "import_kwh": max(0, -converter.ac),
                "export_kwh": max(0, converter.ac),
            }
            for key, converter in converters.items()
        ],
        "solar": _solar_production(problem, step, converters, flows),
    }


def _dispatch_battery(unit, converter, old, surplus):
    """Use one battery's physical room and the shared converter's remaining capacity."""
    battery = unit.battery
    duration = converter.duration_h
    if not -ENERGY_TOLERANCE_KWH <= old <= battery.capacity_kwh + ENERGY_TOLERANCE_KWH:
        raise ValueError("Reference battery state outside capacity")
    room = max(0, battery.capacity_kwh - old) / battery.charge_efficiency
    charge_limit = battery.charge_limit_w * duration / WATTS_PER_KW
    # Local clipping never reached the AC bus. Storing it sacrifices no load supply.
    inverter = converter.inverter
    clipped = (
        max(0, converter.dc - max(0, converter.ac) / inverter.efficiency) if inverter.hybrid else 0
    )
    direct = min(room, charge_limit, clipped * unit.dc_efficiency)
    converter.dc -= direct / unit.dc_efficiency
    room -= direct
    charge_limit -= direct
    charge, discharge = direct, 0.0
    if surplus > 0 and room > 0:
        charge, surplus = _charge_surplus(
            unit, converter, surplus, _ChargeSpace(room, charge_limit, charge)
        )
    elif surplus < 0 and not charge:
        discharge, supplied = _discharge_deficit(unit, converter, old, surplus)
        converter.ac += supplied
        surplus += supplied
    return charge, discharge, surplus


def _reference_grid_exchange(problem, step, surplus):
    """Convert net AC energy into valid import and export for the reference interval."""
    imported, exported = max(0, -surplus), max(0, surplus)
    if (
        imported
        > problem.grid_import_limit_w * step.duration_h / WATTS_PER_KW + ENERGY_TOLERANCE_KWH
        or exported
        > problem.grid_export_limit_w * step.duration_h / WATTS_PER_KW + ENERGY_TOLERANCE_KWH
    ):
        raise ValueError("Uncontrolled reference exceeds configured grid limit")
    return imported, exported


def _initial_solar_supply(problem, step):
    """Allocate available PV to converters and cap their initial AC output."""
    converters = {}
    for inverter in problem.inverters:
        available = fsum(
            dict(step.pv_sources)[source.source_id]
            for source in problem.pv_sources
            if source.inverter_id == inverter.inverter_id
        )
        limit = inverter.ac_limit_w * step.duration_h / WATTS_PER_KW
        initial_ac = min(available * inverter.efficiency, limit)
        converters[inverter.inverter_id] = _Converter(
            inverter, step.duration_h, available, initial_ac
        )
    return converters


def _discharge_deficit(unit, converter, stored, surplus):
    """Cover the remaining household deficit within battery and converter limits."""
    battery = unit.battery
    conversion = unit.dc_efficiency * converter.inverter.efficiency
    headroom = max(0, converter.ac_limit - converter.ac)
    discharge = min(
        max(0, stored - battery.minimum_kwh) * battery.discharge_efficiency,
        battery.discharge_limit_w * converter.duration_h / WATTS_PER_KW,
        min(-surplus, headroom) / conversion,
    )
    return discharge, discharge * conversion


def _charge_surplus(unit, converter, surplus, allowance):
    """Charge from local DC first, then through remaining shared AC capacity."""
    room, charge_limit, charge = allowance
    inverter = converter.inverter
    conversion = unit.dc_efficiency * inverter.efficiency
    if inverter.hybrid and converter.dc > 0:
        extra = min(
            room,
            charge_limit,
            surplus * unit.dc_efficiency / inverter.efficiency,
            converter.ac * unit.dc_efficiency / inverter.efficiency,
        )
        reduction = extra / unit.dc_efficiency * inverter.efficiency
        converter.dc -= extra / unit.dc_efficiency
    else:
        extra, reduction = _bus_charge(converter, surplus, conversion, (room, charge_limit))
    converter.ac -= reduction
    charge += extra
    surplus -= reduction
    room -= extra
    charge_limit -= extra
    # Remaining surplus from another inverter can use the same AC rating.
    if min(surplus, room, charge_limit) > 0 and converter.ac <= 0:
        extra, reduction = _bus_charge(converter, surplus, conversion, (room, charge_limit))
        charge += extra
        converter.ac -= reduction
        surplus -= reduction
    return charge, surplus


def _bus_charge(converter, surplus, conversion, bounds):
    """Translate the remaining AC headroom to a terminal charge and associated AC use."""
    room, charge_limit = bounds
    headroom = max(0, converter.ac_limit - abs(converter.ac))
    extra = min(room, charge_limit, min(surplus, headroom) * conversion)
    return extra, extra / conversion


def _solar_production(problem, step, converters, flows):
    """Allocate physically used PV to sources in stable inverter/source order."""
    solar_production_by_source = {}
    available_solar = dict(step.pv_sources)
    for key, converter in converters.items():
        fraction = _used_solar_fraction(problem, converter, available_solar, flows)
        for source in problem.pv_sources:
            if source.inverter_id == key:
                solar_production_by_source[source.source_id] = (
                    available_solar[source.source_id] * fraction
                )
    return [
        {"source_id": source_id, "used_kwh": production_kwh}
        for source_id, production_kwh in solar_production_by_source.items()
    ]


def _used_solar_fraction(problem, converter, available_solar, flows):
    """Resolve the converter's used PV from its AC balance and terminals."""
    inverter = converter.inverter
    key = inverter.inverter_id
    available = fsum(
        available_solar[source.source_id]
        for source in problem.pv_sources
        if source.inverter_id == key
    )
    terminal_use = fsum(
        flows[unit.device_id]["charge_kwh"] / unit.dc_efficiency
        - flows[unit.device_id]["discharge_kwh"] * unit.dc_efficiency
        for unit in problem.batteries
        if unit.inverter_id == key
    )
    solar_production = (
        max(0, converter.ac) / inverter.efficiency
        - max(0, -converter.ac) * inverter.efficiency
        + terminal_use
    )
    # Proportional clipping describes simulated production, not measured source provenance.
    return min(1, max(0, solar_production / available)) if available > 0 else 0
