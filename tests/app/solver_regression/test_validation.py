"""Deliberately corrupt current per-device candidates to exercise independent validation."""

from dataclasses import replace
from datetime import timedelta

import pytest

from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.domain import Battery, Costs, Status
from open_energy_planner.optimization.export_bonus import ExportBonus
from tests.app.solver_regression.cases import CORE, installation, intervals


@pytest.fixture
def plans(solver):
    """Solve only retained original cases before mutating actual current result contracts."""
    candidates = []
    for case in CORE:
        result = solver.solve(case.problem)
        assert result.status == Status.OPTIMAL
        validate(case.problem, result.plan)
        candidates.append(result.plan)
    return candidates


@pytest.mark.parametrize(
    ("mutation", "expected_issue"),
    [
        ("grid_limit", "Grid bound"),
        ("state", "Stored energy conservation"),
        ("missing_battery", "Battery identities"),
        ("nonfinite", "Grid bound"),
        ("negative_battery", "Finite battery energy"),
    ],
)
def test_corrupted_route_or_state_is_rejected(plans, mutation, expected_issue):
    """Reject forged grid exchange or battery energy using current physical records instead of retired routes."""
    plan = plans[0]
    flow = plan.flows[0]
    if mutation == "grid_limit":
        flow = replace(flow, grid_import=1.1)
    elif mutation == "missing_battery":
        flow = replace(flow, batteries=())
    elif mutation == "nonfinite":
        flow = replace(flow, grid_import=float("nan"))
    else:
        flow = replace(
            flow,
            batteries=(replace(flow.batteries[0], end_kwh=0.9 if mutation == "state" else -0.1),),
        )
    with pytest.raises(ValueError, match=expected_issue):
        validate(CORE[0].problem, replace(plan, flows=(flow, *plan.flows[1:])))


def test_physical_channel_identities_are_validated_before_the_grid_values(plans):
    """Report the missing configured battery before rejecting a nonfinite grid total."""
    plan = plans[0]
    flow = replace(plan.flows[0], batteries=(), grid_import=float("nan"))
    with pytest.raises(ValueError, match="^Battery identities$"):
        validate(CORE[0].problem, replace(plan, flows=(flow, *plan.flows[1:])))


def test_converter_clipping_flag_requires_a_boolean(plans):
    """Reject a numeric clipping flag even when both energy balances still close."""
    plan = plans[0]
    flow = plan.flows[0]
    first_inverter, *remaining_inverters = flow.inverters
    corrupted = replace(flow, inverters=(replace(first_inverter, clipping=0), *remaining_inverters))
    with pytest.raises(ValueError, match="^Converter bounds$"):
        validate(CORE[0].problem, replace(plan, flows=(corrupted, *plan.flows[1:])))


@pytest.mark.parametrize(
    "component", ["import_cost", "bonus_income", "wear_cost", "terminal_value", "objective"]
)
def test_corrupted_financial_component_is_rejected(plans, component):
    """A .01 forged financial component fails recomputation from authoritative current flows."""
    plan = plans[0]
    costs = replace(plan.costs, **{component: getattr(plan.costs, component) + 0.01})
    with pytest.raises(ValueError, match="Financial totals"):
        validate(CORE[0].problem, replace(plan, costs=costs))


def test_missing_interval_is_rejected(plans):
    """Removing one solved interval cannot become a complete publishable installation plan."""
    with pytest.raises(ValueError, match="Installation plan shape"):
        validate(CORE[0].problem, replace(plans[0], flows=plans[0].flows[:1]))


def test_partial_production_cannot_masquerade_as_on_off_control(solver):
    """Reject .6 kWh of undeclared clipping from an enabled source with 1 kWh available.

    With zero load and a sale rate of .1, the forged .4 kWh production/export
    earns .4 * .1 = .04. Matching cash/objective costs of -.04 isolate the PV
    control violation from AC conservation and financial-total checks.
    """
    problem = installation(intervals((0.2,), (0.1,), pv=1), can_curtail=True)
    plan = solver.solve(problem).plan
    validate(problem, plan)
    flow = plan.flows[0]
    forged = replace(
        flow,
        grid_export=0.4,
        solar=(replace(flow.solar[0], used_kwh=0.4),),
        inverters=(replace(flow.inverters[0], export_kwh=0.4),),
    )
    costs = Costs(0, 0.04, 0, 0, -0.04, 0, -0.04)
    with pytest.raises(ValueError, match="Undeclared PV clipping"):
        validate(problem, replace(plan, flows=(forged,), costs=costs))


def test_accept_reserve_recovery_and_clipped_export_across_bonus_reset(solver):
    """A 2 kWh battery recovers to 0.54 kWh with 0.29 kWh stored charge while export bonuses reset."""
    problem = installation(
        intervals((0.20, 0.07, 0.30), (0.03, 0.05, 0.11), pv=1.5),
        battery=Battery(2, 0.25, minimum_kwh=0.5, recover_reserve=True),
        battery_efficiency=0.95,
        pv_efficiency=0.9,
    )
    checkpoints = tuple(step.start + timedelta(hours=step.duration_h) for step in problem.intervals)
    bonus = ExportBonus(
        "protected-export",
        (0.03, 0.02, 0.04),
        (3, 3, 3),
        ("one", "one", "two"),
        0.5,
        prevent_battery_export=(True, True, True),
    )
    problem = replace(problem, export_bonuses=(bonus,), reserve_checkpoints=checkpoints)
    result = solver.solve(problem)
    assert result.status == Status.OPTIMAL
    first, second, third = result.plan.flows
    first_export = 1 - 0.29 / 0.95
    assert first.batteries[0].end_kwh == pytest.approx(0.54)
    assert first.inverters[0].clipping is True
    assert (first.grid_export, second.grid_export, third.grid_export) == pytest.approx(
        (first_export, 1, 1)
    )
    (settlement,) = result.plan.export_bonus_results
    assert settlement.counters_kwh == pytest.approx((0.5 + first_export, 1.5 + first_export, 1))
    costs = validate(problem, result.plan)
    assert costs.bonus_income == pytest.approx(first_export * 0.03 + 0.02 + 0.04)
    assert costs.cash_cost == pytest.approx(-(first_export * 0.06 + 0.05 + 0.11 + 0.02 + 0.04))

    carried_counter = replace(
        settlement, counters_kwh=(*settlement.counters_kwh[:2], 2.5 + first_export)
    )
    corrupted = replace(result.plan, export_bonus_results=(carried_counter,))
    with pytest.raises(ValueError, match="^Bonus settlement$"):
        validate(problem, corrupted)
