"""Independent expected reference arithmetic and replay invariants for the plan explanation UI."""

import json
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import timedelta

import pytest

from open_energy_planner.installation.model import PVUnit
from open_energy_planner.savings.forecast import comparison
from open_energy_planner.savings.scenarios import scenario, scenarios
from open_energy_planner.solar.calculation.model import InverterStage
from tests.app.savings.support.scenarios import problem


def plan_document(physics):
    """Retain a zero-cash EMS expectation with unchanged stock, without invoking any optimizer."""
    return {
        "input_snapshot": {
            "problem": json.loads(
                json.dumps(asdict(physics), default=lambda value: value.isoformat())
            )
        },
        "independent_costs": {
            "cash_cost": 0,
            "terminal_value": 0.4 if physics.batteries else 0,
            "import_cost": 0,
            "export_income": 0,
            "bonus_income": 0,
            "wear_cost": 0,
        },
    }


def test_scenario_reuse_is_detached_invalidated_and_joins_concurrent_reads(monkeypatch):
    """One frozen request computes once. Changed stock, content and a new app cannot reuse stale bars."""
    from concurrent.futures import ThreadPoolExecutor

    from open_energy_planner.savings import scenarios as module

    plan = plan_document(problem())
    reference = comparison(plan)
    calls = []
    dispatch = module.dispatch

    def counted(*arguments):
        """Observe actual replay work while retaining all physics validation."""
        calls.append(1)
        return dispatch(*arguments)

    monkeypatch.setattr(module, "dispatch", counted)
    views = module.ScenarioViews()
    with ThreadPoolExecutor(max_workers=4) as workers:
        results = list(workers.map(lambda _: views.read(plan, reference), range(4)))
    assert len(calls) == 1
    assert all(result == results[0] for result in results)
    results[0]["self_consumption"]["chart"]["expected_flows"][0]["grid_import"] = 999
    assert (
        views.read(plan, reference)["self_consumption"]["chart"]["expected_flows"][0]["grid_import"]
        == 0
    )
    reference["reference"][0]["import_kwh"] = 99
    assert "issue" in views.read(plan, reference)["self_consumption"]
    assert len(calls) == 2
    reference = comparison(plan)
    changed = deepcopy(plan)
    changed["input_snapshot"]["problem"]["batteries"][0]["battery"]["initial_kwh"] = 0
    result = views.read(changed, comparison(changed))
    assert result["self_consumption"]["chart"]["expected_flows"][0]["grid_import"] == 1
    assert len(calls) == 3
    module.ScenarioViews().read(plan, reference)
    assert len(calls) == 4


def test_fresh_no_battery_comparison_is_not_dispatched_twice(monkeypatch):
    """A quarter needs one no-battery pass and one archived-reference verification, never a duplicate pass."""
    from open_energy_planner.savings import forecast
    from open_energy_planner.savings import scenarios as module

    plan = plan_document(problem(pv_kwh=1, load_kwh=0.5))
    reference = comparison(plan)
    calls = []
    dispatch = forecast.dispatch

    def counted(*arguments):
        """Count real physical interval dispatches in both calculation owners."""
        calls.append(1)
        return dispatch(*arguments)

    monkeypatch.setattr(forecast, "dispatch", counted)
    monkeypatch.setattr(module, "dispatch", counted)
    result = scenarios(plan, reference)
    assert len(calls) == 2
    assert result["without_battery"]["chart"]["expected_flows"][0]["grid_export"] == 0.5
    assert (
        result["self_consumption"]["chart"]["expected_flows"][0]["batteries"][0]["end_kwh"] == 2.5
    )


def test_without_battery_exports_even_when_export_costs_money():
    """1 kWh solar minus .5 demand exports .5 at -.1: .05 cost. Self-consumption stores .5 instead."""
    plan = plan_document(problem(pv_kwh=1, load_kwh=0.5))
    before = deepcopy(plan)
    result = scenarios(plan, comparison(plan))
    bare = result["without_battery"]
    stored = result["self_consumption"]
    assert bare["comparison"]["reference_costs"]["economic_cost"] == pytest.approx(0.05)
    assert bare["comparison"]["expected_savings"] == pytest.approx(0.05)
    assert bare["chart"]["expected_flows"][0]["grid_export"] == pytest.approx(0.5)
    assert bare["chart"]["input_snapshot"]["problem"]["batteries"] == []
    assert stored["chart"]["expected_flows"][0]["grid_export"] == 0
    assert stored["chart"]["expected_flows"][0]["batteries"][0]["end_kwh"] == 2.5
    assert result["self_consumption"]["expected_savings_vs_without_battery"] == pytest.approx(0.15)
    assert plan == before


@pytest.mark.parametrize("efficiency", [1, 0.8])
@pytest.mark.parametrize("pv,load", [(0, 1), (1, 0), (4, 0), (1, 0.5)])
def test_reference_charts_conserve_energy_with_losses_and_clipping(efficiency, pv, load):
    """For both references, DC PV plus import/discharge equals load/export/charge plus declared converter losses."""
    plan = plan_document(problem(pv_kwh=pv, load_kwh=load, efficiency=efficiency))
    result = scenarios(plan, comparison(plan))
    for entry in result.values():
        assert "issue" not in entry
        flow = entry["chart"]["expected_flows"][0]
        solar = sum(source["used_kwh"] for source in flow["solar"])
        charged = sum(unit["charge_kwh"] for unit in flow["batteries"])
        discharged = sum(unit["discharge_kwh"] for unit in flow["batteries"])
        losses = sum(
            converter["import_kwh"] * (1 - efficiency)
            + converter["export_kwh"] * (1 / efficiency - 1)
            for converter in flow["inverters"]
        )
        assert solar + flow["grid_import"] + discharged == pytest.approx(
            load + flow["grid_export"] + charged + losses
        )
        assert solar <= pv


@pytest.mark.parametrize(
    "pv,load,bare_export,stored_charge,stored_discharge,stored_import",
    [
        (0, 0, 0, 0, 0, 0),
        (0.125, 0.04, 0.06, 0.075, 0, 0),
        (0.125, 0.2, 0, 0, 0.09027777777777778, 0),
        (0.5, 0, 0.25, 0.5, 0, 0),
    ],
)
def test_reference_charts_use_the_archived_inverter_curve(
    pv, load, bare_export, stored_charge, stored_discharge, stored_import
):
    """At 400 W AC the inverter consumes 500 W DC. At 1 kW AC it consumes 1/0.96 kW DC."""
    base = problem(pv_kwh=pv, load_kwh=load, efficiency=0.96)
    inverter = replace(
        base.inverters[0],
        ac_limit_w=1000,
        discharge_stages=(InverterStage(400, 0.8), InverterStage(1000, 0.96)),
    )
    plan = plan_document(replace(base, inverters=(inverter,)))
    result = scenarios(plan, comparison(plan))

    bare = result["without_battery"]["chart"]["expected_flows"][0]
    assert bare["grid_export"] == pytest.approx(bare_export)
    assert bare["grid_import"] == pytest.approx(max(0, load - min(pv * 0.8, 0.25)))

    stored = result["self_consumption"]["chart"]["expected_flows"][0]
    assert stored["grid_import"] == pytest.approx(stored_import)
    assert stored["batteries"][0]["charge_kwh"] == pytest.approx(stored_charge)
    assert stored["batteries"][0]["discharge_kwh"] == pytest.approx(stored_discharge)
    assert stored["solar"][0]["used_kwh"] == pytest.approx(pv)


@pytest.mark.parametrize("efficiency,expected_ac_input", [(1, 0.25), (0.8, 0.296875)])
def test_reference_charges_from_both_converters_then_replays_stored_energy(
    efficiency, expected_ac_input
):
    """Store .75 kWh local and .25 kWh converted DC. At 80%, 1 kW DC needs 1187.5 W AC."""
    single_inverter_problem = problem(pv_kwh=0.75, load_kwh=0)
    first = replace(
        single_inverter_problem.intervals[0],
        pv_kwh=1.75,
        pv_sources=(("roof", 0.75), ("annex", 1)),
    )
    second = replace(
        first,
        start=first.start + timedelta(minutes=15),
        pv_kwh=0,
        pv_sources=(("roof", 0), ("annex", 0)),
        load_kwh=0.5,
    )
    physics = replace(
        single_inverter_problem,
        intervals=(first, second),
        inverters=(
            replace(
                single_inverter_problem.inverters[0],
                charge_stages=(InverterStage(1000, efficiency), InverterStage(4000, 1)),
            ),
            replace(single_inverter_problem.inverters[0], inverter_id="annex-inv", hybrid=False),
        ),
        pv_sources=(*single_inverter_problem.pv_sources, PVUnit("annex", "annex-inv", False)),
    )
    plan = plan_document(physics)
    reference = comparison(plan)
    charged, supplied = reference["reference"]
    assert charged["batteries"]["battery"] == {
        "charge_kwh": 1,
        "discharge_kwh": 0,
        "end_kwh": 3,
    }
    assert charged["inverters"] == [
        {"inverter_id": "inv", "import_kwh": pytest.approx(expected_ac_input), "export_kwh": 0},
        {"inverter_id": "annex-inv", "import_kwh": 0, "export_kwh": 1},
    ]
    assert charged["solar"] == [
        {"source_id": "roof", "used_kwh": 0.75},
        {"source_id": "annex", "used_kwh": 1},
    ]
    assert charged["export_kwh"] == pytest.approx(1 - expected_ac_input)
    assert supplied["import_kwh"] == 0
    assert supplied["stored"] == {"battery": 2.5}
    view = scenario(plan, reference)
    assert [step["batteries"][0]["end_kwh"] for step in view["chart"]["expected_flows"]] == (
        pytest.approx([3, 2.5])
    )


def test_reference_charges_from_ac_after_consuming_all_local_dc():
    """The battery receives 77% of .007 kWh local DC and 1 kWh from the other inverter."""
    single_inverter_problem = problem(pv_kwh=0.007, load_kwh=0)
    interval = replace(
        single_inverter_problem.intervals[0],
        pv_kwh=1.007,
        pv_sources=(("roof", 0.007), ("annex", 1)),
    )
    physics = replace(
        single_inverter_problem,
        intervals=(interval,),
        inverters=(
            *single_inverter_problem.inverters,
            replace(single_inverter_problem.inverters[0], inverter_id="annex-inv", hybrid=False),
        ),
        batteries=(replace(single_inverter_problem.batteries[0], dc_efficiency=0.77),),
        pv_sources=(*single_inverter_problem.pv_sources, PVUnit("annex", "annex-inv", False)),
    )
    plan = plan_document(physics)
    flow = scenarios(plan, comparison(plan))["self_consumption"]["chart"]["expected_flows"][0]
    assert flow["grid_export"] == pytest.approx(0)
    assert flow["batteries"][0]["charge_kwh"] == pytest.approx(0.77539)


@pytest.mark.parametrize(
    "different_outcome",
    [
        {"import_kwh": 99},
        {"export_kwh": 99},
        {"stored": {"battery": 0.125}},
        {"stored": {"different-battery": 1}},
    ],
)
def test_legacy_replay_requires_the_retained_reference_outcomes(different_outcome):
    """Archived grid and per-battery disagreements hide only the affected reference."""
    plan = plan_document(problem())
    reference = comparison(plan)
    reference["reference"][0].update(different_outcome)
    with pytest.raises(ValueError, match="cannot be reproduced"):
        scenario(plan, reference)
    assert "issue" in scenarios(plan, reference)["self_consumption"]
    assert "issue" not in scenarios(plan, reference)["without_battery"]


def test_continuous_reference_start_is_not_reset_to_actual_soc():
    """Reference starts empty while the actual battery has 2 kWh. It imports 1 kWh instead of discharging."""
    plan = plan_document(problem())
    reference = comparison(plan, {"stored": {"battery": 0}, "counters": {}})
    chart = scenario(plan, reference)["chart"]
    assert chart["input_snapshot"]["problem"]["batteries"][0]["battery"]["initial_kwh"] == 0
    assert chart["expected_flows"][0]["grid_import"] == 1


@pytest.mark.parametrize("ems_cash,expected_saving", [(0, 0.2), (0.3, -0.1)])
def test_future_choice_uses_measured_stock_and_values_remaining_energy(ems_cash, expected_saving):
    """Self-consumption spends 1 kWh worth .20. EMS keeps its stock and costs either zero or .30."""
    plan = plan_document(problem())
    plan["independent_costs"]["cash_cost"] = ems_cash
    plan["independent_costs"]["import_cost"] = ems_cash
    original = deepcopy(plan)
    reference = comparison(plan)
    chart = scenario(plan, reference)["chart"]
    assert reference["reference_start"]["status"] == "measured_common_start"
    assert chart["input_snapshot"]["problem"]["batteries"][0]["battery"]["initial_kwh"] == 2
    assert chart["expected_flows"][0]["batteries"][0]["end_kwh"] == 1
    assert reference["reference_costs"]["purchase"] == 0
    assert reference["reference_costs"]["inventory_change"] == pytest.approx(-0.2)
    assert reference["expected_savings"] == pytest.approx(expected_saving)
    assert plan == original


def test_without_battery_respects_bonus_cap_and_retains_original_budget():
    """One exported kWh has only .25 quota left: .2 bonus rate pays .05, after .1 export cost."""
    plan = plan_document(problem(pv_kwh=1, load_kwh=0))
    plan["input_snapshot"]["problem"]["export_bonuses"] = [
        {
            "rule_id": "bonus",
            "rates": [0.2],
            "caps_kwh": [2],
            "periods": ["year"],
            "initial_kwh": 1.75,
        }
    ]
    reference = comparison(plan, without_battery=True)
    assert reference["reference_costs"]["bonus"] == pytest.approx(0.05)
    assert reference["reference_costs"]["economic_cost"] == pytest.approx(0.05)


def test_without_battery_grid_limit_issue_does_not_break_self_consumption():
    """A zero export limit is feasible with storage absorbing 1 kWh, but impossible without it. Never clip for price."""
    plan = plan_document(replace(problem(pv_kwh=1, load_kwh=0), grid_export_limit_w=0))
    result = scenarios(plan, comparison(plan))
    assert result["without_battery"] == {
        "issue": "Uncontrolled reference exceeds configured grid limit"
    }
    reference = result["self_consumption"]
    assert "issue" not in reference
    assert "expected_savings_vs_without_battery" not in reference
    flow = reference["chart"]["expected_flows"][0]
    assert flow["grid_export"] == 0
    assert flow["batteries"][0]["charge_kwh"] == 1


def test_unknown_bonus_budget_preserves_physical_reference_but_not_costs():
    """An empty continuous battery imports 1 kWh. Missing historical quota cannot hide bars or become a zero bonus."""
    plan = plan_document(problem())
    plan["input_snapshot"]["problem"]["export_bonuses"] = [
        {
            "rule_id": "bonus",
            "rates": [0.2],
            "caps_kwh": [2],
            "periods": ["year"],
            "initial_kwh": 1.75,
        }
    ]
    original = deepcopy(plan)
    reference = comparison(plan, {"stored": {"battery": 0}, "counters": {}})
    assert reference["reference_costs"] is None
    assert reference["expected_savings"] is None
    assert reference["financial_issue"] == "Continuous reference bonus state is missing"
    result = scenarios(plan, reference)["self_consumption"]
    assert result["chart"]["expected_flows"][0]["grid_import"] == 1
    assert result["chart"]["expected_flows"][0]["batteries"][0]["end_kwh"] == 0
    assert result["issue"] == reference["financial_issue"]
    assert "expected_savings_vs_without_battery" not in result
    assert plan == original
