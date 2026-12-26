"""Exercise the peak objective with fixed-power charging and a real native solve."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from open_energy_planner.installation.monthly_peak import MonthlyPeak, peak_summary, quarters
from open_energy_planner.optimization.domain import Interval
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
        MonthlyPeakEvidence(documents).observe(settings, report)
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
