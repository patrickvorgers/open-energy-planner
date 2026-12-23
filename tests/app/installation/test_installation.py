"""Independent multi-inverter scenarios for installation compilation, physics and commands."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import highspy
import pytest

from open_energy_planner.installation.model import (
    BatteryState,
    Installation,
    InstallationProblem,
    InstalledBattery,
    PVUnit,
)
from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.optimization.adapters.highs.installation import InstallationModelFactory
from open_energy_planner.optimization.domain import Battery, Interval, SolveOptions, Status
from open_energy_planner.optimization.export_bonus import ExportBonus
from open_energy_planner.solar.calculation.model import SolarInverter
from tests.database.support.archive import corrupt_document, list_documents, make_store

START = datetime(2026, 6, 20, 0, tzinfo=UTC)


def problem(
    *,
    prices=(1, 3),
    loads=(0, 1),
    pv=(0, 0),
    efficiency=1,
    initial=0,
    hybrid=True,
    curtail=False,
    grid=4000,
):
    """Declare a 1 kWh battery with ideal cell efficiency and an independently specified converter."""
    return InstallationProblem(
        tuple(
            Interval(
                START + timedelta(hours=interval_index),
                1,
                price,
                0,
                load,
                production,
                pv_sources=(("pv", production),),
            )
            for interval_index, (price, load, production) in enumerate(
                zip(prices, loads, pv, strict=True)
            )
        ),
        (SolarInverter("inverter", 1000, efficiency, hybrid),),
        (
            BatteryState(
                "battery",
                "inverter",
                Battery(1, initial, charge_limit_w=1000, discharge_limit_w=1000),
            ),
        ),
        (PVUnit("pv", "inverter", curtail),),
        grid,
        4000,
    )


def solve(inputs):
    """Run the production HiGHS lifecycle and always independently check a returned usable candidate."""
    result = HighsSolver().solve(inputs)
    if result.plan:
        validate(inputs, result.plan)
    return result


@pytest.mark.parametrize(
    ("earlier", "later", "error_type", "message"),
    [
        (
            {"intervals": ()},
            {"export_bonuses": []},
            ValueError,
            "At least one immutable interval is required",
        ),
        (
            {"export_bonuses": []},
            {"grid_import_limit_w": -1},
            ValueError,
            "At most eight immutable export bonus rules are supported",
        ),
        (
            {"grid_import_limit_w": -1},
            {"thermal_work": (None,)},
            ValueError,
            "grid_import_limit_w must be finite and non-negative",
        ),
        (
            {"thermal_work": (None,)},
            {"reserve_checkpoints": (None,)},
            ValueError,
            "Invalid thermal storage work",
        ),
        (
            {"reserve_checkpoints": (None,)},
            {"ev_work": (None,)},
            ValueError,
            "Invalid original reserve checkpoints",
        ),
        (
            {"ev_work": (None,)},
            {"appliances": (None,)},
            ValueError,
            "Invalid or multiply connected EV work",
        ),
        (
            {"appliances": (None,)},
            {"inverters": []},
            ValueError,
            "Invalid or overlapping appliance work",
        ),
        (
            {"inverters": []},
            {"terminal_valuations": [None]},
            TypeError,
            "Physical collections must be immutable",
        ),
        (
            {"terminal_valuations": [None]},
            {"pv_sources": (PVUnit("battery", "inverter", False),)},
            TypeError,
            "Immutable terminal valuations required",
        ),
    ],
)
def test_installation_problem_preserves_validation_precedence(earlier, later, error_type, message):
    """Report the same first issue when independent parts of an installation are invalid."""
    with pytest.raises(error_type) as error:
        replace(problem(), **earlier, **later)

    assert str(error.value) == message


@pytest.mark.parametrize(
    ("changes", "error_type", "message"),
    [
        (
            {"inverters": [], "additional_grid_power_entities": ["sensor.other"]},
            TypeError,
            "Installation collections must be immutable",
        ),
        (
            {"additional_grid_power_entities": ["sensor.other"]},
            TypeError,
            "Invalid additional grid power sensors",
        ),
        (
            {"additional_grid_power_entities": ("switch.other",)},
            ValueError,
            "Grid measurements require sensors",
        ),
        (
            {"additional_grid_export_entities": ("sensor.upperCase",)},
            ValueError,
            "Invalid additional grid export sensors",
        ),
        (
            {"additional_grid_export_entities": ("sensor.extra",)},
            ValueError,
            "Grid export requires its first cumulative meter",
        ),
        (
            {"inverters": ()},
            ValueError,
            "Battery inverter reference missing",
        ),
        ({}, ValueError, "Measurement roles must be disjoint"),
    ],
)
def test_installation_settings_keep_topology_and_measurement_rejection_order(
    changes, error_type, message
):
    """Keep independent topology and meter-role checks in their established rejection order."""
    battery = InstalledBattery("battery", "inverter", "sensor.soc", "sensor.power", 2, 3000, 3000)
    settings = Installation(
        "sensor.grid", 4000, 4000, (SolarInverter("inverter", 3000),), (battery,)
    )
    with pytest.raises(error_type) as error:
        replace(settings, grid_power_entity="sensor.power", **changes)
    assert str(error.value) == message


def test_export_bonus_rules_match_every_billing_segment_and_have_unique_ids():
    """Reject a rule missing one hour and prevent two aligned rules sharing a quota identity."""
    inputs = problem()
    partial = ExportBonus("bonus", (1,), (0.5,), ("period",), 0)
    aligned = ExportBonus("bonus", (1, 2), (0.5, 0.5), ("period", "period"), 0)
    with pytest.raises(ValueError, match="^Export bonuses require aligned billing segments$"):
        replace(inputs, export_bonuses=(partial,))
    with pytest.raises(ValueError, match="^Duplicate export bonus rule$"):
        replace(inputs, export_bonuses=(aligned, aligned))


def test_pv_command_and_interval_source_identities_are_unambiguous():
    """A source cannot share a battery command ID or appear twice in one interval."""
    inputs = problem()
    with pytest.raises(ValueError, match="^Ambiguous command identities$"):
        replace(inputs, pv_sources=(PVUnit("battery", "inverter", False),))

    first, second = inputs.intervals
    duplicated = replace(first, pv_sources=(("pv", 0), ("pv", 0)))
    with pytest.raises(ValueError, match="^Per-source PV quantities required$"):
        replace(inputs, intervals=(duplicated, second))


def test_reserve_checkpoints_keep_unique_interval_ends_in_order():
    """Reject repeated and reversed checkpoint ends even when each occurs in the horizon."""
    inputs = problem()
    first_end = START + timedelta(hours=1)
    second_end = START + timedelta(hours=2)
    ordered = (first_end, second_end)
    assert replace(inputs, reserve_checkpoints=ordered).reserve_checkpoints == ordered
    for checkpoints in ((first_end, first_end), (second_end, first_end)):
        with pytest.raises(ValueError, match="^Invalid original reserve checkpoints$"):
            replace(inputs, reserve_checkpoints=checkpoints)


@pytest.mark.planner_scenario
def test_installation_charges_cheap_and_discharges_expensive_without_aggregating_state():
    """Buying 1 kWh at 1 and using it against price 3 costs exactly 1, with whole -1000/+1000 W commands."""
    inputs = problem()
    result = solve(inputs)
    assert result.status == Status.OPTIMAL
    assert result.plan.costs.cash_cost == pytest.approx(1)
    assert result.plan.flows[0].batteries[0].charge_kwh == pytest.approx(1)
    assert result.plan.flows[1].batteries[0].discharge_kwh == pytest.approx(1)


@pytest.mark.planner_scenario
def test_mixed_standalone_pv_and_hybrid_direct_dc_avoid_double_conversion():
    """Standalone PV supplies 0.8 kWh now. 1 kWh direct DC fills storage and supplies 0.8 AC later with no grid."""
    inputs = problem(loads=(0.8, 0.8), pv=(1, 0), efficiency=0.8, grid=0)
    inputs = replace(
        inputs,
        inverters=(*inputs.inverters, SolarInverter("standalone", 1000, 1)),
        pv_sources=(*inputs.pv_sources, PVUnit("roof2", "standalone", False)),
        intervals=tuple(
            replace(
                interval,
                pv_sources=(*interval.pv_sources, ("roof2", 0.8 if interval_index == 0 else 0)),
            )
            for interval_index, interval in enumerate(inputs.intervals)
        ),
    )
    result = solve(inputs)
    assert result.status == Status.OPTIMAL
    assert result.plan.flows[0].batteries[0].end_kwh == pytest.approx(1)
    assert result.plan.flows[1].batteries[0].end_kwh == pytest.approx(0)
    assert sum(flow_item.grid_import for flow_item in result.plan.flows) == pytest.approx(0)
    assert result.plan.flows[0].inverters[0].export_kwh == pytest.approx(0)


@pytest.mark.planner_scenario
def test_multiple_batteries_keep_independent_terminal_limits_and_charge_states():
    """Two independently full 1 kWh batteries each supply 1 kWh. Neither can stand in for the other's measured state."""
    inputs = problem(prices=(3,), loads=(2,), pv=(0,), initial=1, grid=0)
    inputs = replace(
        inputs,
        inverters=(*inputs.inverters, SolarInverter("other", 1000, 1)),
        batteries=(
            *inputs.batteries,
            BatteryState(
                "other_battery", "other", Battery(1, 1, charge_limit_w=1000, discharge_limit_w=1000)
            ),
        ),
    )
    result = solve(inputs)
    assert result.status == Status.OPTIMAL
    assert {
        battery.device_id: battery.discharge_kwh for battery in result.plan.flows[0].batteries
    } == pytest.approx({"battery": 1, "other_battery": 1})


@pytest.mark.parametrize("curtail,expected", [(False, 1), (True, -1)])
@pytest.mark.planner_scenario
def test_negative_price_cannot_switch_off_fixed_pv_but_permitted_shutdown_can_earn_import_credit(
    curtail, expected
):
    """Fixed 2 kWh DC fills 1 kWh storage and exports 1 at -1. Permitted shutdown instead imports 1 at -1."""
    inputs = problem(prices=(-1,), loads=(0,), pv=(2,), curtail=curtail)
    inputs = replace(inputs, intervals=(replace(inputs.intervals[0], sell_price=-1),))
    result = solve(inputs)
    assert result.status == Status.OPTIMAL
    assert result.plan.costs.cash_cost == pytest.approx(expected)
    assert result.plan.flows[0].solar[0].enabled is not curtail


@pytest.mark.planner_scenario
def test_export_bonus_credits_only_first_half_kwh_of_one_kwh_export():
    """One fixed exported kWh at zero base price earns exactly 0.5 from rate 1 and a 0.5 kWh remaining cap."""
    inputs = problem(prices=(0,), loads=(0,), pv=(1,))
    inputs = replace(
        inputs, batteries=(), export_bonuses=(ExportBonus("bonus", (1,), (0.5,), ("period",), 0),)
    )
    result = solve(inputs)
    assert result.status == Status.OPTIMAL
    assert result.plan.flows[0].grid_export == pytest.approx(1)
    assert result.plan.costs.bonus_income == pytest.approx(0.5)


def test_independent_validator_rejects_converter_energy_created_after_solve():
    """Changing converter export by 0.1 kWh breaks bus/DC conservation even if the reported solver status was optimal."""
    inputs = problem()
    plan = solve(inputs).plan
    flow = plan.flows[1]
    altered = replace(
        flow, inverters=(replace(flow.inverters[0], export_kwh=flow.inverters[0].export_kwh + 0.1),)
    )
    with pytest.raises(ValueError, match="conservation|bounds"):
        validate(inputs, replace(plan, flows=(plan.flows[0], altered)))


def test_independent_validator_rejects_two_grid_directions_before_balance():
    """The validator checks grid direction even when equal import and export net out."""
    inputs = problem()
    plan = solve(inputs).plan
    altered = replace(plan.flows[0], grid_import=0.01, grid_export=0.01)
    with pytest.raises(ValueError, match="Grid direction"):
        validate(inputs, replace(plan, flows=(altered, *plan.flows[1:])))


@pytest.mark.parametrize("initial,expected_charge", [(0, 1), (0.9, 0.1), (1, 0)])
@pytest.mark.planner_scenario
def test_natural_clipping_requires_saturated_converter_and_storage_acceptance(
    initial, expected_charge
):
    """With 2 kWh fixed PV and a 1 kW converter, storage fills its remaining room before legitimate AC clipping."""
    inputs = problem(prices=(0,), loads=(0,), pv=(2,), initial=initial)
    inputs = replace(inputs, intervals=(replace(inputs.intervals[0], sell_price=-1),))
    result = solve(inputs)
    assert result.status == Status.OPTIMAL
    flow = result.plan.flows[0]
    assert flow.batteries[0].charge_kwh == pytest.approx(expected_charge)
    assert flow.grid_export == pytest.approx(1)
    assert flow.solar[0].used_kwh == pytest.approx(1 + expected_charge)


@pytest.mark.parametrize(
    ("pv_kwh", "discharge_limit_w", "shared", "clipping_available", "free_directions"),
    [
        (0, 900, False, False, False),
        (0.1, 900, False, True, True),
        (0, 900, True, True, True),
        (0, 450, True, False, True),
    ],
)
@pytest.mark.parametrize("conversion_curves", ["none", "charge", "discharge", "both"])
def test_inverter_only_eliminates_physically_redundant_switches(
    pv_kwh, discharge_limit_w, shared, clipping_available, free_directions, conversion_curves
):
    """Keep the AC rating boundary and independent directions with PV or shared storage."""
    inputs = problem(prices=(1,), loads=(0,), pv=(pv_kwh,))
    battery = inputs.batteries[0]
    battery = replace(
        battery, battery=replace(battery.battery, discharge_limit_w=discharge_limit_w)
    )
    batteries = (battery, replace(battery, device_id="second")) if shared else (battery,)
    stages = ({"power_w": 500, "efficiency": 0.85}, {"power_w": 1000, "efficiency": 1})
    inverter = replace(
        inputs.inverters[0],
        charge_stages=stages if conversion_curves in ("charge", "both") else (),
        discharge_stages=stages if conversion_curves in ("discharge", "both") else (),
    )
    inputs = replace(inputs, batteries=batteries, inverters=(inverter,))
    result = solve(inputs)
    assert result.status == Status.OPTIMAL
    assert result.plan.flows[0].solar[0].used_kwh == pytest.approx(pv_kwh)

    model = InstallationModelFactory().build(inputs)
    native = model.context.native
    inverter = model.context.binding("inv:inverter").variables
    storage = model.context.binding("bat:battery").variables
    lp = native.getLp()
    assert lp.col_upper_[int(inverter["clip"][0])] == int(clipping_available)
    assert lp.col_upper_[int(storage["full"][0])] == int(clipping_available)
    native.changeColBounds(int(inverter["direction"][0]), 0, 0)
    native.changeColBounds(int(storage["direction"][0]), 1, 1)
    native.run()
    expected = (
        highspy.HighsModelStatus.kOptimal
        if free_directions
        else highspy.HighsModelStatus.kInfeasible
    )
    assert native.getModelStatus() == expected


@pytest.mark.parametrize(
    ("pv_kwh", "clipping_available", "export_kwh"),
    [(0.25, False, 0.1625), (0.35, True, 0.2275), (1.5, True, 1)],
)
def test_staged_clipping_bounds_use_dc_at_the_ac_export_endpoint(
    pv_kwh, clipping_available, export_kwh
):
    """At 80% endpoint efficiency the 1 kW AC rating needs 1.25 kW on the DC bus."""
    inputs = problem(prices=(1,), loads=(0,), pv=(pv_kwh,), initial=1)
    inverter = replace(
        inputs.inverters[0],
        discharge_stages=(
            {"power_w": 500, "efficiency": 0.65},
            {"power_w": 1000, "efficiency": 0.8},
        ),
    )
    battery = inputs.batteries[0]
    inputs = replace(
        inputs,
        batteries=(replace(battery, battery=replace(battery.battery, discharge_limit_w=900)),),
        inverters=(inverter,),
        intervals=(replace(inputs.intervals[0], sell_price=-1),),
    )
    model = InstallationModelFactory().build(inputs)
    clipping = model.context.binding("inv:inverter").variables["clip"][0]
    assert model.context.native.getLp().col_upper_[int(clipping)] == int(clipping_available)
    result = solve(inputs)
    assert result.status == Status.OPTIMAL
    flow = result.plan.flows[0]
    assert flow.grid_export == pytest.approx(export_kwh)
    assert flow.inverters[0].clipping is (pv_kwh > 1.25)


@pytest.mark.parametrize(
    ("pv_kwh", "curtail", "fixed_export", "expected_grid_export"),
    [
        (0.899, False, False, 0),
        (0.9, False, False, 0),
        (0.91, False, True, 0.0065),
        (0.91, True, False, 0),
    ],
)
def test_fixed_pv_only_forces_export_above_shared_dc_charging_capacity(
    pv_kwh, curtail, fixed_export, expected_grid_export
):
    """Two 450 W batteries can absorb 900 W before the inverter has to export."""
    inputs = problem(prices=(1,), loads=(0,), pv=(pv_kwh,), curtail=curtail)
    inverter = replace(
        inputs.inverters[0],
        discharge_stages=(
            {"power_w": 500, "efficiency": 0.65},
            {"power_w": 1000, "efficiency": 0.8},
        ),
    )
    battery = inputs.batteries[0]
    primary = replace(
        battery, battery=replace(battery.battery, charge_limit_w=450, discharge_limit_w=0)
    )
    inputs = replace(
        inputs,
        batteries=(primary, replace(primary, device_id="second")),
        inverters=(inverter,),
        intervals=(replace(inputs.intervals[0], sell_price=-1),),
    )
    model = InstallationModelFactory().build(inputs)
    direction = model.context.binding("inv:inverter").variables["direction"][0]
    assert model.context.native.getLp().col_upper_[int(direction)] == int(not fixed_export)
    result = solve(inputs)
    assert result.status == Status.OPTIMAL
    assert result.plan.flows[0].grid_export == pytest.approx(expected_grid_export, abs=1e-7)


def test_local_pv_surplus_can_export_from_the_inverter_while_the_site_imports():
    """The inverter direction and the grid direction describe different boundaries."""
    inputs = problem(prices=(1,), loads=(0.8,), pv=(0.6,), initial=1)
    battery = inputs.batteries[0]
    inputs = replace(
        inputs,
        batteries=(
            replace(
                battery, battery=replace(battery.battery, charge_limit_w=500, discharge_limit_w=0)
            ),
        ),
    )
    result = solve(inputs)
    assert result.status == Status.OPTIMAL
    flow = result.plan.flows[0]
    assert flow.inverters[0].export_kwh == pytest.approx(0.6)
    assert flow.grid_import == pytest.approx(0.2)
    assert flow.grid_export == pytest.approx(0)


def test_optional_pv_does_not_count_towards_unavoidable_export():
    """Optional PV does not force the direction while fixed PV fits in local storage."""
    inputs = problem(prices=(1,), loads=(0,), pv=(0.91,))
    battery = inputs.batteries[0]
    primary = replace(battery, battery=replace(battery.battery, charge_limit_w=900))
    inputs = replace(
        inputs,
        batteries=(primary,),
        pv_sources=(inputs.pv_sources[0], PVUnit("optional", "inverter", True)),
        intervals=(
            replace(
                inputs.intervals[0], pv_sources=(("pv", 0.85), ("optional", 0.06)), sell_price=-1
            ),
        ),
    )
    model = InstallationModelFactory().build(inputs)
    direction = model.context.binding("inv:inverter").variables["direction"][0]
    assert model.context.native.getLp().col_upper_[int(direction)] == 1
    result = solve(inputs)
    assert result.status == Status.OPTIMAL
    flow = result.plan.flows[0]
    assert flow.grid_export == pytest.approx(0)
    assert flow.batteries[0].charge_kwh == pytest.approx(0.85)


@pytest.mark.planner_scenario
def test_total_connection_limit_makes_unserved_fixed_demand_infeasible():
    """A 1 kW connection cannot supply 2 kWh in an hour without PV/storage. No missing energy is fabricated."""
    inputs = replace(problem(prices=(1,), loads=(2,), pv=(0,), grid=1000), batteries=())
    assert solve(inputs).status == Status.INFEASIBLE


@pytest.mark.planner_scenario
def test_separate_conversion_cannot_claim_hybrid_dc_efficiency():
    """1 kWh PV crosses two 80% converters before storage and one on discharge, so it cannot supply 0.8 AC later without grid."""
    inputs = problem(loads=(0, 0.8), pv=(1, 0), efficiency=0.8, grid=0)
    inputs = replace(
        inputs,
        inverters=(*inputs.inverters, SolarInverter("separate", 1000, 0.8)),
        batteries=(replace(inputs.batteries[0], inverter_id="separate"),),
    )
    assert solve(inputs).status == Status.INFEASIBLE


def test_component_binding_cannot_leak_between_scenario_contexts():
    """Reusing a stateless battery definition is allowed, but a native binding from another model must be rejected."""
    from open_energy_planner.optimization.adapters.highs.context import HighsModelContext
    from open_energy_planner.optimization.adapters.highs.installation_components import BusBattery

    inputs = problem()
    component = BusBattery(inputs.batteries[0])
    first, second = HighsModelContext(inputs.intervals), HighsModelContext(inputs.intervals)
    binding = component.declare_variables(first)
    component.declare_variables(second)
    with pytest.raises(ValueError, match="different model"):
        component.add_constraints(second, binding)


def test_island_mode_inversion_requires_a_sensor_and_persists_the_source_direction():
    """Keep legacy identities unchanged, retain inversion on unrelated edits, and clear it with a new sensor."""
    from open_energy_planner.installation.storage import parse, parse_edit, sources

    base = {
        "grid_power_entity": "sensor.grid",
        "import_limit_w": 5000,
        "export_limit_w": 3000,
    }
    legacy = parse(base)
    assert "island_mode_inverted" not in legacy.record()
    inverted = parse_edit(
        {
            **base,
            "island_mode_entity": "binary_sensor.island",
            "island_mode_inverted": True,
        },
        legacy,
    )
    binding = next(spec for spec in sources(inverted).bindings if spec.key == "grid.island_mode")
    assert binding.multiplier == -1
    assert inverted.record()["island_mode_inverted"] is True
    retained = parse_edit({**base, "island_mode_entity": "binary_sensor.island"}, inverted)
    assert retained.island_mode_inverted
    replaced = parse_edit({**base, "island_mode_entity": "binary_sensor.other"}, inverted)
    assert not replaced.island_mode_inverted
    with pytest.raises(ValueError, match="Island mode inversion requires a sensor"):
        replace(legacy, island_mode_inverted=True)


def test_installation_store_preserves_versions_and_rejects_corruption(tmp_path):
    """Settings share an immutable hash across integer/float input and never turn a corrupt active reference into an empty installation."""
    from open_energy_planner.installation.storage import InstallationStore, parse

    config = parse(
        {"grid_power_entity": "sensor.grid", "import_limit_w": 5000, "export_limit_w": 5000}
    )
    store = make_store(tmp_path, InstallationStore)
    store.save(config)
    assert make_store(tmp_path, InstallationStore).current == config
    assert config.version == replace(config, import_limit_w=5000.0).version
    store.save(replace(config, import_limit_w=4000))
    assert len(list_documents(tmp_path, "installation")) == 3
    corrupt_document(tmp_path, "installation", "current.json", '"../../invalid"')
    assert make_store(tmp_path, InstallationStore).issue == "installation_configuration_unreadable"


@pytest.mark.planner_scenario
def test_optional_dc_converter_loss_is_applied_at_battery_terminals_once_per_direction():
    """1 kWh PV through 80% DC conversion stores 0.8. Discharge through 80% DC and 80% AC yields exactly 0.512 kWh."""
    inputs = problem(loads=(0, 0.512), pv=(1, 0), efficiency=0.8, grid=0)
    inputs = replace(inputs, batteries=(replace(inputs.batteries[0], dc_efficiency=0.8),))
    result = solve(inputs)
    assert result.status == Status.OPTIMAL
    assert result.plan.flows[0].batteries[0].end_kwh == pytest.approx(0.8)
    assert result.plan.flows[1].inverters[0].export_kwh == pytest.approx(0.512)


@pytest.mark.planner_scenario
def test_billing_segments_preserve_equal_terminal_power_with_distinct_prices():
    """A shared control hour buys two halves at -1/+1, costing zero, to supply 1 kWh at price 3 later. Both halves must charge at 1000 W."""
    inputs = problem(prices=(-1, 1, 3), loads=(0, 0, 1), pv=(0, 0, 0))
    inputs = replace(
        inputs,
        intervals=(
            replace(inputs.intervals[0], duration_h=0.5, control_group="hour"),
            replace(
                inputs.intervals[1],
                start=START + timedelta(minutes=30),
                duration_h=0.5,
                control_group="hour",
            ),
            replace(inputs.intervals[2], start=START + timedelta(hours=1)),
        ),
    )
    result = solve(inputs)
    assert result.status == Status.OPTIMAL
    assert result.plan.costs.cash_cost == pytest.approx(0)
    assert [
        flow_item.batteries[0].charge_kwh for flow_item in result.plan.flows[:2]
    ] == pytest.approx([0.5, 0.5])


@pytest.mark.planner_scenario
def test_two_hybrid_inverters_keep_direct_dc_links_local_to_their_own_batteries():
    """Two separate 1 kWh DC sources fill their own batteries. Together they deliver 1.6 AC after 80% conversion, without lossy cross-routing."""
    inputs = problem(loads=(0, 1.6), pv=(1, 0), efficiency=0.8, grid=0)
    inputs = replace(
        inputs,
        inverters=(*inputs.inverters, SolarInverter("hybrid2", 1000, 0.8, True)),
        batteries=(
            *inputs.batteries,
            BatteryState(
                "battery2", "hybrid2", Battery(1, 0, charge_limit_w=1000, discharge_limit_w=1000)
            ),
        ),
        pv_sources=(*inputs.pv_sources, PVUnit("pv2", "hybrid2", False)),
        intervals=tuple(
            replace(
                interval,
                pv_sources=(*interval.pv_sources, ("pv2", 1 if interval_index == 0 else 0)),
            )
            for interval_index, interval in enumerate(inputs.intervals)
        ),
    )
    result = solve(inputs)
    assert result.status == Status.OPTIMAL
    assert [battery.end_kwh for battery in result.plan.flows[0].batteries] == pytest.approx([1, 1])
    assert sum(flow_item.grid_import for flow_item in result.plan.flows) == pytest.approx(0)


@pytest.mark.planner_scenario
def test_multiple_charging_batteries_share_one_import_limit():
    """Two 1 kW chargers behind a 1 kW connection can jointly buy only 1 kWh in an hour, earning exactly 1 at price -1."""
    inputs = problem(prices=(-1,), loads=(0,), pv=(0,), grid=1000)
    inputs = replace(
        inputs,
        inverters=(*inputs.inverters, SolarInverter("other", 1000, 1)),
        batteries=(
            *inputs.batteries,
            BatteryState(
                "other_battery", "other", Battery(1, 0, charge_limit_w=1000, discharge_limit_w=1000)
            ),
        ),
    )
    result = solve(inputs)
    assert result.status == Status.OPTIMAL
    assert sum(battery.charge_kwh for battery in result.plan.flows[0].batteries) == pytest.approx(1)
    assert result.plan.costs.cash_cost == pytest.approx(-1)


def test_indexed_projection_preserves_partial_interval_energy():
    """Three quarters of a 1 kWh hour plus half of a 2 kWh hour integrate to 1.75 kWh, without scanning unrelated rows."""
    from open_energy_planner.installation.basis import EnergySeries
    from open_energy_planner.solar.calculation.model import SolarEnergy

    rows = (
        SolarEnergy("pv", START, 1, 1, 1),
        SolarEnergy("pv", START + timedelta(hours=1), 1, 2, 2),
    )
    series = EnergySeries(rows, "dc_kwh")
    assert series.integral(
        START + timedelta(minutes=15), START + timedelta(minutes=90)
    ) == pytest.approx(1.75)


def test_indexed_projection_rejects_overlapping_evidence_and_internal_gaps():
    """Duplicate/overlapping forecast rows cannot double-count production, and an interior missing hour cannot become zero."""
    from open_energy_planner.home_assistant.observations import InputsUnavailable
    from open_energy_planner.installation.basis import EnergySeries
    from open_energy_planner.solar.calculation.model import SolarEnergy

    first = SolarEnergy("pv", START, 1, 1, 1)
    with pytest.raises(InputsUnavailable, match="coverage_missing"):
        EnergySeries((first, first), "dc_kwh")
    series = EnergySeries((first, replace(first, start=START + timedelta(hours=2))), "dc_kwh")
    with pytest.raises(InputsUnavailable, match="coverage_missing"):
        series.integral(START, START + timedelta(hours=3))


def test_installation_problem_and_plan_cross_the_bounded_worker_process():
    """The real spawned solver process accepts typed installation input and returns a plain independently valid plan costing exactly 1."""
    import asyncio

    from open_energy_planner.optimization.adapters.process.worker import ProcessSolver

    inputs = problem()
    result = asyncio.run(ProcessSolver().solve(inputs))
    assert result.status == Status.OPTIMAL
    assert validate(inputs, result.plan).cash_cost == pytest.approx(1)


@pytest.mark.planner_scenario
@pytest.mark.parametrize("export_limit", [0, 500])
def test_fixed_pv_does_not_gain_export_limiting_permission(export_limit):
    """One full battery, 2 kWh fixed PV and no load cannot fit a 0/0.5 kWh export cap. Grid saturation must not invent PV control."""
    from types import SimpleNamespace

    from open_energy_planner.installation.api import warnings
    from open_energy_planner.solar.calculation.model import SolarSource

    inputs = replace(
        problem(prices=(0,), loads=(0,), pv=(2,), initial=1),
        grid_export_limit_w=export_limit,
    )
    assert solve(inputs).status == Status.INFEASIBLE
    store = SimpleNamespace(current=SimpleNamespace(export_limit_w=export_limit))
    source = SolarSource("pv", "sensor.pv", "inverter", 2000, "south")
    solar = SimpleNamespace(
        configuration=SimpleNamespace(sources=(source,), inverters=inputs.inverters)
    )
    assert warnings(store, solar) == ["fixed_pv_export_limit"]
    solar.configuration.sources = (replace(source, can_curtail=True),)
    assert warnings(store, solar) == []
    permitted = replace(inputs, pv_sources=(PVUnit("pv", "inverter", True),))
    result = solve(permitted)
    assert result.status == Status.OPTIMAL
    assert result.plan.flows[0].grid_export == pytest.approx(0)
    assert result.plan.flows[0].solar[0].enabled is False


@pytest.mark.planner_scenario
@pytest.mark.parametrize("can_curtail", [False, True])
@pytest.mark.parametrize("strategy", ["minimize cost", "minimize consumption"])
def test_no_feed_in_keeps_mixed_solar_permissions_and_battery_self_consumption(
    can_curtail, strategy
):
    """A full battery supplies 0.25 kWh beside 0.25 fixed PV for 0.5 demand. Surplus 2 kWh PV must switch off.

    A high export price cannot authorize export. Without permission to stop the
    surplus source, neither export nor invented proportional clipping can absorb
    it. The fixed source must remain enabled in the feasible plan.
    """
    inputs = problem(prices=(1,), loads=(0.5,), pv=(2,), initial=1, curtail=can_curtail)
    inputs = replace(
        inputs,
        grid_export_limit_w=0,
        inverters=(*inputs.inverters, SolarInverter("fixed", 1000, 1)),
        pv_sources=(*inputs.pv_sources, PVUnit("fixed", "fixed", False)),
        intervals=(
            replace(
                inputs.intervals[0],
                sell_price=10,
                pv_kwh=2.25,
                pv_sources=(("pv", 2), ("fixed", 0.25)),
            ),
        ),
    )
    result = HighsSolver().solve(inputs, SolveOptions(strategy=strategy))
    if not can_curtail:
        assert result.status == Status.INFEASIBLE
        assert result.plan is None
        return
    assert result.status == Status.OPTIMAL
    validate(inputs, result.plan)
    flow = result.plan.flows[0]
    assert flow.grid_export == pytest.approx(0)
    assert flow.grid_import == pytest.approx(0)
    assert flow.batteries[0].discharge_kwh == pytest.approx(0.25)
    assert {source.source_id: source.enabled for source in flow.solar} == {
        "pv": False,
        "fixed": True,
    }


@pytest.mark.parametrize("surplus", [False, True])
def test_no_feed_in_reference_cannot_sell_battery_energy_or_ignore_surplus(surplus):
    """The unmanaged reference uses 0.5 battery kWh locally or rejects excess PV rather than inventing zero export."""
    from open_energy_planner.savings.reference import dispatch

    inputs = replace(
        problem(prices=(1,), loads=(0.5,), pv=(2 if surplus else 0,), initial=1, curtail=True),
        grid_export_limit_w=0,
    )
    interval = replace(inputs.intervals[0], sell_price=10)
    if surplus:
        with pytest.raises(ValueError, match="exceeds configured grid limit"):
            dispatch(inputs, interval, {"battery": 1})
        return
    result = dispatch(inputs, interval, {"battery": 1})
    assert result["export_kwh"] == pytest.approx(0)
    assert result["import_kwh"] == pytest.approx(0)
    assert result["batteries"]["battery"]["discharge_kwh"] == pytest.approx(0.5)


def test_conversion_requires_positive_dc_power_after_the_origin():
    """Reject underflow at the origin while preserving ordinary fractional-watt samples."""
    inverter = SolarInverter(
        "converter", 1000, charge_stages=({"power_w": 0.5, "efficiency": 0.5},)
    )
    assert inverter.conversion_points(charging=True) == ((0.0, 0.0), (0.5, 0.25))
    with pytest.raises(ValueError, match="Inverter DC stage power must increase"):
        replace(inverter, charge_stages=({"power_w": 5e-324, "efficiency": 0.5},))


@pytest.mark.planner_scenario
def test_dedicated_conversion_endpoints_limit_ac_in_each_direction():
    """Import 500 Wh at 90% and deliver 400 Wh at 80% despite a 1 kW converter rating."""
    inputs = problem(prices=(-1, 1), loads=(0, 1), pv=(0, 0), initial=0.1)
    inverter = replace(
        inputs.inverters[0],
        hybrid=False,
        charge_stages=({"power_w": 500, "efficiency": 0.9},),
        discharge_stages=({"power_w": 400, "efficiency": 0.8},),
    )
    with pytest.raises(ValueError, match="The final inverter stage must match the AC rating"):
        replace(inverter, hybrid=True)
    intervals = tuple(replace(step, pv_sources=()) for step in inputs.intervals)
    result = solve(replace(inputs, intervals=intervals, inverters=(inverter,), pv_sources=()))
    assert result.status == Status.OPTIMAL
    charge, discharge = result.plan.flows
    assert charge.grid_import == pytest.approx(0.5)
    assert charge.batteries[0].charge_kwh == pytest.approx(0.45)
    assert discharge.grid_import == pytest.approx(0.6)
    assert discharge.batteries[0].discharge_kwh == pytest.approx(0.5)


@pytest.mark.planner_scenario
def test_stage_interpolation_excludes_nonadjacent_conversion_points():
    """600 W AC is between 400 W at 75% and 800 W at 90%. It stores 510 Wh."""
    inputs = problem(prices=(-1,), loads=(0,), pv=(0,), initial=0, grid=600)
    inverter = replace(
        inputs.inverters[0],
        charge_stages=(
            {"power_w": 400, "efficiency": 0.75},
            {"power_w": 800, "efficiency": 0.90},
            {"power_w": 1000, "efficiency": 0.95},
        ),
    )
    result = solve(replace(inputs, inverters=(inverter,)))
    assert result.plan
    flow = result.plan.flows[0]
    assert flow.grid_import == pytest.approx(0.6)
    assert flow.batteries[0].charge_kwh == pytest.approx(0.51)


@pytest.mark.planner_scenario
def test_discharge_curve_interpolates_from_dc_input_to_ac_supply():
    """600 Wh DC lies between the first two AC-referenced samples."""
    inputs = problem(prices=(1,), loads=(1,), pv=(0,), initial=0.6)
    inverter = replace(
        inputs.inverters[0],
        discharge_stages=(
            {"power_w": 400, "efficiency": 0.8},
            {"power_w": 800, "efficiency": 0.9},
            {"power_w": 1000, "efficiency": 0.95},
        ),
    )
    result = solve(replace(inputs, inverters=(inverter,)))
    assert result.plan
    flow = result.plan.flows[0]
    ac_output_kwh = 0.4 + (0.6 - 0.4 / 0.8) * (0.8 - 0.4) / (0.8 / 0.9 - 0.4 / 0.8)
    assert flow.batteries[0].discharge_kwh == pytest.approx(0.6)
    assert flow.grid_import == pytest.approx(1 - ac_output_kwh)


@pytest.mark.planner_scenario
@pytest.mark.parametrize(
    ("direction", "initial", "price", "load", "threshold", "limit", "expected_end"),
    [
        ("charge", 0.5, -1, 0, 60, 200, 0.7),
        ("discharge", 0.3, 1, 1, 20, 150, 0.15),
    ],
)
def test_soc_endpoint_limits_command_when_interval_crosses_threshold(
    direction, initial, price, load, threshold, limit, expected_end
):
    """Apply the tighter terminal cap over the whole interval if its endpoint enters that band."""
    inputs = problem(prices=(price,), loads=(load,), pv=(0,), initial=initial)
    unit = replace(
        inputs.batteries[0],
        **{f"{direction}_soc_limits": ({"soc_percent": threshold, "power_w": limit},)},
    )
    result = solve(replace(inputs, batteries=(unit,)))
    assert result.plan
    battery_flow = result.plan.flows[0].batteries[0]
    assert battery_flow.end_kwh == pytest.approx(expected_end)
    assert getattr(battery_flow, f"{direction}_kwh") == pytest.approx(limit / 1000)


@pytest.mark.planner_scenario
def test_conversion_curves_and_soc_caps_bind_in_both_directions():
    """Charge 0.2 kWh at 75% and discharge 0.15 kWh at 80% across two SoC thresholds."""
    inputs = problem(prices=(-1, 1), loads=(0, 0.4), pv=(0, 0), initial=0.5)
    inverter = replace(
        inputs.inverters[0],
        charge_stages=(
            {"power_w": 400, "efficiency": 0.75},
            {"power_w": 800, "efficiency": 0.90},
            {"power_w": 1000, "efficiency": 0.95},
        ),
        discharge_stages=(
            {"power_w": 400, "efficiency": 0.80},
            {"power_w": 800, "efficiency": 0.90},
            {"power_w": 1000, "efficiency": 0.95},
        ),
    )
    battery = replace(
        inputs.batteries[0],
        charge_soc_limits=(
            {"soc_percent": 60, "power_w": 200},
            {"soc_percent": 85, "power_w": 100},
        ),
        discharge_soc_limits=(
            {"soc_percent": 30, "power_w": 50},
            {"soc_percent": 60, "power_w": 150},
        ),
    )
    result = solve(replace(inputs, inverters=(inverter,), batteries=(battery,)))
    assert result.status == Status.OPTIMAL
    charge, discharge = result.plan.flows
    assert charge.batteries[0].end_kwh == pytest.approx(0.7)
    assert charge.grid_import == pytest.approx(0.2 / 0.75)
    assert discharge.batteries[0].end_kwh == pytest.approx(0.55)
    assert discharge.grid_import == pytest.approx(0.4 - 0.15 * 0.80)


@pytest.mark.planner_scenario
@pytest.mark.parametrize(
    ("direction", "initial", "price", "load", "threshold", "expected_end"),
    [("charge", 0.1, -1, 0, 0, 0.3), ("discharge", 1, 1, 1, 100, 0.8)],
)
def test_soc_limits_cover_the_whole_battery_range(
    direction, initial, price, load, threshold, expected_end
):
    """A 200 W cap bounds the whole one-hour interval, including the outermost band."""
    inputs = problem(prices=(price,), loads=(load,), pv=(0,), initial=initial)
    unit = replace(
        inputs.batteries[0],
        **{f"{direction}_soc_limits": ({"soc_percent": threshold, "power_w": 200},)},
    )
    assert unit.soc_bands(charging=direction == "charge") == ((0, 1, 200),)
    result = solve(replace(inputs, batteries=(unit,)))
    assert result.plan
    flow = result.plan.flows[0].batteries[0]
    assert getattr(flow, f"{direction}_kwh") == pytest.approx(0.2)
    assert flow.end_kwh == pytest.approx(expected_end)


@pytest.mark.parametrize(
    ("direction", "limits", "message"),
    [
        (
            "charge",
            ({"soc_percent": 80, "power_w": 500}, {"soc_percent": 80, "power_w": 400}),
            "Battery SoC thresholds must increase in the permitted direction range",
        ),
        (
            "discharge",
            ({"soc_percent": 50, "power_w": 500}, {"soc_percent": 40, "power_w": 600}),
            "Battery SoC thresholds must increase in the permitted direction range",
        ),
        (
            "charge",
            ({"soc_percent": 60, "power_w": 500}, {"soc_percent": 80, "power_w": 600}),
            "Battery SoC power limits must tighten near the battery extreme",
        ),
        (
            "discharge",
            ({"soc_percent": 40, "power_w": 500}, {"soc_percent": 60, "power_w": 400}),
            "Battery SoC power limits must tighten near the battery extreme",
        ),
    ],
)
def test_battery_construction_rejects_invalid_soc_limit_sequences(direction, limits, message):
    """Battery construction rejects unordered thresholds and non-tightening power limits."""
    with pytest.raises(ValueError, match=message):
        InstalledBattery(
            "battery",
            "inverter",
            "sensor.soc",
            "sensor.power",
            2,
            1000,
            1000,
            **{f"{direction}_soc_limits": limits},
        )


@pytest.mark.planner_scenario
def test_natural_clipping_accepts_fractional_soc_setting_in_whole_watts():
    """A 150.5 W setting permits 150 W while the fully loaded inverter exports 1 kWh."""
    inputs = problem(prices=(0,), loads=(0,), pv=(2,), initial=0.8)
    unit = replace(inputs.batteries[0], charge_soc_limits=({"soc_percent": 60, "power_w": 150.5},))
    inputs = replace(inputs, batteries=(unit,), grid_export_limit_w=1000)
    result = solve(inputs)
    assert result.status == Status.OPTIMAL
    flow = result.plan.flows[0]
    assert flow.grid_export == pytest.approx(1)
    assert flow.batteries[0].charge_kwh == pytest.approx(0.15)
    assert flow.solar[0].used_kwh == pytest.approx(1.15)


@pytest.mark.planner_scenario
def test_collinear_inverter_stages_preserve_energy_without_extra_solver_columns():
    """Three points on the same 80% line charge 0.48 kWh from 0.6 kWh without extra segments."""
    from highspy import Highs

    from open_energy_planner.optimization.adapters.highs.installation_components import (
        _converter_dc_energy,
    )

    inputs = problem(prices=(-1,), loads=(0,), pv=(0,), grid=600)
    inverter = replace(
        inputs.inverters[0],
        charge_stages=tuple({"power_w": watts, "efficiency": 0.8} for watts in (200, 500, 1000)),
    )
    native = Highs()
    import_energy = native.addVariable(lb=0, ub=0.6)
    _converter_dc_energy(native, import_energy, inverter, 0.001, 1, charging=True)
    assert native.getNumCol() == 1
    result = solve(replace(inputs, inverters=(inverter,)))
    assert result.status == Status.OPTIMAL
    flow = result.plan.flows[0]
    assert flow.grid_import == pytest.approx(0.6)
    assert flow.batteries[0].charge_kwh == pytest.approx(0.48)


@pytest.mark.planner_scenario
def test_unreachable_conversion_segments_use_no_extra_columns():
    """Limit both curves by the local terminal ratings after DC coupling loss."""
    inputs = problem(prices=(-1, 1), loads=(0, 1.2), initial=0.3)
    unit = inputs.batteries[0]
    battery = replace(unit.battery, charge_limit_w=200, discharge_limit_w=200)
    inputs = replace(inputs, batteries=(replace(unit, battery=battery, dc_efficiency=0.8),))
    inverter = replace(
        inputs.inverters[0],
        charge_stages=(
            {"power_w": 400, "efficiency": 0.8},
            {"power_w": 800, "efficiency": 0.9},
            {"power_w": 1000, "efficiency": 0.95},
        ),
        discharge_stages=(
            {"power_w": 400, "efficiency": 0.8},
            {"power_w": 800, "efficiency": 0.9},
            {"power_w": 1000, "efficiency": 0.95},
        ),
    )
    curved = replace(inputs, inverters=(inverter,))
    factory = InstallationModelFactory()
    assert factory.build(curved).context.native.getNumCol() == (
        factory.build(inputs).context.native.getNumCol()
    )
    result = solve(curved)
    assert result.status == Status.OPTIMAL
    charge, discharge = result.plan.flows
    assert charge.grid_import == pytest.approx(0.3125)
    assert discharge.grid_import == pytest.approx(1.072)


@pytest.mark.planner_scenario
@pytest.mark.parametrize(("threshold", "extra_columns"), [(50, 1), (60, 0)])
def test_unreachable_soc_bands_preserve_the_choice_at_a_reachable_boundary(
    threshold, extra_columns
):
    """The higher power cap is still legal when full-rate charging reaches the threshold exactly."""
    inputs = problem(prices=(-1,), loads=(0,), pv=(0,), initial=0.3)
    unit = inputs.batteries[0]
    unit = replace(unit, battery=replace(unit.battery, charge_limit_w=200, discharge_limit_w=200))
    inputs = replace(inputs, batteries=(unit,))
    limited = replace(
        inputs,
        batteries=(
            replace(
                unit,
                charge_soc_limits=(
                    {"soc_percent": threshold, "power_w": 150},
                    {"soc_percent": 80, "power_w": 50},
                ),
                discharge_soc_limits=({"soc_percent": 5, "power_w": 100},),
            ),
        ),
    )
    factory = InstallationModelFactory()
    assert factory.build(limited).context.native.getNumCol() == (
        factory.build(inputs).context.native.getNumCol() + extra_columns
    )
    result = solve(limited)
    assert result.status == Status.OPTIMAL
    assert result.plan.flows[0].batteries[0].end_kwh == pytest.approx(0.5)


@pytest.mark.planner_scenario
@pytest.mark.parametrize(
    ("load", "direction_lower", "grid_import"),
    [(1.3, 0, 0), (1.3000005, 0, 0.0000005), (1.4, 1, 0.1)],
)
def test_grid_import_fixed_only_above_total_converter_output(load, direction_lower, grid_import):
    """Use both inverters' usable AC endpoints, including a dedicated curve below its rating."""
    base = problem(prices=(1,), loads=(load,), pv=(0,), initial=1)
    dedicated = SolarInverter(
        "dedicated", 1000, 1, False, discharge_stages=({"power_w": 300, "efficiency": 1},)
    )
    second_battery = replace(base.batteries[0], device_id="second", inverter_id="dedicated")
    inputs = replace(
        base, inverters=(*base.inverters, dedicated), batteries=(*base.batteries, second_battery)
    )
    context = InstallationModelFactory().build(inputs).context
    direction = context.binding("grid").variables["direction"][0]
    assert context.native.getLp().col_lower_[int(direction)] == direction_lower
    result = solve(inputs)
    assert result.status == Status.OPTIMAL
    flow = result.plan.flows[0]
    assert flow.grid_import == pytest.approx(grid_import, abs=1e-8)
    assert flow.grid_export == 0


@pytest.mark.planner_scenario
def test_full_capacity_ceiling_needs_no_overflow_choice_in_ordinary_operation():
    """Remove one choice per interval while keeping an equivalent nonbinding lower ceiling."""
    inputs = problem(prices=(-1, 1), loads=(0, 0.5), initial=0.1)
    unit = inputs.batteries[0]
    unit = replace(
        unit,
        battery=replace(unit.battery, charge_limit_w=400, discharge_limit_w=400),
    )
    full_capacity = replace(inputs, batteries=(unit,))
    reduced_ceiling = replace(
        inputs, batteries=(replace(unit, battery=replace(unit.battery, maximum_kwh=0.9)),)
    )
    factory = InstallationModelFactory()
    full_model = factory.build(full_capacity).context.native
    reduced_model = factory.build(reduced_ceiling).context.native
    assert reduced_model.getNumCol() - full_model.getNumCol() == 2

    full_result = solve(full_capacity)
    reduced_result = solve(reduced_ceiling)
    assert full_result.status == reduced_result.status == Status.OPTIMAL
    assert full_result.plan.costs.cash_cost == pytest.approx(reduced_result.plan.costs.cash_cost)
    assert [row.batteries[0].end_kwh for row in full_result.plan.flows] == pytest.approx([0.5, 0.1])


@pytest.mark.planner_scenario
@pytest.mark.parametrize("can_curtail", [False, True])
def test_solar_only_converter_keeps_physical_clipping_and_optional_curtailment(can_curtail):
    """Fixed PV clips at the AC limit, while controllable PV can avoid an export charge."""
    inputs = problem(prices=(1,), loads=(0,), pv=(2,), curtail=can_curtail, efficiency=0.8)
    inputs = replace(
        inputs,
        intervals=(replace(inputs.intervals[0], sell_price=-0.3),),
        inverters=(replace(inputs.inverters[0], hybrid=False),),
        batteries=(),
    )
    context = InstallationModelFactory().build(inputs).context
    assert context.binding("inv:inverter").variables["direction"] == (0,)
    if not can_curtail:
        assert context.binding("pv:pv").variables["on"] == (1,)

    result = solve(inputs)
    assert result.status == Status.OPTIMAL
    flow = result.plan.flows[0]
    assert flow.grid_import == 0
    assert flow.grid_export == pytest.approx(0 if can_curtail else 1)
    assert flow.solar[0].enabled is not can_curtail
    assert flow.solar[0].used_kwh == pytest.approx(0 if can_curtail else 1.25)
    if not can_curtail:
        assert flow.inverters[0].clipping
