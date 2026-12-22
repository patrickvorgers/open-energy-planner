"""Independent phase-assignment, compatibility and physical import scenarios."""

from dataclasses import replace
from datetime import timedelta
from itertools import product

import pytest

from open_energy_planner.appliances.ev.model import charging_profile, refine
from open_energy_planner.core.electrical import (
    effective_charge_phases,
    nominal_phase_voltage,
    normalize_phase,
    phase_limit_w,
)
from open_energy_planner.installation.model import BatteryState, Installation, InstallationProblem
from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.domain import Battery, Interval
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
        (3, "3", 1, 3680, ((2300, 82), (3680, 85)), "L1"),
        (1, "3", 3, 3680, ((3680, 85),), "L1"),
    ],
)
def test_configured_ev_rating_and_curve(
    capability, charger_phase, connection, power, efficiency, assignment
):
    """Derate total configured ratings when only one phase is available and use its curve."""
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


def test_fuse_and_country_limit():
    """Divide the contractual limit by phase count and cap it by the optional fuse."""
    assert phase_limit_w(17_250, 3, nominal_phase_voltage("NL"), 25) == 5750
    assert phase_limit_w(9_200, 1, 230, 25) == 5750
    assert phase_limit_w(9_200, 1, 230, None) == 9200
    assert phase_limit_w(9_200, 1, nominal_phase_voltage("US"), 25) == 3000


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


def _phase_scenario(inverter_phase, ev_phase, ev_w=3680):
    """One cheap quarter with 1.2 kW house load, explicit EV demand and 10 kW battery headroom."""
    interval = Interval(START, 0.25, -0.5, 0, 0.3, 0)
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
        (interval,), (inverter,), (battery,), (), 17_250, 0, connection_phases=3, fuse_a=25
    )
    return refine(inputs, (ev,))


def test_unassigned_phases_produce_the_same_native_result():
    """Replay the unrestricted 14.88 kW case with and without a connection declaration."""
    configured = _phase_scenario("", "")
    previous = replace(configured, connection_phases=None, fuse_a=None)
    expected, actual = solve(previous).plan, solve(configured).plan
    assert actual == expected
    assert sum(flow.grid_import for flow in actual.flows) / 0.25 == pytest.approx(14.88)
    assert (0.4 + 3.68 + 10 / 3) * 1000 / 230 == pytest.approx(32.2, abs=0.1)
    assert (0.4 + 10 / 3) * 1000 / 230 == pytest.approx(16.2, abs=0.1)


@pytest.mark.parametrize(
    ("inverter", "charger", "ev_w", "expected_charge_w"),
    [
        ("L2", "L1", 3680, 5120),
        ("L1", "L1", 3680, 1440),
        ("3", "3", 11000, 4360),
    ],
)
def test_optimizer_enforces_battery_phase_room(inverter, charger, ev_w, expected_charge_w):
    """One ampere leaves 5.52 kW per occupied phase, minus house and active EV load."""
    inputs = _phase_scenario(inverter, charger, ev_w)
    plan = solve(inputs).plan
    assert plan.flows[0].ev[0].power_w == ev_w
    assert sum(flow.inverters[0].import_kwh for flow in plan.flows) / 0.25 * 1000 == pytest.approx(
        expected_charge_w
    )
    assert sum(flow.grid_import for flow in plan.flows) / 0.25 * 1000 == pytest.approx(
        1200 + ev_w + expected_charge_w
    )


def test_balanced_inverter_matches_prototype_phase_currents():
    """Calculate phase currents from native energy flows for an L1 EV and a balanced inverter."""
    plan = solve(_phase_scenario("3", "L1")).plan
    battery_kw = sum(flow.inverters[0].import_kwh for flow in plan.flows) / 0.25
    ev_kw = sum(flow.ev[0].ac_kwh for flow in plan.flows) / 0.25
    phase_kw = 0.4 + battery_kw / 3
    assert ev_kw == pytest.approx(3.68)
    assert battery_kw == pytest.approx(4.32)
    assert (phase_kw + ev_kw, phase_kw, phase_kw) == pytest.approx((24 * 0.23, 8 * 0.23, 8 * 0.23))
    assert sum(flow.grid_import for flow in plan.flows) / 0.25 == pytest.approx(9.2)


def test_optimizer_enforces_single_phase_connection():
    """The house, vehicle and L1 battery share one fused phase."""
    configured = _phase_scenario("L1", "L1")
    inputs = replace(configured, connection_phases=1, grid_import_limit_w=6900)
    plan = solve(inputs).plan
    assert sum(flow.inverters[0].import_kwh for flow in plan.flows) / 0.25 == pytest.approx(0.64)
    assert sum(flow.grid_import for flow in plan.flows) / 0.25 == pytest.approx(5.52)


def test_independent_validation_rejects_the_aggregate_only_plan():
    """The old feasible 14.88 kW flow violates L1 when the new wiring is installed."""
    constrained = _phase_scenario("3", "L1")
    unconstrained = _phase_scenario("", "")
    with pytest.raises(ValueError, match="Phase import limit"):
        validate(constrained, solve(unconstrained).plan)


def test_battery_leaves_room_when_required_ev_power_does_not_fit():
    """A fixed L1 charger needs 6 kW against 5.35 kW of headroom. It cannot run, and battery AC charging remains off."""
    inputs = _phase_scenario("L2", "L1", ev_w=6000)
    plan = solve(inputs).plan
    assert sum(flow.ev[0].ac_kwh for flow in plan.flows) == 0
    assert sum(flow.inverters[0].import_kwh for flow in plan.flows) == 0
    assert sum(flow.grid_import for flow in plan.flows) == pytest.approx(0.3)
