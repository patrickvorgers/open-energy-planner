"""Calculation telemetry stays optional while normal publication and failure handling remain authoritative."""

import asyncio
from datetime import UTC, datetime, timedelta

from open_energy_planner.planning import PlanningCoordinator
from open_energy_planner.synthetic import capture
from tests.app.planning.test_planning_pipeline import NOW, service


def test_worker_timeout_keeps_phase_in_calculation_detail_only(tmp_path):
    """Retain diagnostic evidence from a timed-out child while keeping daily rows lightweight."""
    from open_energy_planner.appliances.ev.fallback import EVFallbackAttempt
    from open_energy_planner.optimization.domain import (
        ReserveProof,
        SolvePhase,
        SolveProgress,
        SolveResult,
        Status,
    )
    from open_energy_planner.optimization.performance import CalculationHistory
    from open_energy_planner.planning import PlanningOutcome
    from open_energy_planner.storage.adapters.documents import SqlDocuments
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository

    observed = SolveProgress(SolvePhase.FINANCIAL, True)
    proof = ReserveProof(3, 2, 0, "reserve_recovery_time_limit", 0.6, 0.5)
    timeout = SolveResult(
        Status.ERROR,
        None,
        "worker_timeout",
        0,
        0,
        None,
        timeout_progress=observed,
        reserve_proof=proof,
    )
    primary = SolveResult(Status.NO_CANDIDATE, None, "ev_service_unproven", 0, 120, None)
    attempt = EVFallbackAttempt(
        "ev_service_unproven",
        120,
        120,
        "worker_timeout",
        35,
        30,
        False,
        observed,
        fallback_reserve_proof=proof,
    )
    evidence = {"phase": "financial", "financial_candidate_seen": True}

    repository = SqlPlanRepository(tmp_path)
    try:
        history = CalculationHistory(SqlDocuments(repository.engine, "planning"))
        history.record(
            capture(NOW),
            PlanningOutcome(None, "worker_timeout", timeout),
            NOW,
            NOW + timedelta(seconds=125),
            "worker_timeout",
        )
        later = NOW + timedelta(minutes=5)
        history.record(
            capture(later),
            PlanningOutcome(None, "ev_service_unproven", primary, ev_fallback_attempt=attempt),
            later,
            later + timedelta(seconds=155),
            "ev_service_unproven",
        )
        first_row, second_row = history.day(NOW.date().isoformat(), "UTC")
        assert "timeout_progress" not in first_row and "ev_fallback_attempt" not in second_row
        assert all("reserve_proof" not in row for row in (first_row, second_row))
        assert history.detail(first_row["id"])["timeout_progress"] == evidence
        assert (
            history.detail(second_row["id"])["ev_fallback_attempt"]["fallback_timeout_progress"]
            == evidence
        )
        without_proof = history.detail(second_row["id"])
        assert "reserve_proof" not in without_proof
        assert (
            without_proof["ev_fallback_attempt"]["fallback_reserve_proof"]
            == (history.detail(first_row["id"])["reserve_proof"])
        )
    finally:
        repository.close()


def test_history_failure_cannot_block_validated_publication():
    """A broken history writer is invoked after publication and cannot change ready status or commands."""

    async def scenario():
        """Run real independently checked planning with an unavailable observation store."""
        published, observed = [], []

        async def publish(document):
            """Collect the independently validated document without physical execution."""
            published.append(document)

        async def broken_history(*arguments):
            """Record the attempted evidence before injecting a storage outage."""
            observed.append(arguments)
            raise OSError("Simulated history outage")

        coordinator = PlanningCoordinator(service(), publish, record_calculation=broken_history)
        coordinator.submit(capture(NOW))
        await coordinator.wait()
        assert coordinator.status == "ready"
        assert len(published) == len(observed) == 1
        assert observed[0][-1].reason == "published"
        assert observed[0][1].result.progress
        await coordinator.close()

    asyncio.run(scenario())


def test_old_input_attempt_records_absent_progress_without_calling_solver():
    """An admission rejection is retained with no fabricated solver duration or first candidate."""

    async def scenario():
        """Capture the failed attempt through the same optional observer as successful calculations."""
        observed = []

        async def publish(_document):
            """Fail if invalid old input unexpectedly reaches publication."""
            raise AssertionError("Invalid input was published")

        async def record(*arguments):
            """Retain the completed attempt for independent assertions."""
            observed.append(arguments)

        coordinator = PlanningCoordinator(
            service(clock=lambda: NOW + timedelta(minutes=10)), publish, record_calculation=record
        )
        coordinator.submit(capture(NOW))
        await coordinator.wait()
        assert len(observed) == 1
        assert observed[0][-1].reason == "stale_input"
        assert observed[0][1].result is None

    asyncio.run(scenario())


def test_stalled_history_writer_allows_next_plan_and_drains_on_shutdown(monkeypatch):
    """A blocked optional write cannot delay a second publication, and graceful shutdown waits for evidence."""
    from dataclasses import replace
    from threading import Event

    from aiohttp import web

    from open_energy_planner.optimization.performance import CalculationHistory, register

    entered, release = Event(), Event()
    written, published = [], []

    def stalled_write(_history, observation):
        """Pause persistence behind an explicit test gate without involving a database or native solver."""
        entered.set()
        assert release.wait(5)
        written.append(observation)

    monkeypatch.setattr(CalculationHistory, "write", stalled_write)

    async def scenario():
        """Exercise the production queued callback, coordinator and aiohttp shutdown lifecycle."""
        app = web.Application()
        record = register(app, None, lambda: "UTC")
        runner = web.AppRunner(app)
        await runner.setup()

        async def publish(document):
            """Observe complete validated plans without touching physical devices."""
            published.append(document)

        coordinator = PlanningCoordinator(service(), publish, record_calculation=record)
        cleanup = None
        try:
            original = capture(NOW)
            coordinator.submit(original)
            await coordinator.wait()
            assert await asyncio.to_thread(entered.wait, 2)
            coordinator.submit(replace(original, snapshot_id="next-calculation"))
            await asyncio.wait_for(coordinator.wait(), 1)
            assert len(published) == 2 and not written
            await coordinator.close()
            cleanup = asyncio.create_task(runner.cleanup())
            await asyncio.sleep(0)
            assert not cleanup.done()
        finally:
            release.set()
            await coordinator.close()
            await asyncio.wait_for(cleanup if cleanup else runner.cleanup(), 2)
        assert len(written) == 2
        assert written[1]["snapshot_id"] == "next-calculation"

    asyncio.run(scenario())


def test_history_worker_survives_write_failure_and_bounds_pending_memory(monkeypatch):
    """Thirty-two detached observations fit. Overload is reported and a failed first write cannot stop later ones."""
    from aiohttp import web

    from open_energy_planner.optimization.performance import (
        CalculationHistory,
        CalculationTiming,
        register,
    )

    attempts, written = [], []

    def flaky_write(_history, observation):
        """Fail one write, then retain the following detached values in submission order."""
        attempts.append(observation)
        if len(attempts) == 1:
            raise OSError("Simulated history outage")
        written.append(observation)

    monkeypatch.setattr(CalculationHistory, "write", flaky_write)
    monkeypatch.setattr(CalculationHistory, "prune", lambda _history, _before: False)

    async def scenario():
        """Fill the queue without yielding to its worker, then drain through normal cleanup."""
        app = web.Application()
        record = register(app, None, lambda: "UTC")
        runner = web.AppRunner(app)
        await runner.setup()
        try:
            started = datetime.now(UTC)
            snapshot = capture(started)
            timing = CalculationTiming(started, started, "planning_error")
            for _ in range(34):
                await record(snapshot, None, timing)
        finally:
            await runner.cleanup()
        assert len(attempts) == 32
        assert len(written) == 31
        assert all("problem" not in observation for observation in attempts)

    asyncio.run(scenario())


def test_calculation_capture_preserves_zero_seconds_and_worker_relative_progress():
    """A first candidate at worker start is measured. An absent worker timestamp stays unknown."""
    from dataclasses import replace

    from open_energy_planner.optimization.domain import SolveResult, SolveSample, Status
    from open_energy_planner.optimization.performance import CalculationHistory, CalculationTiming
    from open_energy_planner.planning import PlanningOutcome

    history = CalculationHistory(None)
    snapshot = capture(NOW)
    result = SolveResult(
        Status.FEASIBLE,
        None,
        "time_limit",
        0,
        2,
        None,
        progress=(SolveSample(0.5, 1, None),),
        first_candidate_seconds=0,
        started_at=NOW + timedelta(seconds=3),
    )
    document = {"plan_id": "unpublished-plan", "currency": "EUR"}
    finished = NOW + timedelta(seconds=5)
    outcome = PlanningOutcome(document, "candidate_rejected", result)

    timing = CalculationTiming(NOW, finished, outcome.reason)
    row = history.capture(snapshot, outcome, timing)

    assert row["build_seconds"] == 0
    assert row["duration_seconds"] == 5
    assert row["worker_start_seconds"] == row["first_candidate_seconds"] == 3
    assert row["progress"] == [{"elapsed_seconds": 3.5, "objective": 1, "best_bound": None}]
    assert row["plan_id"] is None
    assert row["currency"] == "EUR"

    without_worker_start = replace(outcome, result=replace(result, started_at=None))
    row = history.capture(snapshot, without_worker_start, timing)

    assert row["worker_start_seconds"] is None
    assert row["first_candidate_seconds"] == 0
    assert row["progress"][0]["elapsed_seconds"] == 0.5


def test_history_worker_rechecks_retention_after_waiting_for_observation(monkeypatch):
    """A timezone change during cleanup can expire a queued observation at the old boundary."""
    from aiohttp import web

    from open_energy_planner.optimization import performance

    boundary_day = datetime(2026, 10, 25, tzinfo=UTC)
    zone = "Europe/Amsterdam"
    written = []

    def prune(_history, cutoff):
        """Switch to UTC at the first successful prune, advancing the retained boundary."""
        nonlocal zone
        if zone == "Europe/Amsterdam":
            assert cutoff == boundary_day - timedelta(hours=2)
            zone = "UTC"
        return False

    monkeypatch.setattr(
        performance, "retained_days", lambda _now, _zone: (boundary_day.date(), None)
    )
    monkeypatch.setattr(performance.CalculationHistory, "prune", prune)
    monkeypatch.setattr(
        performance.CalculationHistory, "write", lambda _history, row: written.append(row)
    )

    async def scenario():
        """Queue one record admitted by the old cutoff and one accepted at the new cutoff."""
        app = web.Application()
        record = performance.register(app, None, lambda: zone)
        runner = web.AppRunner(app)
        await runner.setup()
        try:
            expires = boundary_day - timedelta(minutes=30)
            snapshot = capture(expires)
            await record(
                snapshot, None, performance.CalculationTiming(expires, expires, "planning_error")
            )
            await record(
                snapshot,
                None,
                performance.CalculationTiming(boundary_day, boundary_day, "planning_error"),
            )
        finally:
            await runner.cleanup()

    asyncio.run(scenario())
    assert [row["started_at"] for row in written] == [boundary_day.isoformat()]
