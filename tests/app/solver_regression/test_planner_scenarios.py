"""Original compatible economics checked through the current production installation path."""

from dataclasses import replace
from fractions import Fraction

import pytest

from open_energy_planner.installation.commands import execution_document
from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.adapters.highs.replay import dispatch
from open_energy_planner.optimization.domain import Battery, Status
from open_energy_planner.optimization.export_bonus import ExportBonus
from tests.app.solver_regression.cases import CORE, START, installation, intervals


@pytest.mark.planner_scenario
@pytest.mark.parametrize("case", CORE, ids=lambda case: case.name)
def test_core_known_optimum(case, solver):
    """Keep S01/S02/S04's exact hand-derived costs, grid exchanges and terminal commands."""
    result = solver.solve(case.problem)
    assert result.status == Status.OPTIMAL
    assert result.stop_reason == "optimal"
    costs = validate(case.problem, result.plan)
    for actual, expected in (
        (costs.cash_cost, case.cash),
        (costs.terminal_value, case.terminal),
        (costs.objective, case.objective),
        (result.best_bound, case.objective),
    ):
        assert actual == pytest.approx(float(expected), abs=1e-6, rel=0)
    for index, (step, flow) in enumerate(
        zip(case.problem.intervals, result.plan.flows, strict=True)
    ):
        assert flow.grid_import == pytest.approx(case.imports[index], abs=1e-6)
        assert flow.grid_export == pytest.approx(case.exports[index], abs=1e-6)
        battery = flow.batteries[0]
        assert battery.end_kwh == pytest.approx(case.energy[index], abs=1e-6)
        power = (battery.discharge_kwh - battery.charge_kwh) * 1000 / step.duration_h
        assert power == pytest.approx(case.battery_power_w[index], abs=1e-6)


@pytest.mark.planner_scenario
@pytest.mark.parametrize(
    "charge_efficiency,discharge_efficiency,wear_cost_per_kwh,cash,energy,exported",
    [(0.8, 0.9, 0, "-0.168", 0.8, 0.72), (1, 1, 0.35, "0", 0, 0)],
)
def test_loss_and_wear_companions(
    solver, charge_efficiency, discharge_efficiency, wear_cost_per_kwh, cash, energy, exported
):
    """Keep 0.72*0.40-0.12=0.168 profit with losses, and idle when 0.35 wear exceeds 0.28 spread."""
    problem = installation(
        CORE[0].problem.intervals,
        battery=Battery(
            1,
            0,
            charge_efficiency=charge_efficiency,
            discharge_efficiency=discharge_efficiency,
            wear_cost_per_kwh=wear_cost_per_kwh,
        ),
    )
    result = solver.solve(problem)
    assert result.status == Status.OPTIMAL
    assert validate(problem, result.plan).cash_cost == pytest.approx(float(Fraction(cash)))
    assert result.plan.flows[0].batteries[0].end_kwh == pytest.approx(energy)
    assert result.plan.flows[1].grid_export == pytest.approx(exported)


@pytest.mark.planner_scenario
def test_equal_optima_do_not_require_a_particular_trace(solver):
    """Wear equal to the 0.28 spread makes zero objective optimal without choosing a tied flow trace."""
    problem = installation(CORE[0].problem.intervals, battery=Battery(1, 0, wear_cost_per_kwh=0.28))
    result = solver.solve(problem)
    assert result.status == Status.OPTIMAL
    assert validate(problem, result.plan).objective == pytest.approx(0)


@pytest.mark.planner_scenario
@pytest.mark.parametrize(
    "buy,can_curtail,cash,exports",
    [(0.20, True, "0.048", 0.60), (0.10, True, "0.040", 0), (0.10, False, "0.048", 0.60)],
)
def test_negative_export_price_respects_pv_capability(solver, buy, can_curtail, cash, exports):
    """Retain full PV costing 0.60*0.08=0.048 unless permitted shutdown replaces it for 0.40*0.10=0.040."""
    problem = installation(intervals((buy,), (-0.08,), pv=1, load=0.40), can_curtail=can_curtail)
    result = solver.solve(problem)
    assert result.status == Status.OPTIMAL
    assert validate(problem, result.plan).cash_cost == pytest.approx(float(Fraction(cash)))
    assert result.plan.flows[0].grid_export == pytest.approx(exports)


@pytest.mark.planner_scenario
def test_curtailment_requires_forecast_production_in_the_control_interval(solver):
    """Keep dark intervals enabled while allowing profitable daytime curtailment."""
    steps = intervals((0.2,) * 4, (-0.08, -0.08, -0.08, 0.1), pv=1)
    steps = (
        replace(steps[0], pv_kwh=0),
        replace(steps[1], pv_kwh=0, control_group="split"),
        replace(steps[2], control_group="split"),
        steps[3],
    )
    problem = installation(steps, battery=Battery(1, 1, minimum_kwh=1), can_curtail=True)
    result = solver.solve(problem)

    assert result.status == Status.OPTIMAL
    validate(problem, result.plan)
    assert [flow.solar[0].enabled for flow in result.plan.flows] == [True, False, False, True]
    assert [flow.grid_export for flow in result.plan.flows] == pytest.approx([0, 0, 0, 1])


@pytest.mark.planner_scenario
def test_negative_export_price_keeps_pv_available_for_useful_storage(solver):
    """Use available storage to avoid paying for export and later import."""
    steps = intervals((0.2, 0.3), (-0.08, -0.08), pv=1)
    steps = (steps[0], replace(steps[1], load_kwh=1, pv_kwh=0))
    problem = installation(steps, battery=Battery(1, 0), can_curtail=True)
    result = solver.solve(problem)

    assert result.status == Status.OPTIMAL
    assert validate(problem, result.plan).cash_cost == pytest.approx(0)
    first, second = result.plan.flows
    assert first.solar[0].enabled
    assert first.batteries[0].charge_kwh == pytest.approx(1)
    assert second.grid_import == pytest.approx(0)


def test_replay_keeps_a_frozen_off_command_when_realized_production_is_zero():
    """A published shutdown remains replayable even if no sun was realized."""
    problem = installation(intervals((0.2,), (-0.08,)), can_curtail=True)
    flow, _wear = dispatch(problem, problem.intervals[0], {}, {"pv": {"enabled": False}})

    assert flow.solar[0].enabled is False
    assert flow.solar[0].used_kwh == 0


@pytest.mark.planner_scenario
def test_terminal_value_prevents_the_horizon_end_dump(solver):
    """Removing S04's continuation value sells 1 kWh for 0.14 and leaves no stored energy."""
    problem = replace(CORE[-1].problem, terminal_valuations=())
    result = solver.solve(problem)
    assert result.status == Status.OPTIMAL
    assert validate(problem, result.plan).objective == pytest.approx(-0.14)
    assert result.plan.flows[1].grid_export == pytest.approx(1)
    assert result.plan.flows[-1].batteries[0].end_kwh == pytest.approx(0)


def test_infeasible_problem_has_no_publishable_candidate(solver):
    """The original 2-kWh demand cannot pass a 1-kWh grid quarter without storage or PV."""
    problem = installation(intervals((0.20,), (0.10,), load=2))
    result = solver.solve(problem)
    assert result.status == Status.INFEASIBLE
    assert result.plan is None


@pytest.mark.planner_scenario
@pytest.mark.parametrize("initial,cash,exports", [(2, "0", (0, 0)), (0, "-0.16", (1, 1))])
def test_remaining_bonus_budget(solver, initial, cash, exports):
    """The original spent/full extremes require only on/off PV: no exports or two profitable whole kWh."""
    problem = installation(intervals((0.20, 0.20), (-0.03, -0.07), pv=1), can_curtail=True)
    problem = replace(
        problem,
        export_bonuses=(ExportBonus("bonus", (0.13, 0.13), (2, 2), ("period", "period"), initial),),
    )
    result = solver.solve(problem)
    assert result.status == Status.OPTIMAL
    assert validate(problem, result.plan).cash_cost == pytest.approx(
        float(Fraction(cash)), abs=1e-6
    )
    assert tuple(flow.grid_export for flow in result.plan.flows) == pytest.approx(exports, abs=1e-6)


@pytest.mark.planner_scenario
def test_bonus_credit_is_chronological_even_with_forced_export(solver):
    """The original two forced PV exports consume .4 remaining quota first and produce -.072 cash."""
    problem = installation(intervals((0.20, 0.20), (-0.03, 0.05), pv=1))
    problem = replace(
        problem,
        export_bonuses=(ExportBonus("bonus", (0.13, 0.13), (2, 2), ("period", "period"), 1.6),),
    )
    result = solver.solve(problem)
    assert result.status == Status.OPTIMAL
    assert validate(problem, result.plan).cash_cost == pytest.approx(-0.072, abs=1e-6)
    assert result.plan.export_bonus_results[0].quota_kwh == pytest.approx((0.4, 0), abs=1e-6)


@pytest.mark.planner_scenario
@pytest.mark.parametrize("authorized", [True, False])
def test_corrected_pv_forecast_changes_curtailment_and_grid_following(solver, authorized):
    """Keep the reserve charge fixed, honor PV permission and follow the grid only when eligible.

    Use the before-and-after energy balance in design/PLANNER-SCENARIOS.md X06.
    """
    steps = intervals((0.3,) * 3, (-0.2,) * 3)
    steps = (
        replace(steps[0], pv_kwh=0.75),
        replace(steps[1], pv_kwh=1),
        steps[2],
    )
    problem = installation(
        steps,
        battery=Battery(
            0.5, 0, minimum_kwh=0.5, recover_reserve=True, charge_limit_w=2000, discharge_limit_w=0
        ),
        can_curtail=authorized,
    )
    problem = replace(problem, batteries=(replace(problem.batteries[0], can_follow_grid=True),))
    original = _forecast_command_document(solver, problem)
    first, exposed, _idle = original["steps"]
    assert first["devices"]["battery"] == {
        "kind": "battery",
        "mode": "fixed_power",
        "power_w": -2000,
        "dispatch": {
            "mode": "fixed_power",
            "objective": None,
            "charge_source": "surplus_only",
            "discharge_destination": "disabled",
            "charge_limit_w": 2000,
            "discharge_limit_w": 0,
        },
    }
    assert first["grid_control_mode"] == "inactive"
    assert exposed["grid_control_mode"] == ("zero_grid" if authorized else "inactive")
    if authorized:
        assert exposed["devices"]["pv"]["enabled"] is False
    else:
        assert "pv" not in exposed["devices"]
    assert original["independent_costs"]["cash_cost"] == pytest.approx(0.05 if authorized else 0.25)

    corrected_quarter = replace(
        problem.intervals[1], pv_kwh=0, pv_sources=(("pv", 0),), load_kwh=0.25
    )
    corrected = replace(
        problem, intervals=(problem.intervals[0], corrected_quarter, problem.intervals[2])
    )
    updated = _forecast_command_document(solver, corrected)
    first, import_step, idle = updated["steps"]
    assert first["devices"]["battery"]["power_w"] == -2000
    assert import_step["grid_control_mode"] == "inactive"
    assert idle["grid_control_mode"] == "zero_grid"
    assert idle["devices"]["battery"]["power_w"] is None
    if authorized:
        assert import_step["devices"]["pv"]["enabled"] is True
    else:
        assert "pv" not in import_step["devices"]
    assert updated["independent_costs"]["cash_cost"] == pytest.approx(0.125)


def _forecast_command_document(solver, problem):
    """Solve each forecast, independently check the flows and parse the real HA command document."""
    from custom_components.open_energy_planner.protocol import Plan
    from open_energy_planner.installation.commands import plan_document
    from open_energy_planner.synthetic import capture

    result = solver.solve(problem)
    assert result.status == Status.OPTIMAL, result.stop_reason
    snapshot = replace(capture(START), problem=problem)
    document = plan_document(snapshot, result, validate(problem, result.plan), START)
    assert len(
        Plan.parse(execution_document(document, explicit_battery_dispatch=True), "demo-1").steps
    ) == len(problem.intervals)
    return document


@pytest.mark.planner_scenario
@pytest.mark.parametrize(
    ("grid_limit", "exported", "terminal_dc"), [(4000, 1, 0.5), (8000, 1.176, 0.72)]
)
def test_export_bonus_counts_meter_energy_after_both_converter_paths(
    solver, grid_limit, exported, terminal_dc
):
    """Fixed PV and battery discharge share one AC meter with independently derived losses.

    The shared export limit and credited energy follow design/PLANNER-SCENARIOS.md X12.
    """
    problem = installation(
        intervals((0.3,), (0.1,), pv=0.75),
        battery=Battery(1, 0.8, charge_limit_w=0, discharge_efficiency=0.9),
        pv_efficiency=0.8,
        battery_efficiency=0.8,
        export_limit=grid_limit,
    )
    problem = replace(
        problem, export_bonuses=(ExportBonus("meter-bonus", (0.04,), (0.75,), ("period",), 0),)
    )
    result = solver.solve(problem)
    assert result.status == Status.OPTIMAL, result.stop_reason
    plan = result.plan
    costs = validate(problem, plan)
    [flow] = plan.flows
    [cell] = flow.batteries
    [bonus] = plan.export_bonus_results
    assert flow.grid_export == pytest.approx(exported, abs=1e-6)
    assert cell.discharge_kwh == pytest.approx(terminal_dc, abs=1e-6)
    assert cell.end_kwh == pytest.approx(0.8 - terminal_dc / 0.9, abs=1e-6)
    assert bonus.quota_kwh == pytest.approx((0.75,), abs=1e-6)
    assert bonus.counters_kwh == pytest.approx((exported,), abs=1e-6)
    assert costs.export_income == pytest.approx(exported * 0.1, abs=1e-6)
    assert costs.bonus_income == pytest.approx(0.03, abs=1e-6)


@pytest.mark.planner_scenario
def test_maximum_soc_caps_profitable_charging(solver):
    """An 80% ceiling charges 0.8 kWh at EUR 0.10 and buys 0.2 kWh at EUR 0.50.

    The independent cash cost is 0.8*0.10 + 0.2*0.50 = 0.18 EUR rather than 0.10 EUR
    for the full 1 kWh capacity. Check the exact quarter flows and whole-watt commands
    from design/PLANNER-SCENARIOS.md X14.
    """
    steps = intervals((0.10, 0.20, 0.50), (0.05, 0.05, 0.05))
    steps = tuple(replace(step, load_kwh=value) for step, value in zip(steps, (0, 0, 1)))
    problem = installation(steps, battery=Battery(1, 0, maximum_kwh=0.8))
    result = solver.solve(problem)
    assert result.status == Status.OPTIMAL
    costs = validate(problem, result.plan)
    assert costs.cash_cost == pytest.approx(0.18, abs=1e-6)
    flows = result.plan.flows
    assert [flow.grid_import for flow in flows] == pytest.approx([0.8, 0, 0.2], abs=1e-6)
    assert [flow.batteries[0].end_kwh for flow in flows] == pytest.approx([0.8, 0.8, 0], abs=1e-6)
    assert [
        (flow.batteries[0].discharge_kwh - flow.batteries[0].charge_kwh) * 1000 / step.duration_h
        for step, flow in zip(problem.intervals, flows, strict=True)
    ] == pytest.approx([-3200, 0, 3200], abs=1e-6)


@pytest.mark.planner_scenario
def test_measured_stock_above_maximum_soc_discharges_then_recharges_to_the_ceiling(solver):
    """A battery at 0.9 kWh with an 80% ceiling may discharge to 0.7 and recharge only to 0.8.

    Quarter 1 discharges 0.2 kWh into demand, quarter 2 buys 0.1 kWh at EUR 0.10,
    and quarter 3 discharges 0.8 kWh. The independent cash cost is 0.1*0.10 = 0.01 EUR.
    """
    steps = intervals((1.0, 0.10, 0.50), (0.05, 0.05, 0.05))
    steps = tuple(replace(step, load_kwh=value) for step, value in zip(steps, (0.2, 0, 0.8)))
    problem = installation(steps, battery=Battery(1, 0.9, maximum_kwh=0.8))
    result = solver.solve(problem)
    assert result.status == Status.OPTIMAL
    costs = validate(problem, result.plan)
    assert costs.cash_cost == pytest.approx(0.01, abs=1e-6)
    flows = result.plan.flows
    assert [flow.grid_import for flow in flows] == pytest.approx([0, 0.1, 0], abs=1e-6)
    assert [flow.batteries[0].end_kwh for flow in flows] == pytest.approx([0.7, 0.8, 0], abs=1e-6)
    assert [
        (flow.batteries[0].discharge_kwh - flow.batteries[0].charge_kwh) * 1000 / step.duration_h
        for step, flow in zip(problem.intervals, flows, strict=True)
    ] == pytest.approx([800, -400, 3200], abs=1e-6)


@pytest.mark.planner_scenario
def test_calibration_may_charge_above_the_maximum_soc(solver):
    """Periodic calibration can fill a 1 kWh battery even with an 80% normal ceiling.

    Starting at 0.7 kWh, calibration buys 0.3 kWh at EUR -1/kWh, giving an
    independent cash cost of -0.30 EUR and ending at 100% capacity.
    """
    problem = installation(
        intervals((-1, -1), (0, 0)),
        battery=Battery(1, 0.7, charge_limit_w=1000, maximum_kwh=0.8),
    )
    problem = replace(problem, batteries=(replace(problem.batteries[0], calibration_charge=True),))
    result = solver.solve(problem)
    assert result.status == Status.OPTIMAL
    costs = validate(problem, result.plan)
    assert costs.cash_cost == pytest.approx(-0.3, abs=1e-6)
    cells = [flow.batteries[0] for flow in result.plan.flows]
    assert [cell.charge_kwh for cell in cells] == pytest.approx([0.25, 0.05], abs=1e-6)
    assert [cell.end_kwh for cell in cells] == pytest.approx([0.95, 1], abs=1e-6)
