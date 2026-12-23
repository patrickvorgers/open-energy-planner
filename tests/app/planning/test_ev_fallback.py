"""Verify that only a checked, command-free EV fallback can replace a planning round."""

import asyncio
from dataclasses import replace
from threading import Event
from time import monotonic, sleep

import pytest

from custom_components.open_energy_planner.protocol import Plan
from open_energy_planner.appliances.ev.fallback import uncontrolled_snapshot
from open_energy_planner.demand.calculation.composition import (
    LoadComponent,
    LoadStep,
    validate_components,
)
from open_energy_planner.installation.commands import execution_document
from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.optimization.adapters.process import worker
from open_energy_planner.optimization.domain import (
    Battery,
    Interval,
    SolvePhase,
    SolveProgress,
    SolveResult,
    Status,
    Strategy,
)
from open_energy_planner.planning import (
    PlanningCoordinator,
    PlanningService,
    PublicationSuperseded,
)
from open_energy_planner.runtime.diagnostics.planning_notifications import (
    PlanningStatus,
    planning_notifications,
)
from open_energy_planner.synthetic import capture
from tests.app.ev.support.solver import START, problem, work
from tests.app.installation.support.problems import installation_problem


def snapshot():
    """Two intervals with 2 and 3 kWh of expected charging and 1 kWh of other load each."""
    from datetime import timedelta

    intervals = (
        Interval(START, 1, 0.5, 0, load_kwh=1),
        Interval(START + timedelta(hours=1), 1, 0.1, 0, load_kwh=1),
    )
    inputs = installation_problem(
        intervals,
        Battery(1, 0, charge_limit_w=0, discharge_limit_w=0),
        grid_import_limit_w=16000,
        grid_export_limit_w=11000,
    )
    household = tuple(LoadStep(interval.start, 1, 1) for interval in intervals)
    replaced = tuple(LoadStep(interval.start, 1, 0) for interval in intervals)
    charger = tuple(
        LoadStep(interval.start, 1, energy)
        for interval, energy in zip(intervals, (2, 3), strict=True)
    )
    charging = work()
    return replace(
        capture(START),
        problem=replace(inputs, ev_work=(charging,)),
        ev_connections=(
            {"point_id": charging.point_id, "vehicle_id": charging.vehicle_id, "soc": 50},
        ),
        ev_revision="ev-settings",
        ev_power_bounds=(("sensor.charger", 11000),),
        load_components=(
            LoadComponent(None, "household", household, household),
            LoadComponent("sensor.charger", "charger", charger, replaced),
        ),
    )


def test_fallback_restores_load_and_protects_both_directions():
    """Reserve import for 11 kW charging and export for the chance of no charging."""
    original = snapshot()
    fallback = uncontrolled_snapshot(original)
    assert tuple(interval.load_kwh for interval in fallback.problem.intervals) == (3, 4)
    assert fallback.problem.grid_import_limit_w == 7000
    assert fallback.problem.grid_export_limit_w == 8000
    assert fallback.problem.ev_work == ()
    assert fallback.ev_connections == original.ev_connections
    assert fallback.load_components[1].steps == original.load_components[1].forecast_steps
    assert original.problem.intervals[0].load_kwh == 1
    assert (
        uncontrolled_snapshot(replace(original, load_components=original.load_components[:1]))
        is None
    )
    assert (
        uncontrolled_snapshot(
            replace(original, problem=replace(original.problem, grid_export_limit_w=1000))
        )
        is None
    )


def test_fallback_keeps_the_phase_budget_for_a_point_without_admitted_work():
    """A second, assigned point's forecast cannot join balanced household demand."""
    original = snapshot()
    charger = original.load_components[1]
    other = replace(
        charger,
        entity_id="sensor.other_charger",
        forecast_steps=tuple(replace(step, kwh=0.5) for step in charger.forecast_steps),
    )
    candidate = replace(
        original,
        problem=replace(original.problem, connection_phases=3),
        ev_power_bounds=(*original.ev_power_bounds, (other.entity_id, 3000)),
        load_components=(*original.load_components, other),
    )
    assert uncontrolled_snapshot(candidate) is not None
    mixed = replace(candidate, problem=replace(candidate.problem, ev_phase_configured=True))
    assert uncontrolled_snapshot(mixed) is None


def test_fallback_restores_only_the_removed_fraction_of_complete_charging_load():
    """Original and fallback partitions validate against the same independently summed AC load."""
    from datetime import timedelta

    original = snapshot()
    base, charger = original.load_components
    first, second = charger.forecast_steps
    split = (
        LoadStep(first.start, 0.25, 0.5),
        LoadStep(first.start + timedelta(minutes=15), 0.75, 1.5),
        second,
    )
    intervals = tuple(
        replace(step, load_kwh=load)
        for step, load in zip(original.problem.intervals, (1.25, 1.5), strict=True)
    )
    retained = (replace(first, kwh=0.25), replace(second, kwh=0.5))
    original = replace(
        original,
        problem=replace(original.problem, intervals=intervals),
        load_components=(base, replace(charger, forecast_steps=split, steps=retained)),
    )
    validate_components(
        original.problem, original.load_components, controlled_entities=(charger.entity_id,)
    )

    fallback = uncontrolled_snapshot(original)
    assert fallback is not None
    assert tuple(step.load_kwh for step in fallback.problem.intervals) == (3, 4)
    assert fallback.problem.grid_import_limit_w == 7000
    assert fallback.problem.grid_export_limit_w == 8000
    assert fallback.load_components[1].steps == split
    assert original.load_components[1].steps == retained
    validate_components(fallback.problem, fallback.load_components)


@pytest.mark.parametrize(
    "defect", ["duplicate_meter", "original_gap", "retained_gap", "over_limit"]
)
def test_fallback_rejects_ambiguous_or_unbounded_charger_evidence(defect):
    """Without attributable coverage or physical headroom no alternative snapshot is admissible."""
    original = snapshot()
    base, charger = original.load_components
    if defect == "duplicate_meter":
        components = (base, charger, charger)
    else:
        original_steps, retained_steps = charger.forecast_steps, charger.steps
        if defect == "original_gap":
            original_steps = original_steps[:-1]
        elif defect == "retained_gap":
            retained_steps = retained_steps[:-1]
        else:
            original_steps = (replace(original_steps[0], kwh=12), *original_steps[1:])
        components = (base, replace(charger, forecast_steps=original_steps, steps=retained_steps))
    assert uncontrolled_snapshot(replace(original, load_components=components)) is None


@pytest.mark.parametrize("reject", [False, True])
@pytest.mark.parametrize(
    "stop_reason", ["ev_service_unproven", "ev_service_time_limit", "worker_timeout"]
)
def test_verified_fallback_publishes_and_has_no_ev_permissions(monkeypatch, reject, stop_reason):
    """Use the real fallback optimizer after an injected EV proof failure, then validate the HA plan."""
    original_solve = HighsSolver.solve
    checked = Event()

    def solve(solver, inputs, options):
        """Only inject the proof failure on the controlled attempt."""
        if inputs.ev_work:
            assert options.time_limit_s == 120
            solver.observe_progress(SolveProgress(SolvePhase.EV))
            assert checked.wait(5)
            progress = SolveProgress(SolvePhase.EV) if stop_reason == "worker_timeout" else None
            return SolveResult(
                Status.NO_CANDIDATE, None, stop_reason, 0, 0, None, timeout_progress=progress
            )
        assert options.time_limit_s == 30
        return original_solve(solver, inputs, options)

    def run_child(target, primary, timeout, *options, on_progress, cancel=None):
        """Run both sides of the worker contract without crossing a process boundary."""
        assert timeout == (150 if primary.ev_work else 60)
        assert cancel is not None and not cancel.is_set()
        received = []

        class Sender:
            """Collect a single worker response."""

            def send(self, value):
                """Collect the transmitted result."""
                if isinstance(value, SolveProgress):
                    on_progress(value)
                else:
                    received.append(value)

            def close(self):
                """Complete the in-memory worker channel."""

        target(primary, Sender(), *options)
        (result,) = received
        return result

    async def scenario():
        """Publish through the coordinator using the independent validation path."""
        documents = []

        async def publish(document):
            """Collect the exact candidate approved for publication."""
            documents.append(document)

        def validate_candidate(inputs, plan):
            """Use independent validation and allow a deliberate candidate rejection."""
            try:
                if reject:
                    raise ValueError("Grid bound")
                return validate(inputs, plan)
            finally:
                checked.set()

        coordinator = PlanningCoordinator(
            PlanningService(
                worker.ProcessSolver(), clock=lambda: START, validator=validate_candidate
            ),
            publish,
        )
        coordinator.submit(snapshot())
        await coordinator.wait()
        if reject:
            assert coordinator.status == "failed"
            assert coordinator.reason == stop_reason
            assert not documents
            return
        assert coordinator.status == "ready"
        assert coordinator.reason == "ev_control_deferred"
        (document,) = documents
        assert document["ev_control_deferred"] is True
        assert document["ev_fallback_reason"] == stop_reason
        assert [flow["grid_import"] for flow in document["expected_flows"]] == pytest.approx([3, 4])
        assert document["ev_context"]["work"] == []
        assert document["ev_schedule"] == []
        from open_energy_planner.savings.api import initial_plan_view

        chart = initial_plan_view(document)
        assert chart["ev_control_deferred"]
        assert chart["input_snapshot"]["ev_connections"] == list(snapshot().ev_connections)
        assert all(
            device.kind != "ev"
            for step in Plan.parse(execution_document(document), "demo-1").steps
            for device in step.command.devices
        )

    monkeypatch.setattr(HighsSolver, "solve", solve)
    monkeypatch.setattr(worker, "run_child", run_child)
    monkeypatch.setattr(worker, "EV_BASE_DELAY_SECONDS", 0)
    asyncio.run(scenario())


def test_unrelated_solver_failure_does_not_remove_charging(monkeypatch):
    """Restrict the fallback to the EV priority proof failure."""
    inputs = snapshot().problem
    result = SolveResult(Status.NO_CANDIDATE, None, "reserve_recovery_time_limit", 0, 0, None)

    base = uncontrolled_snapshot(snapshot()).problem

    def solve(problem, _strategy, **_limits):
        """Leave the unrelated failure authoritative despite a solvable base."""
        return result if problem is inputs else HighsSolver().solve(problem)

    solver = worker.ProcessSolver()
    monkeypatch.setattr(solver, "_run", solve)
    assert asyncio.run(solver.solve_with_ev_fallback(inputs, base)) == (result, None)


@pytest.mark.parametrize("budget", [None, 180, 240])
def test_failed_fallback_preserves_primary_stop_and_records_both_attempts(monkeypatch, budget):
    """Record the failed base child without replacing the controlled stop or adding a retry."""
    primary = snapshot().problem
    fallback = uncontrolled_snapshot(snapshot()).problem
    primary_result = SolveResult(Status.NO_CANDIDATE, None, "ev_service_time_limit", 0, 0, None)
    base_ran = Event()

    def run_child(_target, inputs, timeout, options, *, on_progress, cancel=None):
        """Inject each deadline independently and require the base to start first."""
        assert options.strategy == Strategy.COST
        if inputs is primary:
            assert (timeout, options.time_limit_s) == ((budget or 120) + 30, budget or 120)
            on_progress(SolveProgress(SolvePhase.EV))
            assert cancel is not None and not cancel.is_set() and base_ran.wait(5)
            return primary_result
        assert inputs is fallback and (timeout, options.time_limit_s) == (60, 30)
        assert not cancel.is_set()
        on_progress(SolveProgress(SolvePhase.FINANCIAL, True))
        base_ran.set()
        raise TimeoutError("worker_timeout")

    monkeypatch.setattr(worker, "run_child", run_child)
    monkeypatch.setattr(worker, "EV_BASE_DELAY_SECONDS", 0)
    result, attempt = asyncio.run(
        worker.ProcessSolver().solve_with_ev_fallback(primary, fallback, solver_budget_s=budget)
    )
    assert result is primary_result
    assert (attempt.primary_budget_seconds, attempt.fallback_budget_seconds) == (budget or 120, 30)
    assert attempt.fallback_reason == "worker_timeout"
    assert attempt.fallback_timeout_progress == SolveProgress(SolvePhase.FINANCIAL, True)
    assert not attempt.used


def test_successful_ev_ignores_and_stops_an_unfinished_base(monkeypatch):
    """Keep the original EV result and cancel a concurrent base without waiting for its solve budget."""
    primary = problem((work(),))
    base = problem(())
    controlled = HighsSolver().solve(primary)
    started, cancelled = Event(), []

    def solve(inputs, strategy, **limits):
        """Keep the conservative worker pending until the controlled result wins."""
        assert strategy is Strategy.COST
        if inputs is primary:
            limits["observe"](SolveProgress(SolvePhase.EV))
            assert started.wait(5)
            return controlled
        started.set()
        cancelled.append(limits["cancel"].wait(5))
        return SolveResult(Status.ERROR, None, "worker_cancelled", 0, 0, None)

    solver = worker.ProcessSolver()
    monkeypatch.setattr(solver, "_run", solve)
    monkeypatch.setattr(worker, "EV_BASE_DELAY_SECONDS", 0)
    result, attempt = asyncio.run(solver.solve_with_ev_fallback(primary, base))
    assert result is controlled
    assert attempt is None
    assert cancelled == [True]


def test_successful_ev_cancels_unused_base_validation(monkeypatch):
    """Stop only a reaped base's validation while returning the controlled result."""
    primary, base = problem((work(),)), problem(())
    controlled, alternative = HighsSolver().solve(primary), HighsSolver().solve(base)
    checking, cancelled = Event(), []

    def solve(inputs, strategy, **limits):
        """Finish the base child before allowing the primary to win."""
        assert strategy is Strategy.COST
        if inputs is primary:
            limits["observe"](SolveProgress(SolvePhase.EV))
            assert checking.wait(5)
            return controlled
        return alternative

    async def check(result):
        """Demonstrate that unused asynchronous validation can be cancelled."""
        assert result is alternative
        checking.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)

    async def verify():
        """Bound the winning primary independently of the unused check."""
        solver = worker.ProcessSolver()
        monkeypatch.setattr(solver, "_run", solve)
        monkeypatch.setattr(worker, "EV_BASE_DELAY_SECONDS", 0)
        return await asyncio.wait_for(
            solver.solve_with_ev_fallback(primary, base, check_fallback=check), 5
        )

    result, attempt = asyncio.run(verify())
    assert result is controlled
    assert attempt is None
    assert cancelled == [True]


def test_expired_base_cannot_publish_after_ev_timeout(monkeypatch):
    """Recheck measurement validity after EV times out even though the base already passed physics."""
    from datetime import timedelta

    original = snapshot()
    now = START

    def solve(inputs, strategy, **_limits):
        """Move the clock past the original measurement age on the controlled lane."""
        nonlocal now
        if inputs.ev_work:
            now += timedelta(minutes=2)
            return SolveResult(Status.NO_CANDIDATE, None, "ev_service_time_limit", 0, 0, None)
        return HighsSolver().solve(inputs)

    solver = worker.ProcessSolver()
    monkeypatch.setattr(solver, "_run", solve)
    out = asyncio.run(PlanningService(solver, clock=lambda: now).calculate(original))

    assert out.reason == "input_expired_during_solve"
    assert out.document is None
    assert out.ev_fallback_attempt.used


def test_quick_ev_proof_never_launches_the_base_worker(monkeypatch):
    """Leave no speculative process when EV proves service and leaves its phase promptly."""
    primary = problem((work(),))
    controlled = HighsSolver().solve(primary)
    calls = []

    def solve(inputs, strategy, *, observe):
        """Emit rapid progress changes as the controlled search completes."""
        assert strategy is Strategy.COST
        calls.append(inputs)
        observe(SolveProgress(SolvePhase.EV))
        observe(SolveProgress(SolvePhase.FINANCIAL))
        return controlled

    solver = worker.ProcessSolver()
    monkeypatch.setattr(solver, "_run", solve)
    assert asyncio.run(solver.solve_with_ev_fallback(primary, problem(()))) == (controlled, None)
    assert calls == [primary]


def test_late_ev_phase_still_gives_the_base_its_separate_budget(monkeypatch):
    """An eligible stop just after entering EV starts the base immediately with its full budget."""
    primary = problem((work(),))
    base = problem(())
    sequence = []

    def solve(inputs, _strategy, **options):
        """Return EV timeout as soon as the first EV phase report is sent."""
        if inputs is primary:
            options["observe"](SolveProgress(SolvePhase.RESERVE))
            options["observe"](SolveProgress(SolvePhase.EV))
            sequence.append("primary_stopped")
            return SolveResult(Status.NO_CANDIDATE, None, "ev_service_time_limit", 0, 0, None)
        assert options["timeout_s"] == 60
        assert options["solver_time_limit_s"] == 30
        sequence.append("base_started")
        return HighsSolver().solve(inputs)

    solver = worker.ProcessSolver()
    monkeypatch.setattr(solver, "_run", solve)
    result, attempt = asyncio.run(solver.solve_with_ev_fallback(primary, base))
    assert sequence == ["primary_stopped", "base_started"]
    assert result.plan is not None
    assert attempt.used


def test_new_ev_revision_revokes_a_prevalidated_base(monkeypatch):
    """A changed EV load boundary arriving before publication invalidates the original base evidence."""
    original = snapshot()

    def solve(inputs, _strategy, **_options):
        """Return a real base solution after a controlled EV timeout."""
        if inputs.ev_work:
            return SolveResult(Status.NO_CANDIDATE, None, "ev_service_time_limit", 0, 0, None)
        return HighsSolver().solve(inputs)

    async def scenario():
        """Enter the same final publication guard used by the live coordinator."""

        async def publish(_document):
            """Fail if a stale base reaches the publication port."""
            pytest.fail("A stale fallback was published")

        solver = worker.ProcessSolver()
        monkeypatch.setattr(solver, "_run", solve)
        service = PlanningService(solver, clock=lambda: START)
        outcome = await service.calculate(original)
        assert outcome.document and outcome.document["ev_control_deferred"]
        coordinator = PlanningCoordinator(service, publish)
        coordinator.latest = replace(original, ev_revision="new-ev-boundary")
        with pytest.raises(PublicationSuperseded, match="planning_work_changed"):
            await coordinator._publish_round(original, outcome, 0)

    asyncio.run(scenario())


def test_ev_worker_preserves_strategy_through_spawn():
    """Pass the solver options through the real child process and retain the controlled result."""
    solver = worker.ProcessSolver(timeout_s=30, solver_time_limit_s=20)
    result, attempt = asyncio.run(
        solver.solve_with_ev_fallback(
            problem((work(),)), problem(()), strategy=Strategy.CONSUMPTION
        )
    )
    assert result.plan is not None
    assert result.consumption_optimum_kwh is not None
    assert result.time_limit_seconds == 20
    assert attempt is None


def test_wait_notice_distinguishes_an_active_plan_from_a_blocker():
    """Keep automatic retry visible while clearly describing whether commands are available."""
    active = PlanningStatus(
        "calculating",
        None,
        None,
        ev_fallback_active=True,
        ev_fallback_reason="ev_service_time_limit",
    )
    (notice,) = planning_notifications(active, lambda _reason: None)
    assert notice.blocks == ()
    assert "plan active" in notice.text.title
    assert "next planning round" in notice.text.message
    assert "reached its time limit" in notice.text.message
    (legacy,) = planning_notifications(
        replace(active, ev_fallback_reason=None), lambda _reason: None
    )
    assert "A verified EV charging schedule was unavailable" in legacy.text.message
    blocked = PlanningStatus("failed", "ev_service_unproven", START)
    (notice,) = planning_notifications(blocked, lambda _reason: None)
    assert notice.blocks == ("planning",)
    assert "retries automatically" in notice.text.message


@pytest.mark.planner_scenario
def test_new_session_arriving_during_warm_timeout_publishes_only_fresh_commands(monkeypatch):
    """Reject the old cold fallback and deliver only the current EV session to the HA parser.

    See the session and timeout sequence in design/PLANNER-SCENARIOS.md X05.
    """
    original = _charge_snapshot_with_usable_battery()
    car = replace(original.problem.ev_work[0], session_id="replacement-session")
    revised = replace(
        original,
        snapshot_id="next-ev-snapshot",
        ev_revision="replacement-ev-revision",
        ev_evidence=_session_energy_evidence(car),
        problem=replace(original.problem, ev_work=(car,)),
    )
    entered, finish = Event(), Event()
    process = worker.ProcessSolver()
    actual_run = process._run
    events, fallback_statuses = [], []

    def dispatch(inputs, strategy, **options):
        """Force only the old primary to time out at its real worker boundary."""
        session = inputs.ev_work[0].session_id if inputs.ev_work else None
        events.append(
            (
                session,
                options.get("solver_time_limit_s", process.solver_time_limit_s),
                options.get("battery_directions", ()),
            )
        )
        if session == original.problem.ev_work[0].session_id:
            entered.set()
            assert finish.wait(10)
            return SolveResult(Status.NO_CANDIDATE, None, "ev_service_time_limit", 0, 0, None)
        result = actual_run(inputs, strategy, **options)
        if session is None:
            fallback_statuses.append(result.status)
        return result

    async def run_rounds():
        """Queue the replacement while the warm attempt is open and drain the live coordinator."""
        first = await PlanningService(worker.ProcessSolver(), clock=lambda: START).calculate(
            original
        )
        assert first.document and not first.document.get("ev_control_deferred")
        documents = []

        async def publish(document):
            documents.append(document)

        service = PlanningService(
            process, clock=lambda: START, published_plan=lambda: first.document
        )
        coordinator = PlanningCoordinator(service, publish)
        monkeypatch.setattr(process, "_run", dispatch)
        monkeypatch.setattr(worker, "EV_BASE_DELAY_SECONDS", 0)
        coordinator.submit(original)
        try:
            assert await asyncio.to_thread(entered.wait, 10)
            coordinator.submit(revised)
        finally:
            finish.set()
        await coordinator.wait()
        assert coordinator.status == "ready"
        [document] = documents
        assert document["input_snapshot_id"] == revised.snapshot_id
        assert not document.get("ev_control_deferred")
        parsed = Plan.parse(execution_document(document), "demo-1")
        sessions = {
            device.session_id
            for step in parsed.steps
            for device in step.command.devices
            if device.kind == "ev"
        }
        assert sessions == {"replacement-session"}

    asyncio.run(run_rounds())
    previous_session = original.problem.ev_work[0].session_id
    [(budget, hints)] = [
        (budget, hints) for session, budget, hints in events if session == previous_session
    ]
    assert budget == 120
    assert (0, "battery", 0) in hints
    assert all(identity == "battery" and direction == 0 for _, identity, direction in hints)
    assert (None, 30, ()) in events
    assert Status.OPTIMAL in fallback_statuses
    assert ("replacement-session", 120, ()) in events


def _charge_snapshot_with_usable_battery():
    """Give the first accepted plan a unique real discharge direction and exact EV quarters."""
    from datetime import timedelta

    from open_energy_planner.appliances.ev.model import refine

    original = snapshot()
    [battery] = original.problem.batteries
    battery = replace(
        battery, battery=replace(battery.battery, initial_kwh=0.5, discharge_limit_w=2000)
    )
    car = replace(
        original.problem.ev_work[0],
        minimum_w=0,
        maximum_w=2000,
        control="variable",
        efficiency_stages=((2000, 100),),
    )
    intervals = tuple(
        Interval(
            START + timedelta(minutes=15 * index),
            0.25,
            0.8 if index == 0 else 0.1,
            0,
            load_kwh=0.5 if index == 0 else 0.25,
        )
        for index in range(8)
    )
    problem = refine(replace(original.problem, intervals=intervals, batteries=(battery,)), (car,))
    household = tuple(LoadStep(interval.start, 0.25, interval.load_kwh) for interval in intervals)
    uncontrolled = tuple(LoadStep(interval.start, 0.25, 0.5) for interval in intervals)
    removed = tuple(LoadStep(interval.start, 0.25, 0) for interval in intervals)
    return replace(
        original,
        problem=problem,
        source="home_assistant",
        ev_evidence=_session_energy_evidence(car),
        load_components=(
            LoadComponent(None, "household", household, household),
            LoadComponent("sensor.charger", "charger", uncontrolled, removed),
        ),
    )


def _session_energy_evidence(car):
    """Bind the controlled load to the exact session that can replace the measured charger."""
    return (
        {
            "work": {
                "point_id": car.point_id,
                "vehicle_id": car.vehicle_id,
                "session_id": car.session_id,
            },
            "energy_entity": "sensor.charger",
        },
    )


@pytest.mark.parametrize("speculative", [False, True])
def test_coordinator_shutdown_stops_maximum_primary_and_any_active_base(monkeypatch, speculative):
    """Drain both actual dispatch lanes promptly; a late eligible stop cannot start a second lane."""
    primary_started, base_started = Event(), Event()
    finished = []

    def run_child(_target, inputs, timeout, options, *, on_progress, cancel):
        """Observe the maximum lane budgets while waiting for the real shutdown signal."""
        if inputs.ev_work:
            assert (timeout, options.time_limit_s) == (270, 240)
            if speculative:
                on_progress(SolveProgress(SolvePhase.EV))
            primary_started.set()
            lane = "primary"
        else:
            assert (timeout, options.time_limit_s) == (60, 30)
            base_started.set()
            lane = "base"
        deadline = monotonic() + 5
        while not cancel.is_set() and monotonic() < deadline:
            sleep(0.01)
        assert cancel.is_set()
        finished.append(lane)
        return SolveResult(Status.NO_CANDIDATE, None, "ev_service_time_limit", 0, 0, None)

    async def verify():
        """Closing during a running native round prevents publication and waits for child cleanup."""

        async def publish(_document):
            pytest.fail("A closed planning coordinator cannot publish")

        solver = worker.ProcessSolver()
        coordinator = PlanningCoordinator(PlanningService(solver, clock=lambda: START), publish)
        coordinator.submit(replace(snapshot(), solver_budget_s=240))
        assert await asyncio.to_thread(primary_started.wait, 3)
        if speculative:
            assert await asyncio.to_thread(base_started.wait, 3)
        await asyncio.wait_for(coordinator.close(), 3)
        assert sorted(finished) == (["base", "primary"] if speculative else ["primary"])
        assert not coordinator.busy and coordinator.closed
        assert coordinator.published is None

    monkeypatch.setattr(worker, "run_child", run_child)
    monkeypatch.setattr(worker, "EV_BASE_DELAY_SECONDS", 0)
    asyncio.run(verify())
