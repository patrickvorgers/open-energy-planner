"""Battery charge ceiling validation, solver behavior, validation and reference dispatch."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from open_energy_planner.installation.model import (
    BatteryState,
    Installation,
    InstallationProblem,
    InstalledBattery,
    PVUnit,
)
from open_energy_planner.installation.storage import parse
from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.optimization.domain import Battery, Interval, Status
from open_energy_planner.savings.reference import dispatch
from open_energy_planner.solar.calculation.model import SolarInverter
from tests.app.installation.support.problems import installation_problem

START = datetime(2026, 12, 17, tzinfo=UTC)


def test_installed_battery_maximum_soc_defaults_roundtrips_and_validates_bounds():
    """A new battery allows 100%, preserves old record shape and rejects impossible settings."""
    battery = InstalledBattery(
        "battery",
        "inverter",
        "sensor.soc",
        "sensor.power",
        2,
        2000,
        2000,
    )
    settings = Installation(
        "sensor.grid", 4000, 4000, (SolarInverter("inverter", 2000, 1),), (battery,)
    )
    assert battery.maximum_soc == 100
    assert "maximum_soc" not in settings.record()["batteries"][0]
    assert parse(json.loads(json.dumps(settings.record()))) == settings
    assert battery.state(50).charging_limit_kwh == pytest.approx(2)
    limited = replace(battery, maximum_soc=80)
    assert limited.state(50).charging_limit_kwh == pytest.approx(1.6)
    record = Installation(
        "sensor.grid", 4000, 4000, (SolarInverter("inverter", 2000, 1),), (limited,)
    )
    assert record.record()["batteries"][0]["maximum_soc"] == 80
    assert parse(json.loads(json.dumps(record.record()))) == record

    for invalid in (-1, 101, float("nan")):
        with pytest.raises(ValueError):
            replace(battery, maximum_soc=invalid)
    with pytest.raises(ValueError, match="Maximum state of charge must not be below minimum"):
        replace(battery, minimum_soc=60, maximum_soc=50)
    assert replace(battery, maximum_soc=99, calibration_enabled=True).maximum_soc == 99


def test_battery_domain_ceiling_is_optional_bounded_and_derived_from_capacity():
    """A missing ceiling follows capacity changes, while explicit invalid bounds are rejected."""
    battery = Battery(4, 1)
    assert battery.charging_limit_kwh == 4
    assert replace(battery, capacity_kwh=1).charging_limit_kwh == 1
    assert Battery(1, 0.5, maximum_kwh=0.8).charging_limit_kwh == 0.8
    with pytest.raises(ValueError, match="Invalid battery energy bounds"):
        Battery(1, 0, maximum_kwh=1.2)
    with pytest.raises(ValueError, match="Invalid battery energy bounds"):
        Battery(1, 0, minimum_kwh=0.6, maximum_kwh=0.5)


def test_planning_charges_only_to_the_configured_maximum_soc():
    """A 1 kWh battery limited to 80% buys exactly 0.8 kWh and never fills the remaining capacity."""
    inputs = installation_problem(
        (Interval(START, 1, -1, 0, 0, 0),),
        Battery(1, 0, charge_limit_w=1000, maximum_kwh=0.8),
    )
    result = HighsSolver().solve(inputs)
    assert result.status == Status.OPTIMAL
    validate(inputs, result.plan)
    flow = result.plan.flows[0].batteries[0]
    assert flow.charge_kwh == pytest.approx(0.8)
    assert flow.end_kwh == pytest.approx(0.8)


def test_measured_charge_above_maximum_discharges_then_recharges_only_to_the_ceiling():
    """Starting at 90% with an 80% ceiling discharges for load, then recharges no higher than 80%."""
    steps = (
        Interval(START, 1, 10, 0, 0.2, 0),
        Interval(START + timedelta(hours=1), 1, 1, 0, 0, 0),
        Interval(START + timedelta(hours=2), 1, 5, 0, 1, 0),
    )
    inputs = installation_problem(
        steps, Battery(1, 0.9, charge_limit_w=1000, discharge_limit_w=1000, maximum_kwh=0.8)
    )
    result = HighsSolver().solve(inputs)
    assert result.status == Status.OPTIMAL
    validate(inputs, result.plan)
    flows = [flow.batteries[0] for flow in result.plan.flows]
    assert [flow.end_kwh for flow in flows] == pytest.approx([0.7, 0.8, 0])
    assert flows[0].discharge_kwh == pytest.approx(0.2)
    assert flows[1].charge_kwh == pytest.approx(0.1)
    assert flows[2].discharge_kwh == pytest.approx(0.8)


def test_independent_validator_rejects_charging_above_the_maximum_soc():
    """The same plan that fills an unlimited battery fails when its configured ceiling is 80%."""
    inputs = installation_problem(
        (Interval(START, 1, -1, 0, 0, 0),), Battery(1, 0, charge_limit_w=1000)
    )
    plan = HighsSolver().solve(inputs).plan
    assert plan.flows[0].batteries[0].end_kwh == pytest.approx(1)
    limited = replace(
        inputs,
        batteries=(
            replace(
                inputs.batteries[0], battery=replace(inputs.batteries[0].battery, maximum_kwh=0.8)
            ),
        ),
    )
    with pytest.raises(ValueError, match="Battery maximum state of charge"):
        validate(limited, plan)


def test_active_calibration_may_charge_to_full_capacity_above_the_maximum_soc():
    """Calibration can reach 100% even when normal planning is limited to 80%."""
    base = installation_problem(
        (Interval(START, 1, -1, 0, 0, 0),),
        Battery(1, 0.7, charge_limit_w=1000, maximum_kwh=0.8),
    )
    inputs = replace(base, batteries=(replace(base.batteries[0], calibration_charge=True),))
    result = HighsSolver().solve(inputs)
    assert result.status == Status.OPTIMAL
    validate(inputs, result.plan)
    flow = result.plan.flows[0].batteries[0]
    assert flow.charge_kwh == pytest.approx(0.3)
    assert flow.end_kwh == pytest.approx(1)


def test_near_ceiling_battery_is_saturated_for_clipping():
    """A 0.7999 kWh battery with an 0.8 kWh ceiling cannot accept 1 W, so surplus PV clips."""
    steps = (Interval(START, 0.25, 0, 0, 0, 1.1, pv_sources=(("pv", 1.1),)),)
    unit = BatteryState(
        "battery",
        "inv",
        Battery(1, 0.7999, charge_limit_w=4000, discharge_limit_w=4000, maximum_kwh=0.8),
    )
    inputs = InstallationProblem(
        steps,
        (SolarInverter("inv", 4000, 1, True),),
        (unit,),
        (PVUnit("pv", "inv", False),),
        4000,
        4000,
    )
    result = HighsSolver().solve(inputs)
    assert result.status == Status.OPTIMAL, result
    validate(inputs, result.plan)
    flow = result.plan.flows[0]
    assert flow.batteries[0].charge_kwh == pytest.approx(0)
    assert flow.batteries[0].end_kwh == pytest.approx(0.7999, abs=1e-7)
    assert flow.inverters[0].clipping is True
    assert flow.grid_export == pytest.approx(1, abs=1e-6)


def test_self_consumption_reference_respects_the_maximum_soc():
    """Solar surplus stops charging at 0.8 kWh instead of the physical 1 kWh capacity."""
    inputs = installation_problem(
        (Interval(START, 1, 0, 0, 0, 1),),
        Battery(1, 0.7, charge_limit_w=1000, maximum_kwh=0.8),
    )
    charged = dispatch(inputs, inputs.intervals[0], {"battery": 0.7})
    assert charged["batteries"]["battery"]["charge_kwh"] == pytest.approx(0.1)
    assert charged["stored"]["battery"] == pytest.approx(0.8)


def test_installation_problem_enforces_the_battery_ceiling_in_terminal_valuation():
    """A terminal curve cannot exceed the usable energy below the configured charge ceiling."""
    battery = Battery(1, 0, charge_limit_w=1000, maximum_kwh=0.8)
    inputs = installation_problem((Interval(START, 1, 1, 0, 0, 0),), battery)
    assert isinstance(inputs, InstallationProblem)
    # Replacing the physical battery with a lower ceiling invalidates an oversized valuation.
    from open_energy_planner.installation.valuation import TerminalValuation

    curve = TerminalValuation(
        "battery",
        0,
        0.9,
        0.2,
        START,
        START + timedelta(hours=1),
        "post_horizon_prices",
    )
    with pytest.raises(ValueError, match="Terminal valuations must match all batteries"):
        replace(inputs, terminal_valuations=(curve,))
