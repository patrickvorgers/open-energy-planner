"""Independent phase-assignment, compatibility and physical import scenarios."""

from dataclasses import replace
from datetime import timedelta
from itertools import product

import pytest

from custom_components.open_energy_planner.protocol import Plan
from open_energy_planner.appliances.cycles.model import ApplianceWork, CycleProfile
from open_energy_planner.appliances.ev.model import AC_EFFICIENCY_DEFAULTS, charging_profile, refine
from open_energy_planner.core.electrical import (
    effective_charge_phases,
    ev_works_without_phase_room,
    nominal_phase_voltage,
    normalize_phase,
)
from open_energy_planner.forecast_selection.evaluation import frozen_commands
from open_energy_planner.installation.commands import execution_document, plan_document
from open_energy_planner.installation.model import (
    BatteryState,
    Installation,
    InstallationProblem,
    PVUnit,
    island_problem,
)
from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.adapters.highs.installation import InstallationModelFactory
from open_energy_planner.optimization.adapters.highs.replay import dispatch
from open_energy_planner.optimization.domain import Battery, Interval
from open_energy_planner.planning import InputSnapshot
from open_energy_planner.solar.calculation.model import SolarInverter
from tests.app.ev.support.solver import work
from tests.app.installation.test_installation import START, solve


@pytest.mark.parametrize(
    ("capability", "point", "connection"),
    tuple(product((None, 1, 3), ("", "L1", "L2", "L3", "3"), (1, 3))),
)
def test_effective_ev_wiring(capability, point, connection):
    """Cover both capability counts, each charger assignment and the total-only fallback."""
    if not capability or not point:
        expected = (None, "")
    elif connection == 1:
        expected = (1, "L1")
    elif capability == 3 and point == "3":
        expected = (3, "3")
    else:
        expected = (1, "L1" if point == "3" else point)
    assert effective_charge_phases(capability, point, connection) == expected


@pytest.mark.parametrize(
    ("capability", "charger_phase", "connection", "power", "efficiency", "assignment"),
    [
        (3, "L2", 3, 3680, ((2300, 82), (3680, 85)), "L2"),
        (3, "3", 3, 11040, ((11000, 90),), "3"),
        (3, "3", 1, 11040, ((2300, 82), (3680, 85)), "L1"),
        (1, "3", 3, 3680, ((3680, 85),), "L1"),
    ],
)
def test_configured_ev_rating_and_curve(
    capability, charger_phase, connection, power, efficiency, assignment
):
    """Keep the configured AC limit and select the curve for the effective phases."""
    ratings = {1: (3680, 85), 3: (11000, 90)}
    watts, percent = ratings[capability]
    car = {
        "charging_phases": capability,
        "maximum_w": 3680 if capability == 1 else 11040,
        "efficiency_stages": [{"power_w": watts, "efficiency_percent": percent}],
    }
    charger = {"phase": charger_phase, "maximum_w": 22080 if charger_phase == "3" else 3680}
    assert charging_profile(car, charger, connection) == (power, efficiency, assignment)


@pytest.mark.parametrize(("import_w", "expected"), [(9100, 1), (9200, 1), (9300, 3)])
def test_legacy_connection_threshold(import_w, expected):
    """Infer a historical installation without changing its archived document."""
    settings = Installation("sensor.grid", import_w, 4000)
    assert settings.effective_connection_phases == expected
    assert "connection_phases" not in settings.record()


def test_nominal_voltage_is_country_specific_for_setup():
    """Use local voltage to suggest a total limit when a fuse is entered."""
    assert nominal_phase_voltage("NL") == 230
    assert nominal_phase_voltage("US") == 120


@pytest.mark.parametrize("phase", ["L2", "L3", "3"])
def test_single_phase_installation_rejects_incompatible_inverter(phase):
    """Reject an inverter assigned outside the one phase available at the grid connection."""
    inverter = SolarInverter("battery", 5000, phase=phase)
    with pytest.raises(ValueError, match="Invalid phase assignment"):
        Installation("sensor.grid", 9200, 5000, (inverter,), connection_phases=1)


def test_empty_inverter_phase_preserves_record_shape():
    """Normalize whitespace and case without adding an empty key to archived records."""
    assert normalize_phase(" l2 ") == "L2"
    assert (
        SolarInverter("battery", 5000, phase=" ").record()
        == SolarInverter("battery", 5000).record()
    )
    assert "phase" not in SolarInverter("battery", 5000).record()


def _phase_scenario(inverter_phase, ev_phase, ev_w=3680, *, house_kw=1.2):
    """One cheap quarter with explicit EV demand, household load and a 10 kW battery."""
    interval = Interval(START, 0.25, -0.5, 0, house_kw * 0.25, 0)
    inverter = SolarInverter("inverter", 10_000, 1, phase=inverter_phase)
    battery = BatteryState(
        "battery", "inverter", Battery(10, 0, charge_limit_w=10_000, discharge_limit_w=10_000)
    )
    ev = work(
        ready_at=START,
        target_soc=100,
        initial_soc=0,
        maximum_w=ev_w,
        minimum_w=ev_w,
        deadline=START + timedelta(minutes=15),
        phase=ev_phase,
    )
    inputs = InstallationProblem(
        (interval,), (inverter,), (battery,), (), 17_250, 0, connection_phases=3
    )
    return refine(inputs, (ev,))


def test_exact_ev_phase_headroom_and_fixed_power_admission():
    """Admit an exact fit but reject larger AC draw on the constrained phase."""
    exact = _phase_scenario("3", "3", 4100, house_kw=9.7)
    interval = exact.intervals[0]
    assert not ev_works_without_phase_room(exact, interval, 4600)
    larger = _phase_scenario("3", "3", 4101, house_kw=9.7)
    assert ev_works_without_phase_room(larger, interval, 4600)


def test_unassigned_phases_produce_the_same_native_result():
    """Replay the unrestricted 14.88 kW case with and without a connection declaration."""
    configured = _phase_scenario("", "")
    previous = replace(configured, connection_phases=None)
    expected, actual = solve(previous).plan, solve(configured).plan
    assert actual == expected
    assert sum(flow.grid_import for flow in actual.flows) / 0.25 == pytest.approx(14.88)
    assert (0.4 + 3.68 + 10 / 3) * 1000 / 230 == pytest.approx(32.2, abs=0.1)
    assert (0.4 + 10 / 3) * 1000 / 230 == pytest.approx(16.2, abs=0.1)


@pytest.mark.parametrize(
    ("inverter", "charger", "ev_w", "expected_charge_w"),
    [
        ("L2", "L1", 3680, 5350),
        ("L1", "L1", 3680, 1670),
        ("3", "3", 11000, 5050),
    ],
)
def test_optimizer_enforces_battery_phase_room(inverter, charger, ev_w, expected_charge_w):
    """Allocate 5.75 kW per phase before subtracting house and scheduled EV draw."""
    inputs = _phase_scenario(inverter, charger, ev_w)
    plan = solve(inputs).plan
    assert plan.flows[0].ev[0].power_w == ev_w
    assert sum(flow.inverters[0].import_kwh for flow in plan.flows) / 0.25 * 1000 == pytest.approx(
        expected_charge_w
    )
    assert sum(flow.grid_import for flow in plan.flows) / 0.25 * 1000 == pytest.approx(
        1200 + ev_w + expected_charge_w
    )


@pytest.mark.parametrize(
    ("import_w", "house_kw", "battery_limit_kw", "total_kw", "phase_draw_kw"),
    [
        (17_250, 0, 6.21, 9.89, (5.75, 2.07, 2.07)),
        (17_250, 1.2, 5.01, 9.89, (5.75, 2.07, 2.07)),
        (15_000, 1.2, 2.76, 7.64, (5.0, 1.32, 1.32)),
    ],
)
def test_balanced_inverter_uses_the_configured_import_limit(
    import_w, house_kw, battery_limit_kw, total_kw, phase_draw_kw
):
    """The configured aggregate divides by three with no hidden charging deduction."""
    inputs = replace(_phase_scenario("3", "L1", house_kw=house_kw), grid_import_limit_w=import_w)
    plan = solve(inputs).plan
    battery_kw = sum(flow.inverters[0].import_kwh for flow in plan.flows) / 0.25
    ev_kw = sum(flow.ev[0].ac_kwh for flow in plan.flows) / 0.25
    phase_kw = (house_kw + battery_kw) / 3
    assert ev_kw == pytest.approx(3.68)
    assert battery_kw == pytest.approx(battery_limit_kw)
    assert (phase_kw + ev_kw, phase_kw, phase_kw) == pytest.approx(phase_draw_kw)
    assert sum(flow.grid_import for flow in plan.flows) / 0.25 == pytest.approx(total_kw)


def test_zero_import_grid_limit_remains_active_for_mapped_load():
    """PV cannot offset mapped grid draw, while the actual island may use local generation."""
    original = _phase_scenario("L2", "L1", house_kw=0)
    sunlight = tuple(3.68 * step.duration_h for step in original.intervals)
    intervals = tuple(
        replace(step, pv_kwh=energy, pv_sources=(("roof", energy),))
        for step, energy in zip(original.intervals, sunlight, strict=True)
    )
    grid = replace(
        original,
        intervals=intervals,
        inverters=(*original.inverters, SolarInverter("pv", 5000, 1, phase="L1")),
        pv_sources=(PVUnit("roof", "pv", True),),
        grid_import_limit_w=0,
    )
    on_grid = solve(grid).plan
    assert sum(flow.ev[0].ac_kwh for flow in on_grid.flows) == 0
    in_island = solve(island_problem(grid)).plan
    assert sum(flow.grid_import for flow in in_island.flows) == 0
    assert sum(flow.ev[0].ac_kwh for flow in in_island.flows) == pytest.approx(0.92)
    with pytest.raises(ValueError, match="Phase import limit"):
        validate(grid, in_island)


def test_optimizer_enforces_single_phase_connection():
    """The house, vehicle and L1 battery share one phase under the 6.9 kW contract limit."""
    configured = _phase_scenario("L1", "L1")
    inputs = replace(configured, connection_phases=1, grid_import_limit_w=6900)
    plan = solve(inputs).plan
    assert sum(flow.inverters[0].import_kwh for flow in plan.flows) / 0.25 == pytest.approx(2.02)
    assert sum(flow.grid_import for flow in plan.flows) / 0.25 == pytest.approx(6.9)


def test_phase_budget_reuses_the_existing_native_variables():
    """L1 dominates the two phases with only balanced demand, so add one row per interval."""
    constrained = _phase_scenario("3", "L1")
    baseline = replace(constrained, connection_phases=None)
    factory = InstallationModelFactory()
    original = factory.build(baseline).context.native
    phase_limited = factory.build(constrained).context.native
    assert phase_limited.getNumCol() == original.getNumCol()
    assert phase_limited.getNumRow() - original.getNumRow() == len(constrained.intervals)


def test_unmapped_ev_and_shiftable_load_keep_aggregate_battery_headroom():
    """An unmapped EV stays in total import alongside a shared, solver-scheduled cycle."""
    inputs = _phase_scenario("3", "")
    cycle = ApplianceWork(
        "wash", "sensor.washer", START, START + timedelta(hours=1), CycleProfile((1500,))
    )
    inputs = replace(inputs, grid_import_limit_w=15_000, appliances=(cycle,))
    plan = solve(inputs).plan
    assert dict(plan.appliance_starts)["wash"] == START
    battery_kw = sum(flow.inverters[0].import_kwh for flow in plan.flows) / 0.25
    assert battery_kw == pytest.approx(8.62)
    assert sum(flow.grid_import for flow in plan.flows) / 0.25 == pytest.approx(15)
    validate(inputs, plan)


def test_independent_validation_rejects_the_aggregate_only_plan():
    """The old feasible 14.88 kW flow violates L1 when the new wiring is installed."""
    constrained = _phase_scenario("3", "L1")
    unconstrained = _phase_scenario("", "")
    with pytest.raises(ValueError, match="Phase import limit"):
        validate(constrained, solve(unconstrained).plan)


@pytest.mark.parametrize("capability", [None, 3])
def test_battery_leaves_room_when_required_ev_power_does_not_fit(capability):
    """A fixed L1 charger needs 6 kW against 5.35 kW of headroom. It cannot run, and battery AC charging remains off."""
    car = {"charging_phases": capability, "maximum_w": 11000}
    point = {"phase": "L1", "maximum_w": 6000}
    power, stages, phase = charging_profile(car, point, 3)
    assert (power, phase) == (6000, "L1")
    assert stages == (AC_EFFICIENCY_DEFAULTS[1] if capability == 3 else ())
    inputs = _phase_scenario("L2", phase, ev_w=power)
    plan = solve(inputs).plan
    assert sum(flow.ev[0].ac_kwh for flow in plan.flows) == 0
    assert sum(flow.inverters[0].import_kwh for flow in plan.flows) == 0
    assert sum(flow.grid_import for flow in plan.flows) == pytest.approx(0.3)

    aggregate_only = replace(inputs, ev_work=(replace(inputs.ev_work[0], phase=""),))
    old_plan = solve(aggregate_only).plan
    assert sum(flow.ev[0].ac_kwh for flow in old_plan.flows) == pytest.approx(1.5)
    with pytest.raises(ValueError, match="Phase import limit"):
        validate(inputs, old_plan)


def test_battery_can_charge_after_ev_target_is_reached_before_its_deadline():
    """Release EV headroom in the last quarter once the earlier quarter met the target."""
    first = Interval(START, 0.25, 0.2, 0, 0, 0)
    last = Interval(START + timedelta(minutes=15), 0.25, -0.5, 0, 2.25, 0)
    session = work(
        ready_at=START,
        deadline=START + timedelta(minutes=30),
        phase="L1",
        maximum_w=3680,
    )
    existing = _phase_scenario("L2", "L1")
    inputs = refine(replace(existing, intervals=(first, last), ev_work=()), (session,))
    plan = solve(inputs).plan
    assert sum(
        flow.ev[0].stored_kwh
        for step, flow in zip(inputs.intervals, plan.flows, strict=True)
        if step.start < last.start
    ) == pytest.approx(session.required_kwh)
    assert sum(
        flow.inverters[0].import_kwh
        for step, flow in zip(inputs.intervals, plan.flows, strict=True)
        if step.start >= last.start
    ) == pytest.approx(0.6875)
    validate(inputs, plan)


def _meter_problem(phase, maximum_w, *, connection=3):
    """Provide balanced demand, L1 solar and a charged battery."""
    interval = Interval(START, 0.25, 0.25, -0.10, 0.75, 0.2385, pv_sources=(("roof", 0.2385),))
    battery = BatteryState(
        "battery",
        "storage",
        Battery(10, 9.3, minimum_kwh=1, charge_limit_w=3000, discharge_limit_w=maximum_w),
        can_follow_grid=True,
    )
    return InstallationProblem(
        (interval,),
        (
            SolarInverter("storage", 5000, 1, phase=phase),
            SolarInverter("solar", 5000, 1, phase="L1"),
        ),
        (battery,),
        (PVUnit("roof", "solar", False),),
        17250 if connection == 3 else 5750,
        5000,
        connection_phases=connection,
    )


@pytest.mark.parametrize(
    ("phase", "maximum_w", "expected_mode", "charge_cap_w", "discharge_cap_w"),
    [
        ("3", 3000, "zero_grid", 3000, 3000),
        ("3", 2026, "zero_grid", 3000, 2026),
        ("3", 2025, "zero_grid", 3000, 2025),
        ("L1", 3000, "zero_grid", 3000, 3000),
        ("L2", 3000, "zero_grid", 3000, 3000),
        ("L3", 3000, "zero_grid", 3000, 3000),
        ("", 3000, "zero_grid", 3000, 3000),
    ],
)
def test_meter_following_uses_the_sum_of_three_phases(
    phase, maximum_w, expected_mode, charge_cap_w, discharge_cap_w
):
    """Publish bounded whole-meter commands for mapped batteries in an uneven solar scenario."""
    inputs = _meter_problem(phase, maximum_w)
    result = solve(inputs)
    discharge_w = min(2046, maximum_w)
    assert result.plan.flows[0].batteries[0].discharge_kwh == pytest.approx(discharge_w / 4000)
    assert result.plan.flows[0].grid_import == pytest.approx((2046 - discharge_w) / 4000)

    snapshot = InputSnapshot("phase", "config", START, "measurement", "forecast", "prices", inputs)
    document = plan_document(snapshot, result, result.plan.costs, START)
    packet = Plan.parse(execution_document(document), "config")
    command = packet.steps[0].command
    target = command.devices[0]
    assert command.grid_control_mode == expected_mode
    assert target.dispatch.charge_limit_w == charge_cap_w
    assert target.dispatch.discharge_limit_w == discharge_cap_w
    assert target.dispatch.charge_source == ("surplus_only" if charge_cap_w else "disabled")
    assert target.dispatch.discharge_destination == "self_consumption_only"
    assert target.power_w == (None if expected_mode == "zero_grid" else discharge_w)


@pytest.mark.parametrize(
    ("phase", "charge_cap_w", "discharge_cap_w"),
    [("", 3000, 3000), ("L1", 3000, 3000)],
)
def test_one_phase_connection_follows_its_whole_meter(phase, charge_cap_w, discharge_cap_w):
    """Use the same L1 meter for both a mapped and a legacy installation."""
    inputs = _meter_problem(phase, 3000, connection=1)
    result = solve(inputs)
    assert result.plan.flows[0].grid_import == 0
    snapshot = InputSnapshot("phase", "config", START, "measurement", "forecast", "prices", inputs)
    document = plan_document(snapshot, result, result.plan.costs, START)
    packet = Plan.parse(execution_document(document), "config")
    command = packet.steps[0].command
    assert command.grid_control_mode == "zero_grid"
    assert command.devices[0].dispatch.charge_limit_w == charge_cap_w
    assert command.devices[0].dispatch.discharge_limit_w == discharge_cap_w


@pytest.mark.parametrize(
    ("connection", "phase", "island_mode", "expected_mode"),
    [
        (1, "L1", False, "zero_grid"),
        (1, "L1", True, "inactive"),
        (3, "3", False, "zero_grid"),
        (3, "L1", False, "zero_grid"),
        (3, "L2", False, "zero_grid"),
        (3, "L3", False, "zero_grid"),
        (3, "L1", True, "inactive"),
        (3, "3", True, "inactive"),
    ],
)
def test_phase_grid_following_can_charge_from_solar_on_eligible_inverters(
    connection, phase, island_mode, expected_mode
):
    """Follow both directions with 3 kW caps when connected and keep the island charge fixed."""
    inputs = _meter_problem(phase, 3000, connection=connection)
    interval = replace(
        inputs.intervals[0],
        load_kwh=0.25,
        pv_kwh=0.55,
        pv_sources=(("roof", 0.55),),
    )
    battery = replace(
        inputs.batteries[0], battery=replace(inputs.batteries[0].battery, initial_kwh=5)
    )
    inputs = replace(
        inputs,
        intervals=(interval,),
        inverters=(replace(inputs.inverters[0], hybrid=True),),
        batteries=(battery,),
        pv_sources=(replace(inputs.pv_sources[0], inverter_id="storage"),),
    )
    if island_mode:
        inputs = island_problem(inputs)
    result = solve(inputs)
    assert result.plan.flows[0].grid_import == pytest.approx(0)
    assert result.plan.flows[0].batteries[0].charge_kwh == pytest.approx(0.30)

    snapshot = InputSnapshot(
        "phase",
        "config",
        START,
        "measurement",
        "forecast",
        "prices",
        inputs,
        island_mode=island_mode,
    )
    document = plan_document(snapshot, result, result.plan.costs, START)
    packet = Plan.parse(execution_document(document), "config")
    command = packet.steps[0].command
    target = command.devices[0]
    assert command.grid_control_mode == expected_mode
    assert target.power_w == (None if expected_mode == "zero_grid" else -1200)
    assert target.dispatch.charge_source == "surplus_only"
    assert target.dispatch.charge_limit_w == (1200 if island_mode else 3000)
    assert target.dispatch.discharge_destination == (
        "disabled" if island_mode else "self_consumption_only"
    )
    assert target.dispatch.discharge_limit_w == (0 if island_mode else 3000)

    if expected_mode == "zero_grid":
        commands = frozen_commands(document["steps"], START, START + timedelta(minutes=15))
        higher_solar = replace(interval, pv_kwh=0.75, pv_sources=(("roof", 0.75),))
        flow, _ = dispatch(inputs, higher_solar, {"battery": 5}, commands)
        assert flow.batteries[0].charge_kwh == pytest.approx(0.50)
        assert flow.grid_export == pytest.approx(0)
        no_solar = replace(interval, pv_kwh=0, pv_sources=(("roof", 0),))
        flow, _ = dispatch(inputs, no_solar, {"battery": 5}, commands)
        assert flow.batteries[0].charge_kwh == pytest.approx(0)
        assert flow.batteries[0].discharge_kwh == pytest.approx(0.25)
        assert flow.grid_import == pytest.approx(0)


def test_grid_following_cannot_widen_unattributed_charging(monkeypatch):
    """Keep surplus charging directional when its validated route evidence cannot be projected."""
    inputs = _meter_problem("3", 3000)
    opening = replace(inputs.intervals[0], load_kwh=0.05)
    unit = inputs.batteries[0]
    unit = replace(unit, battery=replace(unit.battery, initial_kwh=5))
    inputs = replace(inputs, intervals=(opening,), batteries=(unit,))
    result = solve(inputs)
    assert result.plan.flows[0].batteries[0].charge_kwh > 0
    assert result.plan.flows[0].grid_import == pytest.approx(0)
    monkeypatch.setattr(
        "open_energy_planner.installation.commands.battery_flow_attribution", lambda *_args: []
    )
    snapshot = InputSnapshot("phase", "config", START, "measurement", "forecast", "prices", inputs)
    document = plan_document(snapshot, result, result.plan.costs, START)
    packet = Plan.parse(execution_document(document), "config")
    assert packet.steps[0].command.grid_control_mode == "inactive"
    assert packet.steps[0].command.devices[0].dispatch.discharge_limit_w == 0


@pytest.mark.parametrize("inverter_phase", ["3", "L1"])
@pytest.mark.parametrize("surplus_first", [True, False])
def test_grid_following_reverses_within_one_quarter(surplus_first, inverter_phase):
    """Cover 1.26 kW of net demand or absorb solar surplus with the same archived command."""
    inputs = _meter_problem(inverter_phase, 3000)
    opening = replace(
        inputs.intervals[0], load_kwh=0.315, pv_kwh=0.55, pv_sources=(("roof", 0.55),)
    )
    unit = replace(
        inputs.batteries[0],
        battery=replace(inputs.batteries[0].battery, initial_kwh=5),
    )
    inputs = replace(
        inputs,
        intervals=(opening,),
        inverters=(replace(inputs.inverters[0], hybrid=True),),
        batteries=(unit,),
        pv_sources=(replace(inputs.pv_sources[0], inverter_id="storage"),),
    )
    result = solve(inputs)
    snapshot = InputSnapshot("phase", "config", START, "measurement", "forecast", "prices", inputs)
    document = plan_document(snapshot, result, result.plan.costs, START)
    packet = Plan.parse(execution_document(document), "config")
    command = packet.steps[0].command
    target = command.devices[0].dispatch
    assert command.grid_control_mode == "zero_grid"
    assert target.charge_source == "surplus_only"
    assert target.charge_limit_w == 3000
    assert target.discharge_limit_w == 3000
    assert target.discharge_destination == "self_consumption_only"

    commands = frozen_commands(document["steps"], START, START + timedelta(minutes=15))
    stored = {"battery": 5}
    for index, surplus in enumerate((surplus_first, not surplus_first)):
        # In 7.5 minutes 1.26 kW uses 0.1575 kWh and 2.2 kW of PV supplies 0.275 kWh.
        solar_kwh = 0.275 if surplus else 0
        realized = replace(
            opening,
            start=START + timedelta(minutes=7.5 * index),
            duration_h=0.125,
            load_kwh=0.1575,
            pv_kwh=solar_kwh,
            pv_sources=(("roof", solar_kwh),),
        )
        flow, _ = dispatch(inputs, realized, stored, commands)
        battery_flow = flow.batteries[0]
        assert flow.grid_import == pytest.approx(0)
        assert flow.grid_export == pytest.approx(0)
        assert battery_flow.charge_kwh == pytest.approx(0.1175 if surplus else 0)
        assert battery_flow.discharge_kwh == pytest.approx(0 if surplus else 0.1575)
        stored["battery"] = battery_flow.end_kwh


@pytest.mark.parametrize("island_mode", [False, True])
def test_grid_following_preserves_calibration_hold_and_island_permissions(island_mode):
    """Even a zero-exchange interval cannot switch a held battery or enable island grid following."""
    inputs = _meter_problem("3", 3000)
    opening = replace(inputs.intervals[0], load_kwh=0.2385)
    unit = inputs.batteries[0]
    unit = replace(
        unit,
        battery=replace(unit.battery, initial_kwh=10),
        calibration_hold_until=None if island_mode else START + timedelta(minutes=15),
    )
    inputs = replace(inputs, intervals=(opening,), batteries=(unit,))
    if island_mode:
        inputs = island_problem(inputs)
    result = solve(inputs)
    assert result.plan.flows[0].grid_import == pytest.approx(0)
    assert result.plan.flows[0].grid_export == pytest.approx(0)
    snapshot = InputSnapshot(
        "phase",
        "config",
        START,
        "measurement",
        "forecast",
        "prices",
        inputs,
        island_mode=island_mode,
    )
    document = plan_document(snapshot, result, result.plan.costs, START)
    packet = Plan.parse(execution_document(document), "config")
    command = packet.steps[0].command
    assert command.grid_control_mode == "inactive"
    assert command.devices[0].dispatch.discharge_limit_w == 0


@pytest.mark.parametrize("second_segment_w", [0, 2046])
def test_phase_grid_following_uses_one_permission_across_billing_segments(second_segment_w):
    """Keep one control decision when a tariff boundary splits the original quarter."""
    inputs = _meter_problem("3", 3000)
    first = replace(
        inputs.intervals[0],
        duration_h=0.125,
        load_kwh=0.375,
        pv_kwh=0.11925,
        pv_sources=(("roof", 0.11925),),
        control_group="quarter",
    )
    second = replace(
        first,
        start=START + timedelta(seconds=450),
        load_kwh=second_segment_w / 8000,
        buy_price=0.30,
        pv_kwh=0,
        pv_sources=(("roof", 0),),
    )
    inputs = replace(inputs, intervals=(first, second))
    result = solve(inputs)
    snapshot = InputSnapshot("phase", "config", START, "measurement", "forecast", "prices", inputs)
    document = plan_document(snapshot, result, result.plan.costs, START)
    packet = Plan.parse(execution_document(document), "config")
    if second_segment_w:
        (step,) = packet.steps
        assert step.command.grid_control_mode == "zero_grid"
        assert step.command.devices[0].dispatch.charge_limit_w == 3000
        assert step.command.devices[0].dispatch.discharge_limit_w == 3000
    else:
        assert [step.command.grid_control_mode for step in packet.steps] == ["inactive", "inactive"]
        assert [step.command.devices[0].power_w for step in packet.steps] == [2046, 2046]


@pytest.mark.parametrize("phase", ["3", "L1"])
@pytest.mark.parametrize(
    ("stored_kwh", "realized_load_w", "grid_import_w", "grid_export_w", "discharge_w"),
    [(9.3, 4000, 1000, 0, 2046), (9.3, 0, 0, 954, 0), (0.9, 3000, 2046, 0, 0)],
)
def test_forecast_replay_obeys_the_published_three_phase_dispatch(
    phase, stored_kwh, realized_load_w, grid_import_w, grid_export_w, discharge_w
):
    """Preserve a legacy phase-mapped command that archived discharge only up to 2,046 W."""
    inputs = _meter_problem(phase, 3000)
    (battery,) = inputs.batteries
    restoring = replace(battery, battery=replace(battery.battery, recover_reserve=True))
    inputs = replace(inputs, batteries=(restoring,))
    snapshot = InputSnapshot("phase", "config", START, "measurement", "forecast", "prices", inputs)
    result = solve(inputs)
    document = plan_document(snapshot, result, result.plan.costs, START)
    commands = frozen_commands(document["steps"], START, START + timedelta(minutes=15))
    commands["battery"]["dispatch"].update(
        charge_source="disabled", charge_limit_w=0, discharge_limit_w=2046
    )
    realized = replace(inputs.intervals[0], load_kwh=realized_load_w / 4000)
    flow, _ = dispatch(inputs, realized, {"battery": stored_kwh}, commands)
    assert flow.batteries[0].charge_kwh == 0
    assert flow.batteries[0].discharge_kwh == pytest.approx(discharge_w / 4000)
    assert flow.grid_import == pytest.approx(grid_import_w / 4000)
    assert flow.grid_export == pytest.approx(grid_export_w / 4000)
