"""Exercise the real solver when priority proof consumes the financial budget."""

from datetime import UTC, datetime, timedelta

import highspy
import pytest

from open_energy_planner.installation.model import BatteryState, InstallationProblem
from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.adapters.highs import HighsSolver, solver
from open_energy_planner.optimization.domain import Battery, Interval, Status
from open_energy_planner.solar.calculation.model import SolarInverter


@pytest.mark.planner_scenario
@pytest.mark.parametrize("invalid_seed", [False, True])
def test_deadline_preserves_only_a_candidate_that_satisfies_proved_priorities(
    monkeypatch, invalid_seed
):
    """Lock a real two-quarter reserve proof and expire before the financial solve."""
    now = datetime(2026, 1, 1, tzinfo=UTC)
    battery = Battery(2, 0, minimum_kwh=1, charge_limit_w=2000, recover_reserve=True)
    problem = InstallationProblem(
        (
            Interval(now, 0.25, 0.4, 0),
            Interval(now + timedelta(minutes=15), 0.25, 0.2, 0),
            Interval(now + timedelta(minutes=30), 0.25, 0.2, 0),
        ),
        (SolarInverter("inverter", 4000, 1),),
        (BatteryState("battery", "inverter", battery),),
        (),
        4000,
        4000,
    )
    prepare = solver._prepare_financial_search

    def expire(native, started, _deadline, observer, tolerance):
        """Keep the deadline after genuine reserve work but before any financial search."""
        if invalid_seed:
            candidate = native.getSolution()
            assert candidate.value_valid
            # The last column is the second checkpoint's bounded deficit slack.
            # Raising it violates only the proved shortfall lock, not device physics.
            candidate.col_value = [*candidate.col_value[:-1], 1.0]
            assert native.setSolution(candidate) == highspy.HighsStatus.kOk
        return prepare(native, started, float("-inf"), observer, tolerance)

    monkeypatch.setattr(solver, "_prepare_financial_search", expire)
    outcome = HighsSolver().solve(problem)

    assert outcome.stop_reason == "time_limit"
    assert outcome.best_bound is None
    assert outcome.financial_started_seconds is None
    if invalid_seed:
        assert outcome.status == Status.NO_CANDIDATE
        assert outcome.plan is None
    else:
        assert outcome.status == Status.FEASIBLE
        assert outcome.plan is not None
        validate(problem, outcome.plan)
        assert outcome.plan.flows[0].batteries[0].end_kwh == pytest.approx(0.5)
        assert outcome.plan.flows[1].batteries[0].end_kwh == pytest.approx(1.0)
