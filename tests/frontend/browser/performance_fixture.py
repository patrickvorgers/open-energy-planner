"""Persist explicitly synthetic calculation evidence for real responsive API/browser acceptance."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from open_energy_planner.appliances.ev.fallback import EVFallbackAttempt
from open_energy_planner.optimization.domain import SolveOptions, SolveResult, SolveSample, Status
from open_energy_planner.optimization.performance import CalculationHistory
from open_energy_planner.planning import PlanningOutcome
from open_energy_planner.runtime.diagnostics.solver_replay import LocalSolveCapture
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
from open_energy_planner.synthetic import capture


def seed(directory, *, saved_capture=False):
    """Create three comparable-looking runs with distinct measured timing and proof outcomes.

    These are independent UI inputs, not solver performance claims. The final run
    lacks a first-candidate observation. Yesterday has a single zero-cost result.
    """
    repository = SqlPlanRepository(directory)
    history = CalculationHistory(SqlDocuments(repository.engine, "planning"))
    today = (
        datetime.now(ZoneInfo("Europe/Amsterdam"))
        .replace(hour=8, minute=0, second=0, microsecond=0)
        .astimezone(UTC)
    )
    for index, (duration, first, reason) in enumerate(
        ((22, 4, "optimal"), (120.2, 12, "time_limit"), (8, None, "optimal"))
    ):
        started = today + timedelta(minutes=15 * index)
        result = SolveResult(
            Status.FEASIBLE if reason == "time_limit" else Status.OPTIMAL,
            None,
            reason,
            0.2,
            duration - 0.2,
            -0.51,
            progress=(SolveSample(duration, -0.5, -0.51),)
            if index == 2
            else (SolveSample(first or duration, -0.44, -0.6), SolveSample(duration, -0.5, -0.51)),
            financial_started_seconds=1,
            first_candidate_seconds=first,
            time_limit_seconds=30 if index == 2 else 120,
        )
        history.record(
            capture(started),
            PlanningOutcome(
                {"plan_id": f"fixture-plan-{index}", "currency": "EUR"},
                "validated",
                result,
                ev_fallback_attempt=EVFallbackAttempt(
                    "ev_service_unproven", 4, 120, "optimal", 2, 30, True
                )
                if index == 2
                else None,
            ),
            started,
            started + timedelta(seconds=duration),
            "published",
        )
    if saved_capture:
        _seed_recorded_capture(directory, history, today)
    started = today - timedelta(days=1)
    history.record(
        capture(started),
        PlanningOutcome(
            None,
            "candidate_rejected",
            SolveResult(Status.ERROR, None, "native_run_error", 0, 0, None),
        ),
        started,
        started + timedelta(seconds=2),
        "candidate_rejected",
    )
    repository.close()


def _seed_recorded_capture(directory, history, today):
    """Provide one real file and full-day synthetic history for capture evidence."""
    capture_store = LocalSolveCapture(directory)
    local = today.astimezone(ZoneInfo("Europe/Amsterdam"))
    captured_at = local.replace(hour=17).astimezone(UTC)
    failure = SolveResult(Status.NO_CANDIDATE, None, "native_time_limit", 0.3, 119.7, None)
    capture_store.schedule("failure")
    identity = capture_store.store((capture(captured_at).problem, SolveOptions(120), 125), failure)
    midnight = local.replace(hour=0)
    first, end = midnight.astimezone(UTC), (midnight + timedelta(days=1)).astimezone(UTC)
    quarter = timedelta(minutes=15)
    starts = [first + quarter * index for index in range((end - first) // quarter)]
    starts.append(local.replace(hour=23, minute=55).astimezone(UTC))
    for index, started in enumerate(starts):
        if started in (today, today + timedelta(minutes=15), today + timedelta(minutes=30)):
            continue
        if started in (captured_at, starts[-1]):
            result = SolveResult(
                Status.NO_CANDIDATE,
                None,
                "native_time_limit",
                0.3,
                119.7,
                None,
                capture_id=identity if started == captured_at else None,
            )
            reason, document, duration = "planning_error", None, 120
        else:
            duration = 9 + (index * 17) % 70
            result = SolveResult(
                Status.OPTIMAL,
                None,
                "optimal",
                0.3,
                duration - 0.3,
                -0.5,
                first_candidate_seconds=duration / 4,
                time_limit_seconds=120,
            )
            reason, document = "published", {"plan_id": f"synthetic-{index}", "currency": "EUR"}
        history.record(
            capture(started),
            PlanningOutcome(document, reason, result),
            started,
            started + timedelta(seconds=duration),
            reason,
        )
