"""Independent joint planning scenarios with competing service constraints."""

from datetime import timedelta

import pytest

from open_energy_planner.appliances.cycles.model import ApplianceWork, CycleProfile
from open_energy_planner.appliances.ev.model import EVWork, refine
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
            True, 30, (0.5, 0.5, 0.5, 0), (0, 0.5, 0, 0), 0.5, 0.425, id="reserve-then-ev"
        ),
        pytest.param(
            False, 30, (0.5, 0, 0.5, 0), (0.5, 0, 0, 0), 0, 0.125, id="ev-uses-cheap-quarter"
        ),
        pytest.param(
            True, 15, (0.5, 0, 0.5, 0), (0, 0, 0, 0), 0.5, 0.125, id="ev-departure-unreachable"
        ),
    ],
)
def test_reserve_ev_and_non_interruptible_appliance_share_grid(
    solver, strategy, recover_reserve, departure_minutes, grid, ev, reserve, cash
):
    """Reserve, EV service and deadline govern whose 0.5 kWh can use each quarter."""
    problem = competing_loads(recover_reserve, departure_minutes)
    result = solver.solve(problem, SolveOptions(strategy=strategy))

    assert result.status == Status.OPTIMAL, result.stop_reason
    plan = result.plan
    costs = validate(problem, plan)
    assert costs.cash_cost == pytest.approx(cash, abs=1e-6)
    assert [flow.grid_import for flow in plan.flows] == pytest.approx(grid, abs=1e-6)
    assert all(flow.grid_export == 0 for flow in plan.flows)
    assert [flow.ev[0].stored_kwh for flow in plan.flows] == pytest.approx(ev, abs=1e-6)
    assert [flow.batteries[0].end_kwh for flow in plan.flows] == pytest.approx(
        [reserve] * 4, abs=1e-6
    )
    assert dict(plan.appliance_starts) == {"dishwasher-task": START + timedelta(minutes=30)}
