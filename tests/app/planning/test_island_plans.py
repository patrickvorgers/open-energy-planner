"""Exercise zero-transfer forecast precision and independently validated island prefixes."""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from custom_components.open_energy_planner.protocol import Plan
from open_energy_planner.appliances.thermal.model import ThermalWork
from open_energy_planner.demand.calculation.composition import LoadComponent, LoadStep
from open_energy_planner.installation.commands import execution_document
from open_energy_planner.installation.model import island_problem
from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.optimization.domain import SolveOptions, SolveResult, Status
from open_energy_planner.planning import InputSnapshot, PlanningCoordinator, PlanningService
from tests.app.installation.test_installation import START, problem


class _Solver:
    def __init__(self, *, timeout_at=None):
        self.timeout_at = timeout_at
        self.lengths = []

    async def solve(self, inputs, **options):
        """Use the production solver except where a timeout is being exercised."""
        count = len(inputs.intervals)
        self.lengths.append(count)
        if count == self.timeout_at:
            return SolveResult(Status.NO_CANDIDATE, None, "time_limit", 0, 0, None)
        return HighsSolver().solve(
            inputs, SolveOptions(time_limit_s=options.get("solver_budget_s", 120))
        )


def _snapshot(loads, *, island=True):
    """Freeze a quarter-hour household forecast with a 0.2 kWh reserve and no solar."""
    inputs = problem(prices=(1,) * len(loads), loads=loads, pv=(0,) * len(loads), initial=0.65)
    unit = inputs.batteries[0]
    inputs = replace(
        inputs,
        batteries=(replace(unit, battery=replace(unit.battery, minimum_kwh=0.2)),),
        intervals=tuple(
            replace(step, start=START + timedelta(minutes=15 * index), duration_h=0.25)
            for index, step in enumerate(inputs.intervals)
        ),
    )
    return InputSnapshot(
        "synthetic-island",
        "config",
        START,
        "measurement",
        "forecast",
        "prices",
        island_problem(inputs) if island else inputs,
        island_mode=island,
        grid_mode_boundary=START.isoformat(),
    )


def test_subwatt_island_balance_validates_continuous_forecast_and_whole_watt_request():
    """A 500.06 W forecast needs physical island balance and a bounded 500 W wire target."""
    snapshot = _snapshot((500.06 / 4000,))
    outcome = asyncio.run(PlanningService(_Solver(), clock=lambda: START).calculate(snapshot))
    document = outcome.document
    assert outcome.reason == "validated"
    flow = document["expected_flows"][0]
    assert flow["grid_import"] == flow["grid_export"] == 0
    assert flow["batteries"][0]["discharge_kwh"] == pytest.approx(500.06 / 4000)
    command = Plan.parse(execution_document(document), "config").steps[0].command
    target = command.devices[0]
    assert command.grid_control_mode == "inactive"
    assert target.power_w == target.dispatch.discharge_limit_w == 500
    assert not target.dispatch.requires_grid


@pytest.mark.parametrize(
    ("loads", "covered"),
    [
        ((0.15, 0.15, 0.14, 0.15, 0.15), 3),
        ((0.15, 0.15, 0.14), 3),
        ((0.26, 0.15), 0),
    ],
)
def test_island_plan_keeps_a_feasible_prefix_or_retains_the_existing_failure(loads, covered):
    """Prove infeasibility from a capacity or inverter bound and retain the configured reserve."""
    snapshot = _snapshot(loads)
    outcome = asyncio.run(PlanningService(_Solver(), clock=lambda: START).calculate(snapshot))
    if not covered:
        assert outcome.document is None
        assert outcome.result.status == Status.INFEASIBLE
        return
    assert len(outcome.document["expected_flows"]) == covered
    assert outcome.document["expected_flows"][-1]["batteries"][0]["end_kwh"] >= 0.2 - 1e-8
    assert bool(outcome.fallback_snapshot) is (covered < len(loads))
    assert bool(outcome.document.get("island_horizon_shortened")) is (covered < len(loads))
    assert datetime.fromisoformat(outcome.document["valid_until"]) <= START + timedelta(
        minutes=covered * 15
    )


def test_full_timeout_does_not_authorize_a_shortened_island_plan():
    """A timeout of the full horizon leaves it unresolved and triggers no prefix solve."""
    solver = _Solver(timeout_at=3)
    snapshot = _snapshot((0.15, 0.15, 0.15))
    outcome = asyncio.run(PlanningService(solver, clock=lambda: START).calculate(snapshot))
    assert outcome.document is None and outcome.reason == "time_limit"
    assert solver.lengths == [3]


def test_short_plan_survives_a_later_timeout_and_passes_publication_admission():
    """Keep earlier validated coverage and reject it on a confirmed grid transition."""
    solver = _Solver(timeout_at=3)
    snapshot = _snapshot((0.15, 0.15, 0.15, 0.15, 0.15))
    service = PlanningService(solver, clock=lambda: START)
    outcome = asyncio.run(service.calculate(snapshot))
    assert len(outcome.document["expected_flows"]) == 2

    async def accept(document):
        """Capture the exact published plan."""
        assert document is outcome.document

    coordinator = PlanningCoordinator(service, accept, clock=lambda: START)
    coordinator.latest = snapshot
    asyncio.run(coordinator._publish_round(snapshot, outcome, 0))
    assert coordinator.published == (outcome.fallback_snapshot, outcome.document)

    online = _snapshot((0.15, 0.15, 0.15, 0.15, 0.15), island=False)
    online = replace(online, grid_mode_boundary=(START + timedelta(seconds=1)).isoformat())
    assert (
        coordinator.publication_rejection(outcome.document, START, online) == "island_mode_changed"
    )
    restored = asyncio.run(service.calculate(online))
    assert restored.document and not restored.document["island_mode"]
    assert sum(flow["grid_import"] for flow in restored.document["expected_flows"]) > 0


def test_prefix_starts_a_fresh_budget_and_preserves_a_split_control_boundary(monkeypatch):
    """Allow a new cycle after a slow proof and never publish half of a control interval."""
    from open_energy_planner.installation import island

    class _SlowProof(_Solver):
        async def solve(self, inputs, **options):
            result = await super().solve(inputs, **options)
            if len(self.lengths) == 1:
                clock[0] += 120
            else:
                assert 0 < options["worker_budget_s"] <= 14.5
            return result

    clock = [0]
    monkeypatch.setattr(island, "monotonic", lambda: clock[0])
    snapshot = replace(_snapshot((0.08, 0.08, 0.15, 0.15)), maximum_input_age_s=30)
    intervals = tuple(
        replace(step, control_group="split-command") if index in (2, 3) else step
        for index, step in enumerate(snapshot.problem.intervals)
    )
    snapshot = replace(snapshot, problem=replace(snapshot.problem, intervals=intervals))
    outcome = asyncio.run(PlanningService(_SlowProof(), clock=lambda: START).calculate(snapshot))
    assert len(outcome.document["expected_flows"]) == 2
    assert outcome.fallback_snapshot.problem.intervals == intervals[:2]


def test_heating_priority_proves_island_shortage_and_keeps_a_feasible_prefix():
    """Retain the heater and its aligned forecast after a proven thermal-stage infeasibility."""
    snapshot = _snapshot((0.15, 0.15, 0.14, 0.15, 0.15))
    intervals = snapshot.problem.intervals
    heater = ThermalWork("boiler", START, 50, 40, 80, 20, 0.1, 0, 1000, 1, (0,) * 5, 40)
    household = tuple(LoadStep(step.start, step.duration_h, step.load_kwh) for step in intervals)
    boiler_load = tuple(replace(step, kwh=0) for step in household)
    snapshot = replace(
        snapshot,
        problem=replace(snapshot.problem, thermal_work=(heater,)),
        thermal_evidence=({"configuration": {"id": "boiler", "energy_entity": "sensor.boiler"}},),
        load_components=(
            LoadComponent(None, "household-forecast", household, household),
            LoadComponent("sensor.boiler", "boiler-forecast", boiler_load, boiler_load),
        ),
    )
    solver = _Solver()
    assert asyncio.run(solver.solve(snapshot.problem)).status == Status.INFEASIBLE
    outcome = asyncio.run(PlanningService(solver, clock=lambda: START).calculate(snapshot))
    assert len(outcome.document["expected_flows"]) == 3
    assert outcome.fallback_snapshot.problem.thermal_work == (replace(heater, demand_kwh=(0,) * 3),)
    assert all("boiler" in step["devices"] for step in outcome.document["steps"])


def test_prefix_search_keeps_a_longer_candidate_after_an_unresolved_probe():
    """A two-quarter timeout cannot exclude independently validated three-quarter coverage."""
    solver = _Solver(timeout_at=2)
    snapshot = _snapshot((0.15, 0.15, 0.14, 0.15))
    outcome = asyncio.run(PlanningService(solver, clock=lambda: START).calculate(snapshot))
    assert solver.lengths[:2] == [4, 2]
    assert len(outcome.document["expected_flows"]) == 3
