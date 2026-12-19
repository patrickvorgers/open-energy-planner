"""Independent joint planning scenarios with competing service constraints."""

from dataclasses import replace
from datetime import timedelta

import pytest

from open_energy_planner.appliances.cycles.model import ApplianceWork, CycleProfile
from open_energy_planner.appliances.ev.model import EVWork, refine
from open_energy_planner.appliances.thermal.model import ThermalWork
from open_energy_planner.installation.model import BatteryState, InstallationProblem
from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.domain import Battery, SolveOptions, Status, Strategy
from open_energy_planner.solar.calculation.model import SolarInverter
from tests.app.solver_regression.cases import START, intervals


def competing_loads(recover_reserve, departure_minutes):
    """Give each device the same 0.5 kWh transfer at the hard 2 kW grid limit."""
    battery = Battery(
        1,
        0,
        minimum_kwh=0.5,
        charge_limit_w=2000,
        discharge_limit_w=0,
        recover_reserve=recover_reserve,
    )
    car = EVWork(
        "session",
        "point",
        "car",
        START,
        START + timedelta(minutes=departure_minutes),
        10,
        0,
        5,
        0,
        2000,
        "variable",
        ((2000, 100),),
    )
    appliance = ApplianceWork(
        "dishwasher-task",
        "sensor.dishwasher_energy",
        START,
        START + timedelta(minutes=50),
        CycleProfile((2000,)),
    )
    base = InstallationProblem(
        intervals((0.05, 0.60, 0.20, 0.01), (0,) * 4),
        (SolarInverter("inverter", 2000, 1),),
        (BatteryState("battery", "inverter", battery),),
        (),
        2000,
        2000,
        appliances=(appliance,),
    )
    return refine(base, (car,))


@pytest.mark.planner_scenario
@pytest.mark.parametrize("strategy", [Strategy.COST, Strategy.CONSUMPTION])
@pytest.mark.parametrize(
    ("recover_reserve", "departure_minutes", "grid", "ev", "reserve", "cash"),
    [
        pytest.param(
            True,
            30,
            (0.5, 0.5, 0.5, 0),
            (0, 0.48, 0, 0),
            (0.5, 0.52, 0.52, 0.52),
            0.425,
            id="reserve-then-ev",
        ),
        pytest.param(
            False,
            30,
            (0.5, 0, 0.5, 0),
            (0.5, 0, 0, 0),
            (0, 0, 0, 0),
            0.125,
            id="ev-uses-cheap-quarter",
        ),
        pytest.param(
            True,
            15,
            (0.5, 0.02, 0.5, 0),
            (0, 0, 0, 0),
            (0.5, 0.52, 0.52, 0.52),
            0.137,
            id="ev-departure-unreachable",
        ),
    ],
)
def test_reserve_ev_and_non_interruptible_appliance_share_grid(
    solver, strategy, recover_reserve, departure_minutes, grid, ev, reserve, cash
):
    """Reserve hysteresis, EV service and deadline govern whose 0.5 kWh can use each quarter.

    The 0.50 kWh reserve recovers to 0.52 kWh, using 0.02 kWh before the EV
    can receive its remaining 0.48 kWh. Three occupied quarters cost
    0.50 * (0.05 + 0.60 + 0.20) = EUR 0.425. When only the earliest EV
    departure is unreachable, the 0.02 kWh second-quarter recovery and 0.50 kWh
    third-quarter appliance cost 0.50 * 0.05 + 0.02 * 0.60 + 0.50 * 0.20
    = EUR 0.137. The respective service priorities are specified in
    design/PLANNER-SCENARIOS.md X02.
    """
    problem = competing_loads(recover_reserve, departure_minutes)
    result = solver.solve(problem, SolveOptions(strategy=strategy))

    assert result.status == Status.OPTIMAL, result.stop_reason
    plan = result.plan
    costs = validate(problem, plan)
    assert costs.cash_cost == pytest.approx(cash, abs=1e-6)
    assert [flow.grid_import for flow in plan.flows] == pytest.approx(grid, abs=1e-6)
    assert all(flow.grid_export == 0 for flow in plan.flows)
    assert [flow.ev[0].stored_kwh for flow in plan.flows] == pytest.approx(ev, abs=1e-6)
    assert [flow.batteries[0].end_kwh for flow in plan.flows] == pytest.approx(reserve, abs=1e-6)
    assert dict(plan.appliance_starts) == {"dishwasher-task": START + timedelta(minutes=30)}


@pytest.mark.planner_scenario
@pytest.mark.parametrize("strategy", [Strategy.COST, Strategy.CONSUMPTION])
def test_48_hour_multi_battery_ev_and_hot_water_priorities(solver, strategy):
    """Five congested quarters fill both hysteresis targets, serve the late EV and heat the tank.

    The 0.60 and 0.75 kWh reserves recover to 0.62 and 0.77 kWh. The first two
    quarters import 1 kWh toward the 1.04 kWh combined recovery, and quarter 3
    gives the first EV its remaining 0.46 kWh while completing the 0.04 kWh
    recovery shortfall. The full half-kWh imports cost
    0.50 * (0.50 + 0.60 + 0.70 + 0.80 + 0.02) = EUR 1.31.
    See the energy and deadline rationale in design/PLANNER-SCENARIOS.md X04.
    """
    prices = (0.50, 0.60, 0.70, 0.80) + (0.30,) * 96 + (0.02,) + (0.30,) * 91
    batteries = (
        BatteryState(
            "east",
            "east-inverter",
            Battery(
                1,
                0.1,
                minimum_kwh=0.6,
                charge_limit_w=2000,
                discharge_limit_w=0,
                recover_reserve=True,
            ),
        ),
        BatteryState(
            "west",
            "west-inverter",
            Battery(
                1,
                0.25,
                minimum_kwh=0.75,
                charge_limit_w=2000,
                discharge_limit_w=0,
                recover_reserve=True,
            ),
        ),
    )
    first = EVWork(
        "early",
        "east-point",
        "east-car",
        START,
        START + timedelta(minutes=45),
        10,
        0,
        5,
        0,
        2000,
        "variable",
        ((2000, 100),),
    )
    second = EVWork(
        "late",
        "west-point",
        "west-car",
        START,
        START + timedelta(hours=1),
        10,
        0,
        5,
        0,
        2000,
        "variable",
        ((2000, 100),),
    )
    tank = ThermalWork("tank", START, 35, 35, 40, 20, 0.1, 0, 2000, 1, (0,) * 192, 40)
    inputs = InstallationProblem(
        intervals(prices, (0,) * 192),
        (SolarInverter("east-inverter", 2000, 1), SolarInverter("west-inverter", 2000, 1)),
        batteries,
        (),
        2000,
        2000,
    )
    inputs = replace(refine(inputs, (first, second)), thermal_work=(tank,))
    result = solver.solve(inputs, SolveOptions(strategy=strategy))

    assert result.status == Status.OPTIMAL, result.stop_reason
    plan = result.plan
    assert validate(inputs, plan).cash_cost == pytest.approx(1.31, abs=1e-6)
    assert [index for index, flow in enumerate(plan.flows) if flow.grid_import > 1e-6] == [
        0,
        1,
        2,
        3,
        100,
    ]
    assert all(flow.grid_import <= 0.5 + 1e-6 for flow in plan.flows)
    assert sum(cell.end_kwh for cell in plan.flows[1].batteries) == pytest.approx(1.35)
    assert all(
        cell.end_kwh <= target + 1e-6
        for cell, target in zip(plan.flows[1].batteries, (0.62, 0.77), strict=True)
    )
    assert [cell.end_kwh for cell in plan.flows[2].batteries] == pytest.approx((0.62, 0.77))
    assert [flow.ev[0].stored_kwh for flow in plan.flows[2:4]] == pytest.approx((0.46, 0), abs=1e-6)
    assert [flow.ev[1].stored_kwh for flow in plan.flows[2:4]] == pytest.approx((0, 0.5), abs=1e-6)
    assert plan.flows[100].thermal[0].ac_kwh == pytest.approx(0.5)
    assert plan.flows[-1].thermal[0].end_c == pytest.approx(40)
