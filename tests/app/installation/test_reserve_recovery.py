"""Independent reserve shortfall oracles, hard physical bounds and unchanged reference policy."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from open_energy_planner.installation.model import (
    BatteryState,
    InstallationProblem,
    InstalledBattery,
    PVUnit,
)
from open_energy_planner.installation.validation import validate
from open_energy_planner.installation.valuation import TerminalValuation
from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.optimization.domain import Battery, Interval, Status
from open_energy_planner.savings.reference import dispatch
from open_energy_planner.solar.calculation.model import SolarInverter

START = datetime(2026, 10, 23, tzinfo=UTC)


def problem(*, mandatory=True, power=4000, count=2, grid=4000, minimum_kwh=1):
    """Use lossless quarters where 4000 W stores one kWh. The default reserve targets 1.04 kWh."""
    battery = Battery(
        2, 0, minimum_kwh=minimum_kwh, charge_limit_w=power, recover_reserve=mandatory
    )
    return InstallationProblem(
        tuple(
            Interval(START + timedelta(minutes=15 * index), 0.25, 10 if index == 0 else 0, 0)
            for index in range(count)
        ),
        (SolarInverter("inv", 4000, 1),),
        (BatteryState("battery", "inv", battery),),
        (),
        grid,
        4000,
    )


def solve(value):
    """Require a proved optimum and recompute physical and financial acceptance independently."""
    result = HighsSolver().solve(value)
    assert result.status == Status.OPTIMAL, result
    validate(value, result.plan)
    return result.plan


@pytest.mark.planner_scenario
@pytest.mark.parametrize(
    ("mandatory", "first_charge", "second_charge", "end_kwh", "cash_cost"),
    [(False, 0, 0, 0, 0), (True, 1, 0.04, 1.04, 10)],
)
def test_reserve_recovery_precedes_prices_only_when_enabled(
    mandatory, first_charge, second_charge, end_kwh, cash_cost
):
    """The 1.04 kWh recovery target buys 1 kWh now and 0.04 later only when enabled.

    Optional recovery may stay below reserve without discharging. Mandatory
    recovery restores the reserve plus 0.04 kWh hysteresis despite the later
    zero price.
    """
    plan = solve(problem(mandatory=mandatory))
    assert plan.flows[0].batteries[0].charge_kwh == pytest.approx(first_charge)
    assert plan.flows[1].batteries[0].charge_kwh == pytest.approx(second_charge)
    assert plan.flows[1].batteries[0].end_kwh == pytest.approx(end_kwh)
    assert plan.costs.cash_cost == pytest.approx(cash_cost)
    assert all(flow_item.batteries[0].discharge_kwh == 0 for flow_item in plan.flows)


@pytest.mark.planner_scenario
def test_reserve_restores_across_several_power_limited_steps():
    """1000 W restores the 1.04 kWh target over five quarters as 0.25/0.5/0.75/1/1.04."""
    plan = solve(problem(power=1000, count=5))
    assert [flow_item.batteries[0].end_kwh for flow_item in plan.flows] == pytest.approx(
        [0.25, 0.5, 0.75, 1, 1.04]
    )


@pytest.mark.planner_scenario
def test_ten_percent_reserve_recovers_to_twelve_percent():
    """A 10% reserve on 2 kWh starts at 5% and charges to the 12% recovery target."""
    installed = InstalledBattery(
        "battery",
        "inv",
        "sensor.soc",
        "sensor.power",
        2,
        4000,
        4000,
        minimum_soc=10,
        recover_reserve=True,
        charge_efficiency=1,
        discharge_efficiency=1,
    )
    value = replace(
        problem(),
        batteries=(BatteryState("battery", "inv", installed.state(5)),),
        intervals=tuple(replace(step, buy_price=10, sell_price=-1) for step in problem().intervals),
    )
    plan = solve(value)
    assert plan.flows[0].batteries[0].charge_kwh == pytest.approx(0.14)
    assert plan.flows[0].batteries[0].end_kwh == pytest.approx(0.24)
    assert plan.flows[1].batteries[0].end_kwh == pytest.approx(0.24)


@pytest.mark.planner_scenario
@pytest.mark.parametrize(("maximum_soc", "expected_end"), [(10, 0.20), (11, 0.22), (100, 0.24)])
def test_reserve_recovery_target_is_capped_by_maximum_soc(maximum_soc, expected_end):
    """A 12% target stays reachable only when the configured charge ceiling allows it."""
    installed = InstalledBattery(
        "battery",
        "inv",
        "sensor.soc",
        "sensor.power",
        2,
        4000,
        4000,
        minimum_soc=10,
        maximum_soc=maximum_soc,
        recover_reserve=True,
        charge_efficiency=1,
        discharge_efficiency=1,
    )
    value = replace(
        problem(),
        batteries=(BatteryState("battery", "inv", installed.state(5)),),
        intervals=tuple(replace(step, buy_price=10, sell_price=-1) for step in problem().intervals),
    )
    plan = solve(value)
    assert plan.flows[0].batteries[0].end_kwh == pytest.approx(expected_end)
    assert plan.flows[0].batteries[0].charge_kwh == pytest.approx(expected_end - 0.1)


@pytest.mark.planner_scenario
def test_soc_inside_hysteresis_band_does_not_trigger_recovery():
    """An 11% starting state is above the 10% trigger, so mandatory recovery does not charge to 12%."""
    installed = InstalledBattery(
        "battery",
        "inv",
        "sensor.soc",
        "sensor.power",
        2,
        4000,
        4000,
        minimum_soc=10,
        recover_reserve=True,
        charge_efficiency=1,
        discharge_efficiency=1,
    )
    value = replace(
        problem(),
        batteries=(BatteryState("battery", "inv", installed.state(11)),),
        intervals=tuple(replace(step, buy_price=10, sell_price=-1) for step in problem().intervals),
    )
    plan = solve(value)
    assert all(flow_item.batteries[0].charge_kwh == 0 for flow_item in plan.flows)
    assert all(flow_item.batteries[0].discharge_kwh == 0 for flow_item in plan.flows)
    assert all(flow_item.batteries[0].end_kwh == pytest.approx(0.22) for flow_item in plan.flows)


@pytest.mark.planner_scenario
def test_normal_strategy_can_use_hysteresis_buffer_above_physical_reserve():
    """After recovery to 0.24 kWh, a 0.04 kWh load uses the buffer and ends at the 0.20 kWh reserve."""
    installed = InstalledBattery(
        "battery",
        "inv",
        "sensor.soc",
        "sensor.power",
        2,
        4000,
        4000,
        minimum_soc=10,
        recover_reserve=True,
        charge_efficiency=1,
        discharge_efficiency=1,
    )
    base = problem()
    value = replace(
        base,
        batteries=(BatteryState("battery", "inv", installed.state(0)),),
        intervals=(
            replace(base.intervals[0], buy_price=10, load_kwh=0),
            replace(base.intervals[1], buy_price=10, load_kwh=0.04),
        ),
    )
    plan = solve(value)
    assert plan.flows[0].batteries[0].charge_kwh == pytest.approx(0.24)
    assert plan.flows[0].batteries[0].end_kwh == pytest.approx(0.24)
    assert plan.flows[1].batteries[0].discharge_kwh == pytest.approx(0.04)
    assert plan.flows[1].batteries[0].end_kwh == pytest.approx(0.20)
    assert plan.flows[1].grid_import == pytest.approx(0)
    assert plan.costs.cash_cost == pytest.approx(2.4)


@pytest.mark.planner_scenario
def test_no_recovery_capacity_remains_usable_and_has_no_inventory_value():
    """A blocked grid and absent PV cannot restore reserve. Keep zero real energy and zero accessible terminal value."""
    value = replace(
        problem(grid=0),
        terminal_valuations=(
            TerminalValuation(
                device_id="battery",
                reserve_kwh=1,
                usable_kwh=1,
                rate=1,
                window_start=START,
                window_end=START + timedelta(hours=24),
                price_basis="trailing_window_proxy",
            ),
        ),
    )
    plan = solve(value)
    assert all(flow_item.batteries[0].end_kwh == 0 for flow_item in plan.flows)
    assert plan.costs.terminal_value == 0


@pytest.mark.planner_scenario
def test_two_batteries_share_recovery_capacity_before_money():
    """Two 0.54 kWh targets share 1000 W: deficits must be 0.83/0.58/0.33/0.08/0, irrespective of ties."""
    base = problem(power=1000, count=5, grid=1000)
    first = replace(base.batteries[0], battery=replace(base.batteries[0].battery, minimum_kwh=0.5))
    second = replace(first, device_id="other")
    value = replace(base, batteries=(first, second))
    plan = solve(value)
    assert [
        sum(max(0, 0.54 - battery_item.end_kwh) for battery_item in flow_item.batteries)
        for flow_item in plan.flows
    ] == pytest.approx([0.83, 0.58, 0.33, 0.08, 0])


@pytest.mark.planner_scenario
def test_hybrid_dc_recovery_respects_both_losses_without_grid_energy():
    """Each 1 kWh PV interval stores 0.9 DC-path times 0.8 cell efficiency, giving 0.72 then 1.44 kWh."""
    base = problem(grid=0)
    unit = replace(
        base.batteries[0],
        dc_efficiency=0.9,
        battery=replace(base.batteries[0].battery, charge_efficiency=0.8),
    )
    value = replace(
        base,
        batteries=(unit,),
        inverters=(SolarInverter("inv", 4000, 1, hybrid=True),),
        pv_sources=(PVUnit("roof", "inv", False),),
        grid_export_limit_w=0,
        intervals=tuple(
            replace(interval, pv_kwh=1, pv_sources=(("roof", 1),)) for interval in base.intervals
        ),
    )
    plan = solve(value)
    assert [flow_item.batteries[0].end_kwh for flow_item in plan.flows] == pytest.approx(
        [0.72, 1.44]
    )
    assert all(flow_item.grid_import == 0 for flow_item in plan.flows)


def test_reference_still_uses_self_consumption_without_mandatory_grid_charging():
    """EMS recovery permission does not rewrite the continuous non-EMS reference into an active grid charger."""
    value = problem()
    step = replace(value.intervals[0], load_kwh=0.1)
    flow = dispatch(value, step, {"battery": 0})
    assert flow["import_kwh"] == 0.1
    assert flow["stored"] == {"battery": 0}


def test_forged_discharge_below_reserve_is_rejected():
    """Reported stock below the measured starting energy fails the reserve check even when the solver reported optimal."""
    value = problem()
    unit = replace(value.batteries[0], battery=replace(value.batteries[0].battery, initial_kwh=0.5))
    value = replace(value, batteries=(unit,))
    plan = solve(value)
    flow = plan.flows[0]
    forged = replace(flow.batteries[0], end_kwh=0.4)
    with pytest.raises(ValueError, match="Battery reserve"):
        validate(value, replace(plan, flows=(replace(flow, batteries=(forged,)), *plan.flows[1:])))


@pytest.mark.planner_scenario
def test_household_load_leaves_only_actual_grid_headroom_for_recovery():
    """A 1 kW connection supplies 0.125 kWh household load per quarter, leaving only 0.125 kWh for storage."""
    base = problem(grid=1000, count=2)
    value = replace(
        base, intervals=tuple(replace(interval, load_kwh=0.125) for interval in base.intervals)
    )
    plan = solve(value)
    assert [flow_item.batteries[0].end_kwh for flow_item in plan.flows] == pytest.approx(
        [0.125, 0.25]
    )
    assert [flow_item.grid_import for flow_item in plan.flows] == pytest.approx([0.25, 0.25])


@pytest.mark.planner_scenario
def test_financial_dispatch_resumes_above_restored_reserve():
    """A -1 price fills 2 kWh. The next +10 export sells only the one kWh above the restored 1 kWh reserve."""
    base = problem(power=8000)
    value = replace(
        base,
        intervals=(
            replace(base.intervals[0], buy_price=-1),
            replace(base.intervals[1], buy_price=10, sell_price=10),
        ),
    )
    # Converter/grid allow one kWh per quarter, so use a longer first interval for the two-kWh fill.
    value = replace(
        value,
        intervals=(
            replace(value.intervals[0], duration_h=0.5),
            replace(value.intervals[1], start=START + timedelta(minutes=30)),
        ),
    )
    plan = solve(value)
    assert [flow_item.batteries[0].end_kwh for flow_item in plan.flows] == pytest.approx([2, 1])
    assert plan.flows[1].grid_export == pytest.approx(1)
    assert plan.costs.cash_cost == pytest.approx(-12)


def test_blocked_recovery_covers_the_full_quarter_hour_horizon():
    """With zero connection headroom, each of the 192 checkpoint deficits is 1.04 kWh. Planning still completes within its solve budget."""
    base = problem(grid=0)
    intervals = tuple(
        Interval(START + timedelta(minutes=15 * index), 0.25, 1, 0) for index in range(192)
    )
    value = replace(base, intervals=intervals)
    result = HighsSolver().solve(value)
    assert result.status == Status.OPTIMAL, result
    validate(value, result.plan)
    assert len(result.plan.flows) == 192
    assert all(flow_item.batteries[0].end_kwh == 0 for flow_item in result.plan.flows)
    assert result.solve_seconds < 10


@pytest.mark.parametrize(
    "termination,reason", [("kTimeLimit", "time_limit"), ("kIterationLimit", "unproven")]
)
def test_unproven_priority_cannot_publish_a_financial_candidate(monkeypatch, termination, reason):
    """A time-limited reserve stage cannot claim its feasible but unproved profile has priority over money."""
    import highspy

    from open_energy_planner.optimization.adapters.highs import recovery

    monkeypatch.setattr(
        recovery.highspy.Highs,
        "getModelStatus",
        lambda self: getattr(highspy.HighsModelStatus, termination),
    )
    result = HighsSolver().solve(problem(power=1000, count=4))
    assert result.status == Status.NO_CANDIDATE
    assert result.plan is None
    assert result.stop_reason == "reserve_recovery_" + reason


@pytest.mark.parametrize(
    ("power", "count", "positive_checkpoints"),
    [(4000, 2, ()), (2000, 3, (0.5,))],
)
@pytest.mark.parametrize("termination", ["kObjectiveTarget", "kTimeLimit"])
@pytest.mark.parametrize("reported_zero", [0.0, -2.220446049250313e-16])
def test_feasible_zero_finishes_checkpoint_and_keeps_earlier_locks(
    monkeypatch, power, count, positive_checkpoints, termination, reported_zero
):
    """A 0.96 kWh reserve targets 1.0 kWh, and the zero proof preserves earlier power-limited recovery."""
    import highspy

    from open_energy_planner.optimization.adapters.highs import recovery

    real_status = highspy.Highs.getModelStatus
    real_objective = highspy.Highs.getObjectiveValue
    checkpoints = []

    def objective_with_roundoff(native):
        """Reproduce signed roundoff only for a real zero in the reserve phase."""
        objective = real_objective(native)
        target = native.getOptionValue("objective_target")[1]
        return reported_zero if objective == 0 and 0 < target < 1e-8 else objective

    def interrupted_zero(native):
        """For the true zero reserve incumbent only, exercise both accepted native stop statuses."""
        actual = real_status(native)
        target = native.getOptionValue("objective_target")[1]
        if target <= 0 or actual not in (
            highspy.HighsModelStatus.kOptimal,
            highspy.HighsModelStatus.kObjectiveTarget,
        ):
            return actual
        assert target < 1e-8
        objective = real_objective(native)
        checkpoints.append(objective)
        return getattr(highspy.HighsModelStatus, termination) if objective == 0 else actual

    monkeypatch.setattr(highspy.Highs, "getModelStatus", interrupted_zero)
    monkeypatch.setattr(highspy.Highs, "getObjectiveValue", objective_with_roundoff)
    # Exercise native stop statuses even when the previous incumbent could prove zero.
    monkeypatch.setattr(recovery, "_incumbent_recovers_units", lambda *_args: False)
    value = problem(power=power, count=count, minimum_kwh=0.96)
    plan = solve(value)
    assert checkpoints == pytest.approx([*positive_checkpoints, 0])
    expected = [1] * count if not positive_checkpoints else [0.5, 1, 1]
    assert [row.batteries[0].end_kwh for row in plan.flows] == pytest.approx(expected)


@pytest.mark.parametrize(
    ("incumbent", "reported", "expected"),
    [
        (None, -2.220446049250313e-16, (None, "reserve_recovery_time_limit")),
        (0.25, None, (None, "reserve_recovery_time_limit")),
        (0.0, 5e-9, (None, "reserve_recovery_time_limit")),
        (0.0, -2e-8, (None, "reserve_recovery_time_limit")),
        (0.0, None, (0.0, None)),
    ],
)
def test_native_timeout_requires_a_feasible_zero(monkeypatch, incumbent, reported, expected):
    """Stop real HiGHS before search and distinguish a feasible zero seed from other outcomes."""
    from time import perf_counter

    import highspy

    from open_energy_planner.optimization.adapters.highs import recovery

    native = highspy.Highs()
    native.silent()
    native.setOptionValue("presolve", "off")
    native.setOptionValue("threads", 1)
    choices = [native.addBinary() for _ in range(50)]
    # Binary choices keep the deficit nonnegative. The relaxation can go below zero,
    # so a zero seed alone does not let HiGHS prove optimality before the timeout.
    shortfall = native.addVariable(lb=-1, ub=2)
    native.addConstr(sum(choices) >= 20.5)
    native.addConstr(shortfall >= -choices[-1])
    native.addConstr(shortfall >= choices[-1] - 1)
    run = native.run

    def run_with_seed():
        """Offer a real incumbent to HiGHS after the reserve objective is installed."""
        if incumbent is not None:
            seed = highspy.HighsSolution()
            seed.col_value, seed.value_valid = [1.0] * len(choices) + [incumbent], True
            assert native.setSolution(seed) == highspy.HighsStatus.kOk
        return run()

    monkeypatch.setattr(native, "run", run_with_seed)

    def exhaust_time(model, _remaining):
        """Keep HiGHS from optimizing beyond its provided seed."""
        assert model.setOptionValue("time_limit", 0) == highspy.HighsStatus.kOk

    monkeypatch.setattr(recovery, "set_time_budget", exhaust_time)
    if reported is not None:
        monkeypatch.setattr(native, "getObjectiveValue", lambda: reported)
    optimum, issue, bounds = recovery._prove_reserve_checkpoint(
        native, [shortfall], perf_counter() + 10, diagnostics=True
    )
    assert (optimum, issue) == expected
    if incumbent is None:
        assert bounds[0] is None
    else:
        assert bounds[0] == pytest.approx(incumbent)
    assert native.getModelStatus() == highspy.HighsModelStatus.kTimeLimit


def test_reuses_full_incumbent_at_next_original_ev_refined_checkpoint(monkeypatch):
    """Keep earlier positive locks and skip only the next exact zero proof."""
    import highspy

    from open_energy_planner.appliances.ev.model import EVWork, refine
    from open_energy_planner.optimization.adapters.highs import recovery
    from open_energy_planner.optimization.adapters.highs.installation import (
        InstallationModelFactory,
    )
    from open_energy_planner.optimization.domain import ReserveProof, ReserveProofProgress

    base = problem(power=2000, count=3)
    first = replace(base.batteries[0], battery=replace(base.batteries[0].battery, minimum_kwh=0.75))
    vehicle = EVWork(
        "charge",
        "point",
        "car",
        START + timedelta(minutes=5),
        START + timedelta(minutes=45),
        10,
        50,
        51,
        1400,
        1400,
        "on_off",
    )
    value = refine(replace(base, batteries=(first, replace(first, device_id="other"))), (vehicle,))
    ends = [step.start + timedelta(hours=step.duration_h) for step in value.intervals]
    checkpoints = [ends.index(boundary) for boundary in value.reserve_checkpoints]
    assert checkpoints[0] > 0

    class Factory(InstallationModelFactory):
        def build(self, problem):
            """Choose an allowed later stock among the first proof's ties."""
            model = super().build(problem)
            for key, _target in recovery._reserve_targets(problem):
                energy = model.context.binding(key).variables["energy"]
                model.context.native.addConstr(energy[checkpoints[1]] >= 0.79)
            return model

    native_proof = recovery._prove_reserve_checkpoint
    proofs, first_vector = [], []

    def observe_proof(native, shortfall, deadline, *, diagnostics, candidate):
        """Record the first native incumbent before adding its aggregate lock."""
        outcome = native_proof(
            native, shortfall, deadline, diagnostics=diagnostics, candidate=candidate
        )
        proofs.append(outcome[:2])
        if not first_vector:
            first_vector.extend(native.getSolution().col_value)
        return outcome

    native_seed = highspy.Highs.setSolution
    seeds = []

    def observe_seed(native, *args):
        """Retain the real solver's seed acceptance with all new columns present."""
        if len(args) == 1:
            seeds.append(list(args[0].col_value))
        return native_seed(native, *args)

    monkeypatch.setattr(recovery, "_prove_reserve_checkpoint", observe_proof)
    monkeypatch.setattr(highspy.Highs, "setSolution", observe_seed)
    events = []
    result = HighsSolver(factory=Factory(), observe_progress=events.append).solve(value)
    assert result.status == Status.OPTIMAL, result
    assert proofs == [(pytest.approx(0.58), None)]
    reserve = [event.evidence for event in events if isinstance(event, ReserveProofProgress)]
    assert reserve[0] == ReserveProof(1, 1, 0, "proved", pytest.approx(0.58), pytest.approx(0.58))
    assert reserve[1:] == [ReserveProof(2, 1, 1, "proved", 0, 0)]
    assert seeds[0] == [*first_vector, 0, 0]
    assert [row.end_kwh for row in result.plan.flows[checkpoints[0]].batteries] == pytest.approx(
        [0.5, 0.5]
    )
    assert all(
        row.end_kwh >= 0.79 - recovery.RESERVE_PRIORITY_TOLERANCE_KWH
        for flow in result.plan.flows[checkpoints[1] :]
        for row in flow.batteries
    )
    validate(value, result.plan)


def test_next_nonzero_checkpoint_starts_from_the_proved_multi_battery_plan(monkeypatch):
    """Reuse the previous feasible vector with one new deficit per battery and prove the new lock."""
    import highspy

    original = problem(power=1000, count=4)
    first = original.batteries[0]
    value = replace(original, batteries=(first, replace(first, device_id="other")))
    run = highspy.Highs.run
    checkpoints = []

    def record_start(native):
        """Check the supplied vector after HiGHS installs the new objective."""
        target = native.getOptionValue("objective_target")[1]
        if not 0 < target < 1e-8:
            return run(native)
        start = native.getSolution()
        outcome = run(native)
        checkpoints.append((start, native.getSolution()))
        return outcome

    monkeypatch.setattr(highspy.Highs, "run", record_start)
    plan = solve(value)
    previous = checkpoints[0][1].col_value
    second_start = checkpoints[1][0]
    assert second_start.value_valid
    assert second_start.col_value[:-2] == previous
    assert len(second_start.col_value) == len(previous) + 2
    assert [row.end_kwh for row in plan.flows[1].batteries] == pytest.approx([0.5, 0.5])
    assert [row.end_kwh for row in plan.flows[-1].batteries] == pytest.approx([1, 1])


@pytest.mark.parametrize(
    ("valid", "feasible", "columns"),
    [
        (False, True, [0.5]),
        (True, False, [0.5]),
        (True, True, []),
        (True, True, [float("nan")]),
        (True, True, [0.6]),
    ],
)
def test_unsafe_reserve_incumbents_cannot_be_reused(valid, feasible, columns):
    """Reject invalid or incomplete native vectors and the newly added lock."""
    from types import SimpleNamespace
    from unittest.mock import Mock

    import highspy

    from open_energy_planner.optimization.adapters.highs.recovery import _lock_incumbent

    native = Mock()
    native.getNumCol.return_value = 1
    native.getSolution.return_value = SimpleNamespace(value_valid=valid, col_value=columns)
    native.getInfo.return_value = SimpleNamespace(
        primal_solution_status=highspy.SolutionStatus.kSolutionStatusFeasible if feasible else None
    )
    assert _lock_incumbent(native, [0], 0.5)[1] is None


def test_reuse_requires_every_current_target_and_later_floor():
    """Current targets are exact and later floor checks use the existing tolerance."""
    from types import SimpleNamespace

    from open_energy_planner.optimization.adapters.highs.recovery import (
        RESERVE_PRIORITY_TOLERANCE_KWH,
        _incumbent_recovers_units,
    )

    by_device = {"first": [0, 1], "second": [2, 3]}
    context = SimpleNamespace(
        binding=lambda key: SimpleNamespace(variables={"energy": by_device[key]})
    )
    units = [("first", 1), ("second", 1)]
    floor = 1 - RESERVE_PRIORITY_TOLERANCE_KWH
    assert _incumbent_recovers_units(context, units, 0, [1, floor, 1, floor])
    assert not _incumbent_recovers_units(context, units, 0, [1, floor, floor, 1])
    assert not _incumbent_recovers_units(context, units, 0, [1, floor, 1, floor - 1e-8])


def test_impossible_household_balance_is_infeasible_not_merely_unrestored():
    """With no grid/PV and a below-reserve battery, positive load has no physical supply and must remain infeasible."""
    base = problem(grid=0)
    value = replace(
        base, intervals=tuple(replace(interval, load_kwh=0.1) for interval in base.intervals)
    )
    result = HighsSolver().solve(value)
    assert result.status == Status.INFEASIBLE
    assert result.plan is None


def test_expired_recovery_budget_restores_original_objective():
    """An exhausted shared deadline exits without native optimization and restores the original financial objective."""
    from time import perf_counter

    from open_energy_planner.optimization.adapters.highs.installation import (
        InstallationModelFactory,
    )
    from open_energy_planner.optimization.adapters.highs.recovery import prioritize_reserve

    value = problem()
    model = InstallationModelFactory().build(value)
    before, sense = model.context.native.getObjective()
    original_gap = model.context.native.getOptionValue("mip_abs_gap")
    model.context.native.setOptionValue("objective_target", -123.0)
    original_target = model.context.native.getOptionValue("objective_target")
    assert prioritize_reserve(model, value, perf_counter() - 1) == "reserve_recovery_time_limit"
    after, after_sense = model.context.native.getObjective()
    assert str(after) == str(before)
    assert after_sense == sense
    assert model.context.native.getOptionValue("mip_abs_gap") == original_gap
    assert model.context.native.getOptionValue("objective_target") == original_target


def test_partial_reserve_proof_restores_money_settings_without_seeding(monkeypatch):
    """A real first checkpoint may be proved while a subsequent deadline rejects the whole tier."""
    import highspy

    from open_energy_planner.optimization.adapters.highs import recovery
    from open_energy_planner.optimization.adapters.highs.installation import (
        InstallationModelFactory,
    )

    value = problem(power=1000, count=4)
    model = InstallationModelFactory().build(value)
    native = model.context.native
    assert native.setOptionValue("threads", 1) == highspy.HighsStatus.kOk
    before, sense = native.getObjective()
    original_gap = native.getOptionValue("mip_abs_gap")
    ticks = iter((0, 11))
    monkeypatch.setattr(recovery, "perf_counter", lambda: next(ticks))
    seeded = []

    def record_seed(_native, solution):
        """Record any accidental attempt to admit the partially proved incumbent."""
        seeded.append(solution)
        return highspy.HighsStatus.kOk

    monkeypatch.setattr(highspy.Highs, "setSolution", record_seed)
    assert recovery.prioritize_reserve(model, value, 10) == "reserve_recovery_time_limit"
    assert not seeded
    after, after_sense = native.getObjective()
    assert str(after) == str(before)
    assert after_sense == sense
    assert native.getOptionValue("mip_abs_gap") == original_gap


def test_proved_recovery_seeds_a_feasible_financial_incumbent(monkeypatch):
    """The final priority row retains a known 1 kWh hysteresis target as a column-only financial seed."""
    from time import perf_counter

    import highspy

    from open_energy_planner.optimization.adapters.highs.installation import (
        InstallationModelFactory,
    )
    from open_energy_planner.optimization.adapters.highs.recovery import prioritize_reserve

    value = problem(minimum_kwh=0.96)
    model = InstallationModelFactory().build(value)
    seeds = []
    native = model.context.native
    native.setOptionValue("objective_target", -123.0)
    original_target = native.getOptionValue("objective_target")
    original = highspy.Highs.setSolution

    def seed(native, solution):
        """Observe the real native seed without replacing its feasibility assessment."""
        seeds.append((list(solution.col_value), list(solution.row_value), solution.value_valid))
        return original(native, solution)

    monkeypatch.setattr(highspy.Highs, "setSolution", seed)
    assert prioritize_reserve(model, value, perf_counter() + 10) is None
    assert len(seeds) == 1 and seeds[0][1] == [] and seeds[0][2] is True
    first = model.context.binding("bat:battery").variables["energy"][0]
    assert seeds[0][0][int(first)] == pytest.approx(1)
    assert native.getOptionValue("objective_target") == original_target
    assert model.context.native.run() == highspy.HighsStatus.kOk
    assert model.context.native.getSolution().value_valid


def test_later_stage_budget_does_not_add_cumulative_native_runtime():
    """After two native seconds, five wall seconds remaining grants five to the new MIP run, never seven."""
    from unittest.mock import Mock

    import highspy

    from open_energy_planner.optimization.adapters.highs.recovery import set_time_budget

    native = Mock()
    native.getRunTime.return_value = 2
    native.setOptionValue.return_value = highspy.HighsStatus.kOk
    set_time_budget(native, 5)
    native.setOptionValue.assert_called_once_with("time_limit", 5)


def test_financial_gap_does_not_relax_reserve_priority(monkeypatch):
    """Keep zero relative gap through recovery. Apply 0.5 percent only to the final financial run."""
    import highspy

    observed_gaps = []
    original_run = highspy.Highs.run

    def observe_run(native):
        """Capture effective precision at each real native optimization stage."""
        observed_gaps.append(native.getOptionValue("mip_rel_gap")[1])
        return original_run(native)

    monkeypatch.setattr(highspy.Highs, "run", observe_run)
    result = HighsSolver().solve(problem())
    assert result.status == Status.OPTIMAL
    assert len(observed_gaps) >= 2
    assert observed_gaps[:-1] == [0] * (len(observed_gaps) - 1)
    assert observed_gaps[-1] == 0.005


def test_below_reserve_fixed_commands_cannot_be_replaced_by_grid_following():
    """The first solar-powered recovery interval must keep its explicit -4000 W charge even with zero grid exchange."""
    from open_energy_planner.installation.commands import plan_document
    from open_energy_planner.synthetic import capture

    base = problem(grid=0)
    value = replace(
        base,
        batteries=(replace(base.batteries[0], can_follow_grid=True),),
        inverters=(SolarInverter("inv", 4000, 1, True),),
        pv_sources=(PVUnit("roof", "inv", False),),
        intervals=tuple(
            replace(interval, pv_kwh=1, pv_sources=(("roof", 1),)) for interval in base.intervals
        ),
    )
    result = HighsSolver().solve(value)
    validate(value, result.plan)
    snapshot = replace(capture(START), problem=value)
    document = plan_document(snapshot, result, result.plan.costs, START)
    assert document["steps"][0]["devices"]["battery"] == {
        "kind": "battery",
        "mode": "fixed_power",
        "power_w": -4000,
        "dispatch": {
            "mode": "fixed_power",
            "objective": None,
            "charge_source": "surplus_only",
            "discharge_destination": "disabled",
            "charge_limit_w": 4000,
            "discharge_limit_w": 0,
        },
    }


@pytest.mark.parametrize("mandatory", [False, True])
def test_measured_below_reserve_catalogue_and_default_hash_are_exact(mandatory):
    """Status follows real stored energy, optional/mandatory policy survives serialization, and false adds no old hash field."""
    import json
    from types import SimpleNamespace

    from custom_components.open_energy_planner.protocol import validate_device_configuration
    from open_energy_planner.installation.api import catalogue
    from open_energy_planner.installation.model import Installation, InstalledBattery
    from open_energy_planner.installation.storage import document, parse
    from open_energy_planner.synthetic import capture

    installed = InstalledBattery(
        "battery",
        "inv",
        "sensor.soc",
        "sensor.power",
        2,
        4000,
        4000,
        minimum_soc=50,
        recover_reserve=mandatory,
        can_follow_grid=True,
    )
    definition = Installation(
        "sensor.grid", 4000, 4000, (SolarInverter("inv", 4000, 1),), (installed,)
    )
    assert parse(json.loads(json.dumps(document(definition)))) == definition
    assert ("recover_reserve" in document(definition)["batteries"][0]) is mandatory
    assert installed.state(25).initial_kwh == 0.5
    store, solar = SimpleNamespace(current=definition), SimpleNamespace(configuration=None)
    device = catalogue(store, solar)[0]
    validate_device_configuration(device)
    assert device["reserve_status"] == "measurement_unavailable"
    assert device["configuration"]["recover_reserve"] is mandatory
    assert device["can_follow_grid"] is device["configuration"]["can_follow_grid"] is True
    below = replace(
        capture(datetime.now(UTC)),
        problem=replace(
            problem(mandatory=mandatory),
            batteries=(BatteryState("battery", "inv", installed.state(25)),),
        ),
    )
    assert catalogue(store, solar, below)[0]["reserve_status"] == (
        "recovery_required" if mandatory else "below_reserve"
    )
    full = replace(
        below,
        problem=replace(
            below.problem, batteries=(BatteryState("battery", "inv", installed.state(75)),)
        ),
    )
    assert catalogue(store, solar, full)[0]["reserve_status"] == "reserve_satisfied"
    for offset in (-5, 5):
        invalid = replace(below, measured_at=datetime.now(UTC) + timedelta(minutes=offset))
        assert catalogue(store, solar, invalid)[0]["reserve_status"] == "measurement_unavailable"
