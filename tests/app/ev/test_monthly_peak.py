"""Exercise the peak objective with fixed-power charging and a real native solve."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from open_energy_planner.appliances.ev.model import refine
from open_energy_planner.installation.model import BatteryState, InstallationProblem
from open_energy_planner.installation.monthly_peak import MonthlyPeak, peak_summary, quarters
from open_energy_planner.optimization.domain import Battery, Interval
from open_energy_planner.solar.calculation.model import SolarInverter
from tests.app.ev.support.solver import START, problem, solve, work


@pytest.mark.parametrize(
    "target_soc, expected_kw, exceeded", [(51, 8 / 3, False), (54.125, 11, True)]
)
def test_fixed_ev_uses_real_eleven_kilowatt_at_five_kw_target(target_soc, expected_kw, exceeded):
    """At 90% efficiency, 1% of the 60 kWh pack draws 2/3 kWh from the grid.

    That averages 8/3 kW over 15 minutes. A 4.125% gain draws 2.75 kWh,
    requiring the full quarter at the charger's fixed 11 kW.
    """
    ev = work(target_soc=target_soc, deadline=START + timedelta(minutes=15))
    physical = problem((ev,), prices=(0.2,), hours=0.25)
    policy = MonthlyPeak(5, "Europe/Brussels", START, 4)
    inputs = replace(physical, monthly_peak=policy)
    result = solve(inputs)
    active = [entry for flow in result.flows for entry in flow.ev if entry.ac_kwh > 0]
    assert all(entry.power_w == 11000 for entry in active)
    (summary,) = peak_summary(policy, inputs.intervals, result.flows)
    assert summary["planned_kw"] == pytest.approx(expected_kw)
    assert summary["exceeds_target"] is exceeded
    assert summary["ev_sessions"] == ["session-a"]


def test_new_local_month_starts_at_configured_goal():
    """A 5.8 kW measured peak applies only before midnight in Belgium."""
    start = datetime(2026, 10, 31, 22, 45, tzinfo=UTC)
    policy = MonthlyPeak(5, "Europe/Brussels", start, 5.8)
    steps = (Interval(start, 0.25, 0.2, 0), Interval(start + timedelta(minutes=15), 0.25, 0.2, 0))
    months = [month for month, _, _ in quarters(steps, policy.timezone)]
    assert months == ["2026-10", "2026-11"]
    assert [policy.effective_target(month) for month in months] == [5.8, 5]
    assert policy.measurement("2026-11") is None


def test_optional_settings_keep_existing_version_and_allow_explicit_removal():
    """Leave existing revisions and planner behavior unchanged until the goal is configured."""
    from open_energy_planner.installation.model import Installation
    from open_energy_planner.installation.storage import parse_edit, sources

    original = Installation("sensor.grid", 17000, 10000)
    assert "monthly_peak_target_kw" not in original.record()
    assert [binding.key for binding in sources(original).bindings] == ["grid.power"]
    original_wire = json.loads(json.dumps(original.record()))
    configured = parse_edit(
        {
            **original_wire,
            "monthly_peak_target_kw": 5,
            "monthly_peak_entity": "sensor.p1_monthly_peak",
        },
        original,
    )
    bindings = sources(configured).bindings
    assert (bindings[-1].key, bindings[-1].required) == ("grid.monthly_peak", False)
    cleared = parse_edit(
        {**original_wire, "monthly_peak_target_kw": None, "monthly_peak_entity": None},
        configured,
    )
    assert cleared.version == original.version


def test_measured_peak_survives_reload_and_ignores_previous_month(tmp_path):
    """Retain the highest meter value until the local calendar month changes."""
    from open_energy_planner.home_assistant.observations import Observation, ObservationReport
    from open_energy_planner.installation.location import SiteLocation
    from open_energy_planner.installation.model import Installation
    from open_energy_planner.installation.monthly_peak import MonthlyPeakEvidence
    from open_energy_planner.storage.adapters.documents import SqlDocuments
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository

    repository = SqlPlanRepository(tmp_path)
    try:
        documents = SqlDocuments(repository.engine, "installation")
        settings = Installation(
            "sensor.grid",
            17000,
            10000,
            monthly_peak_target_kw=5,
            monthly_peak_entity="sensor.p1_monthly_peak",
        )
        end = datetime(2026, 10, 31, 22, 59, tzinfo=UTC)
        reading = Observation(
            "grid.monthly_peak",
            "sensor.p1_monthly_peak",
            5800,
            "W",
            end,
            end,
            "ha_report",
        )
        report = ObservationReport(
            "report",
            settings.version,
            end,
            (reading,),
            (),
            SiteLocation(50.85, 4.35, "Europe/Brussels"),
        )
        evidence = MonthlyPeakEvidence(documents)
        with (
            patch.object(documents, "write", side_effect=OSError("storage unavailable")),
            pytest.raises(OSError, match="storage unavailable"),
        ):
            evidence.observe(settings, report)
        missing = replace(report, readings=())
        assert evidence.policy(settings, missing, end).measured_kw == 5.8
        evidence.observe(settings, missing)

        restored = MonthlyPeakEvidence(documents)
        lower = replace(report, readings=(replace(reading, value=5100),))
        restored.observe(settings, lower)
        assert restored.policy(settings, replace(report, readings=()), end).measured_kw == 5.8
        after_midnight = end + timedelta(minutes=2)
        assert restored.policy(settings, report, after_midnight).measured_kw is None
    finally:
        repository.close()


def test_original_snapshot_preserves_optional_peak_policy():
    """The enabled input survives archive replay and the disabled field is omitted."""
    from open_energy_planner.planning import InputSnapshot
    from open_energy_planner.runtime.diagnostics.solver_replay import restore_problem

    physical = problem((), prices=(0.2,), hours=0.25)
    snapshot = InputSnapshot(
        "snapshot", "config", START, "measurement", "forecast", "price", physical
    )
    assert "monthly_peak" not in snapshot.record()["problem"]
    enabled = replace(
        snapshot,
        problem=replace(physical, monthly_peak=MonthlyPeak(5, "Europe/Brussels", START, 5.8)),
    )
    record = enabled.record()["problem"]
    assert record["monthly_peak"]["measured_kw"] == 5.8
    assert restore_problem(record) == enabled.problem


@pytest.mark.parametrize("with_peak", [False, True])
def test_native_48h_plan_serves_fixed_ev_with_stationary_battery(with_peak, monkeypatch):
    """An increase from 50% to 95% of a 60 kWh pack requires exactly 27 kWh stored.

    Eight hours allow the fixed charger to deliver that energy. The 4 kWh
    starting charge can cover expensive household quarters, and a 13 ct/kWh
    window allows replenishment before the next 28 ct/kWh window. Near-full
    11 kW charging quarters still exceed 5 kW even with 4 kW of battery support.
    The independent solver validator checks each flow.
    """
    from open_energy_planner.optimization.adapters.highs import monthly_peak as peak_solver

    budgets = []
    set_time_budget = peak_solver.set_time_budget

    def track_budget(native, seconds):
        budgets.append(seconds)
        return set_time_budget(native, seconds)

    monkeypatch.setattr(peak_solver, "set_time_budget", track_budget)
    intervals = tuple(
        Interval(
            START + timedelta(minutes=15 * index),
            0.25,
            (0.32, 0.13, 0.28, 0.17)[index // 24 % 4],
            0.06,
            load_kwh=(0.24, 0.39, 0.31)[index % 3],
        )
        for index in range(192)
    )
    inputs = InstallationProblem(
        intervals,
        (SolarInverter("hybrid", 5000, 0.95, True),),
        (
            BatteryState(
                "home", "hybrid", Battery(10, 4, charge_limit_w=4000, discharge_limit_w=4000)
            ),
        ),
        (),
        16000,
        11000,
        monthly_peak=MonthlyPeak(5, "Europe/Amsterdam", START, 4) if with_peak else None,
    )
    inputs = refine(inputs, (work(target_soc=95, deadline=START + timedelta(hours=8)),))

    plan = solve(inputs)

    assert len(plan.flows) == len(inputs.intervals)
    assert sum(step.duration_h for step in inputs.intervals) == pytest.approx(48)
    assert sum(entry.stored_kwh for flow in plan.flows for entry in flow.ev) == pytest.approx(27)
    assert any(flow.batteries[0].discharge_kwh > 0 for flow in plan.flows)
    if with_peak:
        (seconds,) = budgets
        assert 0 < seconds <= 2
        (summary,) = peak_summary(inputs.monthly_peak, inputs.intervals, plan.flows)
        assert summary["planned_kw"] >= 5
    else:
        assert not budgets


def test_recorded_monthly_peak_uses_complete_quarters_and_survives_reload(tmp_path):
    """Retain the highest evidenced quarter while leaving missing quarters unknown."""
    from types import SimpleNamespace

    from open_energy_planner.installation.model import Installation
    from open_energy_planner.installation.monthly_peak_history import RecordedMonthlyPeak
    from open_energy_planner.storage.adapters.documents import SqlDocuments
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository

    zone = "Europe/Amsterdam"
    now = datetime(2026, 11, 1, 0, 5, tzinfo=UTC)
    settings = Installation("sensor.grid", 17000, 10000, monthly_peak_target_kw=5)
    repository = SqlPlanRepository(tmp_path)
    try:
        documents = SqlDocuments(repository.engine, "installation")
        catalogue = SimpleNamespace(
            value={"suggestions": {"settlement": {"imports": ["sensor.import_kwh"]}}}
        )
        history = RecordedMonthlyPeak(documents)
        history.catalogue = catalogue
        assert history.measured(now, zone) is None
        request = history.request(settings, now, zone)
        assert request["end"] - request["start"] == 3600
        with pytest.raises(ValueError, match="coverage"):
            history.accept(request, {**request, "quarter_kwh": [1.45]})
        history.accept(request, {**request, "quarter_kwh": [0.5, None, 1.45, 0]})
        restored = RecordedMonthlyPeak(documents)
        restored.catalogue = catalogue
        assert restored.measured(now, zone) == pytest.approx(5.8)
        assert restored.request(settings, now, zone) is None
        assert restored.measured(now + timedelta(days=31), zone) is None
        assert restored.request(replace(settings, monthly_peak_target_kw=None), now, zone) is None
        assert (
            restored.request(
                replace(settings, monthly_peak_entity="sensor.monthly_peak"), now, zone
            )
            is None
        )
    finally:
        repository.close()
