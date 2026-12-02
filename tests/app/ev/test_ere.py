"""Check Dutch booking evidence and the planner's marginal reward on real HiGHS flows."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from open_energy_planner.app import _prepare_live_appliances
from open_energy_planner.appliances.ev.ere import (
    BookingCredit,
    MeterEvidence,
    meter_evidence,
    period_bounds,
)
from open_energy_planner.appliances.ev.model import EVFlow, refine
from open_energy_planner.history.importer import CumulativeHistory, EnergyEndpoint
from open_energy_planner.installation.model import (
    InstallationFlow,
    InstallationPlan,
    InstallationProblem,
    PVUnit,
)
from open_energy_planner.optimization.adapters.highs.ere import _timing
from open_energy_planner.optimization.domain import Costs, Interval
from open_energy_planner.planning import InputSnapshot
from open_energy_planner.solar.calculation.model import SolarInverter
from tests.app.ev.support.solver import START, solve, work

ZONE = "Europe/Amsterdam"
YEAR_START = datetime(2025, 12, 31, 23, tzinfo=UTC)
APRIL_START = datetime(2026, 3, 31, 22, tzinfo=UTC)
JULY_START = datetime(2026, 6, 30, 22, tzinfo=UTC)
HOUR = timedelta(hours=1)


def endpoints(*rows):
    """Turn end-of-hour cumulative readings into Recorder rows labeled by hour start."""
    return tuple(EnergyEndpoint(boundary - HOUR, amount) for boundary, amount in rows)


@pytest.mark.parametrize(("charged", "expected"), [(4000, 4000), (6000, 5000)])
def test_booking_uses_gross_import_and_one_cap_for_multiple_chargers(charged, expected):
    """Match both NEa examples on one connection with two participating meters."""
    end = APRIL_START + timedelta(days=8)
    evidence = MeterEvidence(
        {"period": "quarter", "rate": 0.08},
        ZONE,
        ("point-a", "point-b"),
        (
            endpoints((APRIL_START, 10), (end, 3010)),
            endpoints((APRIL_START, 7), (end, charged - 2993)),
        ),
        (endpoints((APRIL_START, 810), (end, 5810)),),
    )
    summary = evidence.summary(end + timedelta(minutes=45))
    assert summary["start"] == APRIL_START.isoformat()
    assert summary["end"] == JULY_START.isoformat()
    assert summary["through"] == end.isoformat()
    assert summary["chargers"] == {"point-a": 3000, "point-b": charged - 3000}
    assert summary["gross_import_kwh"] == 5000
    assert summary["eligible_kwh"] == expected
    assert summary["estimated_income"] == pytest.approx(expected * 0.08)


def test_partial_history_keeps_totals_unknown_and_year_bounds_follow_local_time():
    """A missing period opening is distinct from a genuinely observed zero."""
    end = YEAR_START + timedelta(days=41)
    evidence = MeterEvidence(
        {"period": "year", "rate": 0.08},
        ZONE,
        ("point-a",),
        (endpoints((YEAR_START + HOUR, 10), (end, 3010)),),
        (endpoints((YEAR_START, 810), (end, 5810)),),
    )
    summary = evidence.summary(end)
    assert "eligible_kwh" not in summary
    assert summary["start"] == YEAR_START.isoformat()
    assert period_bounds(end, ZONE, "year")[1] == datetime(2026, 12, 31, 23, tzinfo=UTC)


def test_new_year_projection_uses_history_even_before_first_completed_hour():
    """An empty new calendar year still has projected imports and charging."""
    new_year = datetime(2026, 12, 31, 23, tzinfo=UTC)
    tip = new_year - HOUR
    trailing = tip - timedelta(days=28)
    evidence = MeterEvidence(
        {"period": "year", "rate": 0.09},
        ZONE,
        ("point-a",),
        (endpoints((YEAR_START, 0), (trailing, 1000), (tip, 1028)),),
        (endpoints((YEAR_START, 0), (trailing, 1000), (tip, 1084)),),
    )
    problem = InstallationProblem((Interval(new_year, 0.25, 0.2, 0.04),), (), (), (), 11000, 11000)
    (credit,) = evidence.project(problem)
    assert credit.start == new_year
    assert credit.measured_import_kwh == credit.measured_charge_kwh == 0
    assert credit.base_import == pytest.approx(730)
    assert credit.base_charge == pytest.approx(365 - 0.25 / 24)


@pytest.mark.parametrize(
    ("country", "currency", "expected"),
    [("NL", "EUR", True), ("BE", "EUR", False), (None, "EUR", False), ("NL", "USD", False)],
)
def test_live_preparation_only_adds_ere_for_dutch_eur_installations(country, currency, expected):
    """The production preparation step uses HA gross-import roles and the admitted contract."""
    inputs = two_quarters()
    trailing = START - timedelta(days=28)
    charger = CumulativeHistory(
        "sensor.charger", endpoints((YEAR_START, 1000), (trailing, 1150), (START, 1250))
    )
    incoming = CumulativeHistory(
        "sensor.import", endpoints((YEAR_START, 7000), (trailing, 7300), (START, 7600))
    )
    ev = SimpleNamespace(
        state={
            "points": [
                {
                    "id": "point-a",
                    "energy_entity": charger.entity_id,
                    "ere": {"period": "year", "rate": 0.083},
                }
            ]
        },
        consumers=SimpleNamespace(histories={charger.entity_id: charger}, options=()),
    )
    demand = SimpleNamespace(histories={incoming.entity_id: incoming})
    catalogue = {
        "country": country,
        "timezone": ZONE,
        "suggestions": {"settlement": {"imports": [incoming.entity_id]}},
    }
    thermal = SimpleNamespace(prepare=lambda snapshot, _demand, _now, _zone: snapshot)
    snapshot = InputSnapshot(
        "source", "configuration", START, "meter", "forecast", "tariff", inputs
    )
    prepared = _prepare_live_appliances(
        snapshot, START, thermal, ev, demand, (catalogue, SimpleNamespace(currency=currency))
    )
    assert bool(prepared.problem.ere_credits) is expected
    assert prepared.problem.ev_work == inputs.ev_work
    if expected:
        (credit,) = prepared.problem.ere_credits
        assert (credit.measured_charge_kwh, credit.measured_import_kwh) == (250, 600)


def test_overlapping_charger_and_import_meters_disable_credit_and_explain_the_setup():
    """A shared meter remains invalid even when its cumulative history is complete."""
    trailing = START - timedelta(days=28)
    history = CumulativeHistory(
        "sensor.shared", endpoints((YEAR_START, 1000), (trailing, 1150), (START, 1250))
    )
    source = SimpleNamespace(histories={history.entity_id: history}, options=())
    catalogue = {
        "country": "NL",
        "timezone": ZONE,
        "suggestions": {"settlement": {"imports": [history.entity_id]}},
    }
    point = {
        "id": "point-a",
        "energy_entity": history.entity_id,
        "ere": {"period": "year", "rate": 0.08},
    }
    evidence = meter_evidence([point], catalogue, source, source)
    assert evidence.summary(START)["overlapping_meters"] is True
    assert "eligible_kwh" not in evidence.summary(START)
    assert evidence.project(two_quarters()) == ()


def two_quarters():
    """A 1 kWh EV task can use midday solar or the more expensive dark quarter."""
    departure = START + timedelta(minutes=30)
    car = work(
        deadline=departure,
        capacity_kwh=20,
        target_soc=55,
        maximum_w=4000,
        efficiency_stages=((4000, 100),),
    )
    base = InstallationProblem(
        (
            Interval(START, 0.25, 0.1, 0.02, pv_kwh=1, pv_sources=(("roof", 1),)),
            Interval(START + timedelta(minutes=15), 0.25, 0.1, 0.02, pv_sources=(("roof", 0),)),
        ),
        (SolarInverter("inverter", 4000, 1),),
        (),
        (PVUnit("roof", "inverter", True),),
        4000,
        4000,
    )
    return refine(base, (car,))


@pytest.mark.parametrize(
    ("prior_import", "expected_index", "expected_timing"), [(0, 1, "changed"), (100, 0, "same")]
)
def test_ere_changes_timing_only_when_period_cap_is_binding(
    prior_import, expected_index, expected_timing
):
    """A capped period prefers dark grid charging. Sufficient prior import keeps cheaper solar."""
    inputs = two_quarters()
    reference = solve(inputs)
    assert reference.flows[0].ev[0].ac_kwh == pytest.approx(1)
    credit = BookingCredit(START, START + HOUR, ("point-a",), 0.2, 10, prior_import, 0, 0)
    plan = solve(replace(inputs, ere_credits=(credit,)))
    by_quarter = [
        sum(
            flow.ev[0].ac_kwh
            for step, flow in zip(inputs.intervals, plan.flows, strict=True)
            if START + timedelta(minutes=15 * index)
            <= step.start
            < START + timedelta(minutes=15 * (index + 1))
        )
        for index in range(2)
    ]
    assert by_quarter[expected_index] == pytest.approx(1)
    assert sum(by_quarter) == pytest.approx(1)
    assert plan.costs.ere_income == pytest.approx(0.2)
    assert dict(plan.ere_timing) == {"session-a": expected_timing}


def test_ere_detects_moved_energy_when_both_quarters_still_charge():
    """Moving half a kWh changes timing even when neither charge window disappears."""
    inputs = two_quarters()
    credit = BookingCredit(START, START + HOUR, ("point-a",), 0.2, 10, 0, 0, 0)
    problem = replace(inputs, ere_credits=(credit,))

    def flow(grid_import, grid_export, charging):
        return InstallationFlow(
            grid_import,
            grid_export,
            (),
            (),
            (),
            (EVFlow("session-a", charging, charging, charging * 4000),),
        )

    reference = InstallationPlan(
        (flow(0, 0, 1.0), flow(0.5, 0, 0.5)),
        Costs(0.05, 0, 0, 0, 0.05, 0, 0.05),
    )
    selected = InstallationPlan(
        (flow(0, 0.5, 0.5), flow(1.0, 0, 1.0)),
        Costs(0.10, 0.01, 0, 0, 0.09, 0, -0.11, 0.2),
    )
    assert _timing(selected, reference, problem) == (("session-a", "changed"),)


def test_ineligible_work_cannot_unlock_another_chargers_credit():
    """Unrelated EV demand or gross import cannot earn ERE for an inactive charger."""
    inputs = two_quarters()
    credit = BookingCredit(START, START + HOUR, ("other-point",), 1, 10, 0, 0, 0)
    plan = solve(replace(inputs, ere_credits=(credit,)))
    assert plan.costs.ere_income == 0
    assert plan.flows[0].ev[0].ac_kwh == pytest.approx(1)
