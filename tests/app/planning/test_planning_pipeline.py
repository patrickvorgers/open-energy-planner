"""Publication acceptance tests with independent economics and temporal fault injection."""

import asyncio
import logging
import threading
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from custom_components.open_energy_planner.protocol import Plan
from open_energy_planner.home_assistant.observations import SourceSpec
from open_energy_planner.installation.commands import execution_document
from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.adapters.highs import HighsSolver
from open_energy_planner.optimization.adapters.process.worker import ProcessSolver
from open_energy_planner.optimization.domain import (
    Costs,
    FinancialTolerance,
    SolveOptions,
    SolvePhase,
    SolveProgress,
    SolveResult,
    Status,
)
from open_energy_planner.planning import (
    CommandMapper,
    PlanningCoordinator,
    PlanningOutcome,
    PlanningService,
    PublicationSuperseded,
)
from open_energy_planner.runtime.diagnostics.planning_notifications import (
    PlanningStatus,
    planning_notifications,
)
from open_energy_planner.runtime.planning_lifecycle import planning_message
from open_energy_planner.synthetic import capture

NOW = datetime(2026, 10, 19, tzinfo=UTC)


class ImmediateSolver:
    """The real selected solver behind the asynchronous use-case port."""

    async def solve(self, problem):
        """Expose real HiGHS arithmetic through the asynchronous port for deterministic use-case tests."""
        return HighsSolver().solve(problem)


def service(solver=None, clock=None):
    """Build a planning use case with the explicit solver and deterministic clock fixtures."""
    return PlanningService(solver or ImmediateSolver(), clock=clock or (lambda: NOW))


def test_frozen_snapshot_has_stable_hash_and_no_mutable_collections():
    """Attempt input and exported-record mutation. Require frozen originals, stable hashes and the fixed 192-quarter horizon."""
    snapshot = capture(NOW)
    with pytest.raises(FrozenInstanceError):
        snapshot.problem.batteries[0].battery.initial_kwh = 0.5
    before = snapshot.digest
    record = snapshot.record()
    record["problem"]["batteries"][0]["battery"]["initial_kwh"] = 0.5
    assert snapshot.digest == before
    assert "financial_tolerance" not in snapshot.record()
    changed = replace(snapshot, financial_tolerance=FinancialTolerance(0.75, 1))
    assert changed.record()["financial_tolerance"] == {"absolute": 0.75, "relative_percent": 1.0}
    assert changed.digest != before
    assert changed.current_at(NOW) == snapshot.current_at(NOW) is True
    assert len(snapshot.problem.intervals) == 192
    assert sum(interval.duration_h for interval in snapshot.problem.intervals) == 48


def test_real_worker_validates_48_hour_plan_and_preserves_input_and_costs():
    """Run the real worker. Require -0.28 cost because buying 1 kWh at 0.12 then selling at 0.40 earns that spread."""

    async def scenario():
        snapshot = capture(NOW)
        outcome = await service(ProcessSolver()).calculate(snapshot)
        assert outcome.reason == "validated"
        document = outcome.document
        assert document["independent_costs"]["objective"] == pytest.approx(-0.28)
        assert document["steps"][0]["devices"]["battery"]["power_w"] == -4000
        assert document["steps"][1]["devices"]["battery"]["power_w"] == 4000
        assert document["input_snapshot_id"] == snapshot.snapshot_id
        assert document["input_sha256"] == snapshot.digest
        assert document["input_snapshot"] == snapshot.record()
        assert Plan.parse(execution_document(document), "demo-1").strategy == "minimize cost"

    asyncio.run(scenario())


@pytest.mark.planner_scenario
@pytest.mark.parametrize(
    ("strategy", "expected_cost"), [("minimize cost", -0.28), ("minimize consumption", 0)]
)
@pytest.mark.parametrize(
    ("start", "charge_at", "export_at", "local_times"),
    [
        pytest.param(
            datetime(2026, 3, 28, 23, tzinfo=UTC),
            datetime(2026, 3, 29, 0, 45, tzinfo=UTC),
            datetime(2026, 3, 29, 1, tzinfo=UTC),
            ((1, 45, 0), (3, 0, 0)),
            id="spring-gap",
        ),
        pytest.param(
            datetime(2026, 10, 24, 22, tzinfo=UTC),
            datetime(2026, 10, 25, 0, tzinfo=UTC),
            datetime(2026, 10, 25, 1, tzinfo=UTC),
            ((2, 0, 0), (2, 0, 1)),
            id="autumn-repeat",
        ),
    ],
)
def test_dst_48_hour_worker_plan_preserves_distinct_tariff_quarters(
    start, charge_at, export_at, local_times, strategy, expected_cost
):
    """Price a unique 1 kWh shift at 0.28 EUR while minimum import keeps the battery idle.

    The distinct UTC quarters and costs are specified in design/PLANNER-SCENARIOS.md X01.
    """
    reference = capture(start)
    intervals = tuple(
        replace(
            interval,
            buy_price=0.12 if interval.start == charge_at else 1,
            sell_price=0.40 if interval.start == export_at else 0,
        )
        for interval in reference.problem.intervals
    )
    snapshot = replace(
        reference, strategy=strategy, problem=replace(reference.problem, intervals=intervals)
    )
    outcome = asyncio.run(service(ProcessSolver(), clock=lambda: start).calculate(snapshot))

    assert outcome.reason == "validated"
    document = outcome.document
    assert document["independent_costs"]["cash_cost"] == pytest.approx(expected_cost, abs=1e-6)
    assert document["independent_costs"]["objective"] == pytest.approx(expected_cost, abs=1e-6)
    received = Plan.parse(execution_document(document), "demo-1")
    assert received.strategy == strategy
    assert len(received.steps) == 192
    assert received.steps[0].start == start
    assert received.steps[-1].end == start + timedelta(hours=48)

    commands = [
        (step.start, raw["devices"]["battery"]["power_w"])
        for step, raw in zip(received.steps, document["steps"], strict=True)
        if raw["devices"]["battery"]["power_w"]
    ]
    expected_commands = [(charge_at, -4000), (export_at, 4000)] if expected_cost else []
    assert commands == expected_commands
    tariff_quarters = [
        step.start for step in received.steps if step.start in (charge_at, export_at)
    ]
    in_amsterdam = [at.astimezone(ZoneInfo("Europe/Amsterdam")) for at in tariff_quarters]
    assert tuple((at.hour, at.minute, at.fold) for at in in_amsterdam) == local_times


def test_solver_generation_after_first_interval_start_is_a_valid_document():
    """Finish solving after the first step starts. Accept the document while current coverage and freshness still hold."""

    async def scenario():
        outcome = await service(clock=lambda: NOW + timedelta(seconds=2)).calculate(capture(NOW))
        assert outcome.reason == "validated"
        packet = execution_document(outcome.document)
        assert Plan.parse(packet, "demo-1").generated_at > NOW

    asyncio.run(scenario())


@pytest.mark.parametrize("expire", [False, True])
def test_command_mapping_runs_off_loop_and_expiry_is_rechecked(monkeypatch, expire):
    """Mapping borrows frozen inputs on a worker and cannot publish a document that expires during mapping."""
    original = CommandMapper.build
    clock = [NOW]
    loop_thread = threading.get_ident()

    def build(mapper, *args):
        """Advance the independent clock only after successfully constructing the original document."""
        assert threading.get_ident() != loop_thread
        document = original(mapper, *args)
        if expire:
            clock[0] += timedelta(minutes=5)
        return document

    monkeypatch.setattr(CommandMapper, "build", build)
    outcome = asyncio.run(service(clock=lambda: clock[0]).calculate(capture(NOW)))
    assert outcome.reason == ("input_expired_during_solve" if expire else "validated")
    assert (outcome.document is None) is expire


def test_terminal_side_power_applies_converter_and_cell_losses_once():
    """Apply converter/cell losses. Require -3600/2592 terminal watts and -0.11328 cost from 0.5832 AC kWh sold at 0.40."""

    async def scenario():
        snapshot = capture(NOW)
        problem = replace(
            snapshot.problem,
            batteries=(
                replace(
                    snapshot.problem.batteries[0],
                    battery=replace(
                        snapshot.problem.batteries[0].battery,
                        charge_efficiency=0.8,
                        discharge_efficiency=0.9,
                    ),
                ),
            ),
            inverters=(replace(snapshot.problem.inverters[0], efficiency=0.9),),
        )
        outcome = await service(ProcessSolver()).calculate(replace(snapshot, problem=problem))
        assert outcome.reason == "validated"
        assert outcome.document["steps"][0]["devices"]["battery"]["power_w"] == -3600
        assert outcome.document["steps"][1]["devices"]["battery"]["power_w"] == 2592
        assert outcome.document["independent_costs"]["objective"] == pytest.approx(-0.11328)

    asyncio.run(scenario())


@pytest.mark.parametrize("mutation", ["cost", "state", "no_candidate", "infeasible"])
def test_invalid_or_missing_candidates_never_reach_publication(mutation):
    """Reject invalid/missing commands, while retaining their solver outcome for optional calculation history."""

    async def scenario():
        """Keep the independent rejection checks and observe the completed round after its disposition."""

        class FaultySolver:
            """Produce invalid economics/state or an explicitly absent feasible candidate."""

            async def solve(self, problem):
                """Preserve the literal fault values instead of weakening the independent validator."""
                result = HighsSolver().solve(problem)
                if mutation == "cost":
                    return replace(
                        result,
                        plan=replace(result.plan, costs=replace(result.plan.costs, objective=-100)),
                    )
                if mutation == "state":
                    return replace(
                        result,
                        plan=replace(
                            result.plan,
                            flows=(
                                replace(
                                    result.plan.flows[0],
                                    batteries=(
                                        replace(result.plan.flows[0].batteries[0], end_kwh=0.1),
                                    ),
                                ),
                                *result.plan.flows[1:],
                            ),
                        ),
                    )
                return SolveResult(
                    Status.INFEASIBLE if mutation == "infeasible" else Status.NO_CANDIDATE,
                    None,
                    mutation,
                    0,
                    0,
                    None,
                )

        published, observed = [], []

        async def publish(document):
            """Expose any incorrectly accepted document to the independent zero-publication assertion."""
            published.append(document)

        async def record(*arguments):
            """Observe the same result that must remain available even when publication is rejected."""
            observed.append(arguments)

        coordinator = PlanningCoordinator(
            service(FaultySolver()), publish, record_calculation=record
        )
        coordinator.submit(capture(NOW))
        await coordinator.wait()
        assert coordinator.status == "failed"
        assert published == []
        assert len(observed) == 1
        assert observed[0][1].document is None and observed[0][1].result is not None
        assert observed[0][-1].reason == (
            "candidate_rejected" if mutation in {"cost", "state"} else mutation
        )

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["old", "future", "strategy"])
def test_stale_future_or_unsupported_input_is_not_solved(kind):
    """Supply stale/future measurements or unsupported strategy. Reject before invoking the solver."""

    async def scenario():
        class NeverSolver:
            async def solve(self, problem):
                raise AssertionError("Bad input reached the solver")

        snapshot = capture(NOW)
        if kind == "old":
            snapshot = replace(snapshot, measured_at=NOW - timedelta(seconds=61))
        elif kind == "future":
            snapshot = replace(snapshot, measured_at=NOW + timedelta(seconds=1))
        else:
            snapshot = replace(snapshot, strategy="unsupported strategy")
        outcome = await service(NeverSolver()).calculate(snapshot)
        assert outcome.document is None
        assert outcome.reason in ("stale_input", "unsupported_strategy")

    asyncio.run(scenario())


def test_input_expiring_during_solve_is_rejected_after_validation(monkeypatch):
    """Reject the otherwise feasible result before building commands from expired inputs."""

    def unexpected_mapping(*_args):
        """Fail if projection tries to use expired inputs."""
        pytest.fail("Expired inputs reached the command mapper")

    monkeypatch.setattr(CommandMapper, "build", unexpected_mapping)

    async def scenario():
        times = iter([NOW, NOW + timedelta(seconds=61)])
        outcome = await service(clock=lambda: next(times)).calculate(capture(NOW))
        assert outcome.document is None
        assert outcome.reason == "input_expired_during_solve"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "expired,limit,seconds,expected,action",
    [
        ("sensor", 60, 61, "Battery state of charge (sensor.example_soc)", "/setup"),
        ("report", 300, 301, "Home Assistant measurement report", "/setup"),
        ("forecast", 60, 61, "Solar production forecast", "/overview"),
        ("prices", 60, 61, "Market prices from example", "/overview"),
        ("interval", 1800, 901, "Planning interval elapsed", "/planning-performance"),
    ],
)
@pytest.mark.parametrize("stage", ["solve", "publish"])
def test_expiry_notice_retains_the_frozen_deadline(
    expired, limit, seconds, expected, action, stage, caplog
):
    """Show the exact expired input through the coordinator without activating the plan."""
    first = capture(NOW)
    measurement = SourceSpec(
        "battery.example.soc", "sensor.example_soc", "soc", True, 1, 60.0000004, None
    )
    advisory = replace(measurement, entity_id="sensor.optional", required=False)
    future_source = {
        "forecast": "Solar production forecast",
        "prices": "Market prices from example",
    }.get(expired)
    deadline = NOW + timedelta(seconds=900 if expired == "interval" else limit)
    snapshot = replace(
        first,
        source="home_assistant",
        maximum_input_age_s=limit,
        source_configuration=(measurement, advisory) if expired == "sensor" else (),
        future_valid_until=deadline if future_source else None,
        future_expiry_source=future_source,
    )
    assert "future_expiry_source" not in snapshot.record()

    async def scenario():
        """Exercise the rejection at the requested phase with the same captured snapshot."""
        instant = NOW

        def clock():
            """Expose the time advanced by the solve or publish callback."""
            return instant

        class ClockedSolver(ImmediateSolver):
            """Move time across the deadline only after a real solver result."""

            async def solve(self, problem):
                """Advance the clock after solving when testing the solve-time rejection."""
                nonlocal instant
                result = await super().solve(problem)
                if stage == "solve":
                    instant = NOW + timedelta(seconds=seconds)
                return result

        async def publish(document):
            """Advance the clock at publication and raise the candidate's expiry rejection."""
            nonlocal instant
            instant = NOW + timedelta(seconds=seconds)
            error = coordinator.publication_error(document, instant, snapshot)
            assert error is not None
            raise error

        coordinator = PlanningCoordinator(service(ClockedSolver(), clock), publish, clock=clock)
        coordinator.submit(snapshot)
        await coordinator.wait()
        assert coordinator.published is None
        assert coordinator.reason == (
            "input_expired_during_solve" if stage == "solve" else "publication_inputs_expired"
        )
        state = PlanningStatus(
            coordinator.status,
            coordinator.reason,
            coordinator.blocked_since,
            block_text=coordinator.block_text,
            interval_misses=coordinator.interval_misses,
        )
        if expired == "interval":
            assert state.interval_misses == 1
            assert planning_notifications(state, lambda _reason: None) == ()
            assert planning_message(coordinator, None, None)[0] == "waiting"
            assert coordinator.estimate_round_duration(snapshot, instant) == timedelta(
                seconds=seconds
            )
            instant = NOW
            coordinator.submit(snapshot)
            await coordinator.wait()
            assert coordinator.interval_misses == 2
            assert planning_message(coordinator, None, None)[:2] == (
                "retry",
                "Planning interval elapsed",
            )
            assert (
                planning_message(coordinator, {"plan_id": "current"}, "current")[0] == "confirmed"
            )
            assert coordinator.estimate_round_duration(
                snapshot, instant + timedelta(minutes=30)
            ) == timedelta(0)
            state = replace(state, interval_misses=coordinator.interval_misses)
            assert (
                planning_notifications(replace(state, has_active_plan=True), lambda _reason: None)
                == ()
            )
        if expired in {"forecast", "prices"}:
            active = replace(state, has_active_plan=True)
            assert (
                planning_notifications(
                    active, lambda _reason: None, now=state.blocked_since + timedelta(minutes=9)
                )
                == ()
            )
            assert planning_notifications(
                active, lambda _reason: None, now=state.blocked_since + timedelta(minutes=10)
            )
        (notice,) = planning_notifications(state, lambda _reason: None)
        assert expected in notice.text.title + notice.text.message
        assert "sensor.optional" not in notice.text.message
        assert notice.text.action_path == action
        assert notice.document("planning")["expired_at"] == deadline.isoformat()
        assert "Planning retries automatically" in notice.text.message
        if expired == "interval":
            assert "using a later interval" in notice.text.message
            assert "while this condition remains" not in notice.text.message

    with caplog.at_level(logging.INFO, logger="open_energy_planner.planning"):
        asyncio.run(scenario())
    assert "Planning blocked:" in caplog.text
    diagnostic = (
        "A planning interval ended before publication. Planning retries automatically."
        if expired == "interval"
        else "A planning deadline elapsed. See Notifications for details."
    )
    assert diagnostic in caplog.text
    assert "sensor.example_soc" not in caplog.text


def test_fractional_command_is_rejected_instead_of_silently_rounded(caplog):
    """Use capacity requiring fractional watts. Reject projection because rounding would change the validated physical plan."""

    async def scenario():
        snapshot = capture(NOW)
        snapshot = replace(
            snapshot,
            problem=replace(
                snapshot.problem,
                batteries=(
                    replace(
                        snapshot.problem.batteries[0],
                        battery=replace(
                            snapshot.problem.batteries[0].battery, capacity_kwh=0.123456
                        ),
                    ),
                ),
            ),
        )

        class FractionalSolver:
            """Inject a fractional terminal quantity that no current command may publish."""

            async def solve(self, problem):
                """Keep the independently specified fractional candidate distinct from solver quantization."""
                result = HighsSolver().solve(problem)
                candidate_flows = []
                for interval_index, interval_flow in enumerate(result.plan.flows):
                    charge_kwh = 0.123456 if interval_index == 0 else 0
                    discharge_kwh = 0.123456 if interval_index == 1 else 0
                    end_kwh = 0.123456 if interval_index == 0 else 0
                    candidate_flows.append(
                        replace(
                            interval_flow,
                            grid_import=charge_kwh,
                            grid_export=discharge_kwh,
                            batteries=(
                                replace(
                                    interval_flow.batteries[0],
                                    charge_kwh=charge_kwh,
                                    discharge_kwh=discharge_kwh,
                                    end_kwh=end_kwh,
                                ),
                            ),
                            inverters=(
                                replace(
                                    interval_flow.inverters[0],
                                    import_kwh=charge_kwh,
                                    export_kwh=discharge_kwh,
                                ),
                            ),
                        )
                    )
                # .123456 kWh bought at .12 and sold at .40 has -.03456768 cash cost.
                costs = Costs(0.01481472, 0.0493824, 0, 0, -0.03456768, 0, -0.03456768)
                candidate = replace(result.plan, flows=tuple(candidate_flows), costs=costs)
                with pytest.raises(ValueError, match="Whole-watt command"):
                    validate(problem, candidate)
                return replace(result, plan=candidate)

        outcome = await service(FractionalSolver()).calculate(snapshot)
        assert outcome.document is None
        assert outcome.reason == "candidate_rejected"

    with caplog.at_level(logging.WARNING, logger="open_energy_planner.planning"):
        asyncio.run(scenario())
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "Whole-watt command" in warnings[0].message
    assert warnings[0].exc_info is None


def test_unknown_solver_validation_error_never_exposes_private_values(caplog):
    """A native or custom solver ValueError is not automatically a safe validation explanation."""

    class FailedSolver:
        """Represent a solver failure containing an otherwise private input or connection value."""

        async def solve(self, _problem):
            """Keep the private payload out of both the warning and diagnostic stack."""
            raise ValueError("postgresql://user:SECRET@private.invalid/?token=PRIVATE_TOKEN")

    with caplog.at_level(logging.DEBUG, logger="open_energy_planner.planning"):
        outcome = asyncio.run(service(FailedSolver()).calculate(capture(NOW)))
    assert outcome.document is None and outcome.reason == "candidate_rejected"
    assert "unrecognized candidate data" in caplog.text
    assert "ValueError" in caplog.text and "solve" in caplog.text
    assert "SECRET" not in caplog.text and "PRIVATE_TOKEN" not in caplog.text
    assert "private.invalid" not in caplog.text


def test_new_inputs_are_coalesced_and_infeasible_old_dispatch_cannot_be_published():
    """New SoC makes the original full-charge plan exceed capacity. Publish only the latest independently validated result."""

    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()
        calls, published = [], []

        class DelayedSolver:
            async def solve(self, problem):
                calls.append(problem.batteries[0].battery.initial_kwh)
                started.set()
                await release.wait()
                return HighsSolver().solve(problem)

        async def publish(document):
            published.append(document)

        coordinator = PlanningCoordinator(service(DelayedSolver()), publish)
        first = capture(NOW, 0)
        coordinator.submit(first)
        await started.wait()
        coordinator.submit(capture(NOW, 0.25))
        latest = capture(NOW, 0.5)
        coordinator.submit(latest)
        release.set()
        await coordinator.wait()
        assert calls == [0, 0.5]
        assert len(published) == 1
        assert published[0]["input_snapshot_id"] == latest.snapshot_id
        assert first.problem.batteries[0].battery.initial_kwh == 0
        assert published[0]["steps"][0]["devices"]["battery"]["power_w"] == -2000

    asyncio.run(scenario())


@pytest.mark.parametrize("stage", ["calculate", "publish"])
def test_invalidated_input_reason_survives_a_failing_calculation_or_publication(stage):
    """Invalidate input before an injected failure completes. Retain the actionable not-ready reason rather than generic failure."""

    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()

        async def fail_after_invalidation():
            started.set()
            await release.wait()
            raise OSError("Interrupted stale planning round")

        class FailingService:
            async def calculate(self, snapshot):
                await fail_after_invalidation()

        async def publish(document):
            await fail_after_invalidation()

        coordinator = PlanningCoordinator(
            FailingService() if stage == "calculate" else service(), publish
        )
        coordinator.submit(capture(NOW))
        await started.wait()
        coordinator.invalidate("required_measurement_unavailable")
        release.set()
        await coordinator.wait()
        assert coordinator.latest is None
        assert (coordinator.status, coordinator.reason) == (
            "not_ready",
            "required_measurement_unavailable",
        )

    asyncio.run(scenario())


@pytest.mark.parametrize("replacement", ["new_snapshot", "invalidated", "expired"])
def test_publication_supersession_preserves_latest_inputs_and_readiness(replacement, caplog):
    """Reject a stale publication normally. Process newer input or preserve an explicit not-ready reason."""

    async def scenario():
        """Inject supersession inside publication, after the coordinator's generation check."""
        published, attempted = [], []
        latest = capture(NOW, 0.5)

        async def publish(document):
            """Supersede the first candidate and accept only a subsequently calculated generation."""
            attempted.append(document)
            if len(attempted) == 1:
                if replacement == "new_snapshot":
                    coordinator.submit(latest)
                elif replacement == "invalidated":
                    coordinator.invalidate("required_measurement_unavailable")
                raise PublicationSuperseded
            published.append(document)

        coordinator = PlanningCoordinator(service(), publish)
        coordinator.submit(capture(NOW))
        await coordinator.wait()
        if replacement == "new_snapshot":
            assert len(attempted) == 2
            assert [item["input_snapshot_id"] for item in published] == [latest.snapshot_id]
            assert (coordinator.status, coordinator.reason) == ("ready", "validated")
        else:
            assert len(attempted) == 1 and not published
            assert coordinator.latest is None
            assert (coordinator.status, coordinator.reason) == (
                "not_ready",
                "required_measurement_unavailable"
                if replacement == "invalidated"
                else "publication_inputs_expired",
            )

    with caplog.at_level(logging.INFO, logger="open_energy_planner.planning"):
        asyncio.run(scenario())
    discards = [
        record for record in caplog.records if "Plan discarded before publication" in record.message
    ]
    assert len(discards) == 1
    if replacement == "new_snapshot":
        assert "Rechecking the latest inputs." in discards[0].message
        assert "Waiting" not in discards[0].message
    else:
        assert "Waiting for the next valid input refresh." in discards[0].message
        assert "Rechecking" not in discards[0].message
    assert all(
        record.levelno == logging.INFO and record.exc_info is None for record in caplog.records
    )


def test_current_publication_failure_remains_a_planning_error(caplog):
    """Fail persistence for the current valid generation. Report planning_error because no newer invalidation supersedes it."""

    async def scenario():
        async def publish(document):
            raise OSError("Persistence unavailable")

        coordinator = PlanningCoordinator(service(), publish)
        coordinator.submit(capture(NOW))
        await coordinator.wait()
        assert (coordinator.status, coordinator.reason) == ("failed", "planning_error")

    asyncio.run(scenario())
    failures = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert len(failures) == 1
    assert failures[0].exc_info[0] is OSError
    assert not any("Plan published" in message for message in caplog.messages)


@pytest.mark.parametrize(
    ("blocker", "safe_category"),
    [
        ("required_measurement_unavailable", "Required measurements are unavailable"),
        ("battery_calibration_unreadable", "Battery calibration progress is unavailable"),
    ],
)
def test_publication_success_is_logged_only_after_acknowledgement(caplog, blocker, safe_category):
    """Retain the blocker and publish available status only after persistence acknowledges the plan."""
    from open_energy_planner.activities.events import Health
    from open_energy_planner.notifications.model import NoticeText

    async def scenario():
        """Exercise real solving while delaying only the publication acknowledgement."""
        entered, accepted = asyncio.Event(), asyncio.Event()
        availability = []
        notice = NoticeText(
            "Private provider title",
            "Private provider message",
            "Private provider action",
            "/setup",
        )
        explanations = iter((notice, None))

        async def publish(document):
            """Keep the complete validated document pending until persistence accepts it."""
            assert document["steps"]
            entered.set()
            await accepted.wait()

        coordinator = PlanningCoordinator(
            service(), publish, clock=lambda: NOW, explain=lambda reason: next(explanations)
        )
        coordinator.events = SimpleNamespace(
            start=AsyncMock(return_value=None),
            availability=lambda *event: availability.append(event),
        )
        coordinator.invalidate(blocker)
        coordinator.invalidate(blocker)
        unavailable = ("planning", Health.UNAVAILABLE, safe_category)
        assert availability == [unavailable, unavailable]
        coordinator.submit(capture(NOW))
        await asyncio.wait_for(entered.wait(), 5)
        try:
            assert coordinator.published is None
            assert coordinator.status == "calculating"
            assert coordinator.blocked_since == NOW
            assert coordinator.block_reason == blocker
            assert coordinator.block_text == notice
            assert availability == [unavailable, unavailable]
            assert not any("Plan published" in message for message in caplog.messages)
        finally:
            accepted.set()
            await coordinator.wait()
        assert coordinator.status == "ready"
        assert coordinator.blocked_since is None
        assert coordinator.block_reason is None
        assert coordinator.block_text is None
        assert availability == [
            unavailable,
            unavailable,
            ("planning", Health.AVAILABLE, "A validated plan is available."),
        ]
        messages = [message for message in caplog.messages if "Plan published" in message]
        assert "Private provider" not in caplog.text
        assert len(messages) == 1
        assert "Validated forecast intervals: 192" in messages[0]

    with caplog.at_level(logging.INFO, logger="open_energy_planner.planning"):
        asyncio.run(scenario())


def test_native_worker_deadline_does_not_prevent_a_later_successful_worker():
    """Time out one child process. Require a later independent worker to solve successfully."""

    async def scenario():
        snapshot = capture(NOW)
        stopped = await ProcessSolver(timeout_s=0.001).solve(snapshot.problem)
        assert stopped.plan is None and stopped.stop_reason == "worker_timeout"
        result = await ProcessSolver().solve(snapshot.problem)
        assert result.status == Status.OPTIMAL

    asyncio.run(scenario())


def pause_at_solver_phase(payload, sender, options):
    """Use a real native solve in a spawned child, paused just after its requested phase report."""
    from time import sleep

    from open_energy_planner.optimization.adapters.process.candidate_mailbox import CandidateMailbox

    problem, pause_at = payload

    with CandidateMailbox(sender) as mailbox:

        def report(progress):
            """Forward real evidence and let the parent deadline interrupt the selected phase."""
            mailbox.send(progress)
            if progress.phase == pause_at:
                if pause_at == SolvePhase.RESULT_ASSEMBLY:
                    mailbox.send(SolveProgress(SolvePhase.RESULT_RETURN))
                sleep(30)

        solver = HighsSolver(observe_progress=report, checkpoint_candidate=mailbox.offer)
        mailbox.send(solver.solve(problem, options))


@pytest.mark.parametrize(
    ("pause_at", "last_phase", "candidate_seen"),
    [(SolvePhase.RESERVE, "reserve", False), (SolvePhase.RESULT_ASSEMBLY, "result_return", True)],
)
def test_worker_deadline_retains_only_a_completed_financial_candidate(
    monkeypatch, pause_at, last_phase, candidate_seen
):
    """Differentiate a stall before financial search from a worker with an observed native candidate."""
    from open_energy_planner.optimization.adapters.process import worker
    from tests.app.installation.test_reserve_recovery import problem

    monkeypatch.setattr(worker, "solve_in_child", pause_at_solver_phase)
    stopped = asyncio.run(ProcessSolver(timeout_s=6).solve((problem(), pause_at)))
    if candidate_seen:
        from open_energy_planner.installation.validation import validate

        assert stopped.status == Status.FEASIBLE
        assert stopped.stop_reason == "time_limit"
        assert stopped.plan is not None
        validate(problem(), stopped.plan)
        assert stopped.solve_seconds >= 5
        assert stopped.progress[-1].elapsed_seconds < stopped.solve_seconds
    else:
        assert stopped.stop_reason == "worker_timeout"
        assert stopped.plan is None
    assert stopped.timeout_progress.phase == last_phase
    assert stopped.timeout_progress.financial_candidate_seen is candidate_seen
    if pause_at == SolvePhase.RESERVE:
        assert stopped.reserve_proof is None
    else:
        assert stopped.reserve_proof.status == "proved"
        assert stopped.reserve_proof.native_proved == 2


def test_worker_returns_final_result_without_progress_observer():
    """Drain phase reports even when the caller only wants the solver result."""
    from open_energy_planner.optimization.adapters.process.worker import run_child, solve_in_child

    result = run_child(solve_in_child, capture(NOW).problem, 15, SolveOptions(10))
    assert result.status == Status.OPTIMAL
    assert result.plan is not None


def test_progress_message_preserves_the_original_worker_deadline(monkeypatch):
    """Progress consumes the original parent budget rather than starting another timeout."""
    from unittest.mock import Mock

    from open_energy_planner.optimization.adapters.process import worker

    clock = iter((0.0, 0.25, 0.75, 1.01))
    monkeypatch.setattr(worker, "monotonic", lambda: next(clock))
    receiver = Mock()
    receiver.poll.side_effect = (True, False)
    receiver.recv.return_value = SolveProgress(SolvePhase.EV)
    observed = []

    with pytest.raises(TimeoutError, match="worker_timeout"):
        worker._receive_child_result(receiver, 1, None, observed.append)

    assert [call.args for call in receiver.poll.call_args_list] == [(0.75,), (0.25,)]
    assert observed == [SolveProgress(SolvePhase.EV)]


def test_closing_during_publication_preserves_the_confirmed_attempt_without_setting_ready():
    """Audit an acknowledged plan after close without reporting a new ready generation."""

    async def scenario():
        """Close while the repository callback is waiting to acknowledge the original candidate."""
        entered, accept = asyncio.Event(), asyncio.Event()
        acknowledged = []
        audit = AsyncMock()

        async def publish(document):
            """Delay acknowledgement of the candidate until the coordinator is closing."""
            entered.set()
            await accept.wait()
            acknowledged.append(document)

        coordinator = PlanningCoordinator(
            service(), publish, clock=lambda: NOW, record_calculation=audit
        )
        snapshot = capture(NOW)
        coordinator.submit(snapshot)
        await asyncio.wait_for(entered.wait(), 2)
        closing = asyncio.create_task(coordinator.close())
        await asyncio.sleep(0)
        assert coordinator.closed
        accept.set()
        await closing
        assert coordinator.published == (snapshot, acknowledged[0])
        assert coordinator.status == "calculating"
        audit.assert_awaited_once()
        assert audit.await_args.args[0] is snapshot
        assert audit.await_args.args[-1].reason == "published"

    asyncio.run(scenario())


@pytest.mark.parametrize("cancelled", [False, True])
def test_round_finishes_activity_before_audit_on_close_and_cancellation(cancelled):
    """Closing records only the result. Cancellation propagates and records an interrupted activity first."""

    async def scenario():
        """Keep calculation pending until the coordinator is closing, then release or cancel it."""
        from open_energy_planner.activities.events import Outcome

        entered, release = asyncio.Event(), asyncio.Event()
        snapshot = capture(NOW)
        trace = []
        outcome = PlanningOutcome(None, "not_ready", None)
        publish = AsyncMock()

        async def calculate(candidate):
            """Return one completed attempt after graceful close, or let task cancellation propagate."""
            assert candidate is snapshot
            entered.set()
            await release.wait()
            return outcome

        async def finish(activity, state, message, *, usable, context):
            """Record the activity disposition before optional history starts."""
            trace.append(("activity", activity, state, message, usable, context))

        async def record(snapshot, outcome, timing):
            """Record the exact attempted snapshot, result, timestamps and reason."""
            trace.append(
                ("audit", snapshot, outcome, timing.started, timing.finished, timing.reason)
            )

        coordinator = PlanningCoordinator(
            SimpleNamespace(calculate=calculate),
            publish,
            clock=lambda: NOW,
            record_calculation=record,
        )
        coordinator.events = SimpleNamespace(start=AsyncMock(return_value="attempt"), finish=finish)
        coordinator.submit(snapshot)
        await asyncio.wait_for(entered.wait(), 2)
        closing = asyncio.create_task(coordinator.close())
        await asyncio.sleep(0)
        assert coordinator.closed
        if cancelled:
            coordinator.task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await closing
        else:
            release.set()
            await closing
        assert coordinator.published is None
        publish.assert_not_awaited()
        assert trace == [
            (
                "activity",
                "attempt",
                Outcome.INTERRUPTED if cancelled else Outcome.CANCELLED,
                "No plan was activated. Existing commands retain their original validity.",
                False,
                None,
            ),
            (
                "audit",
                snapshot,
                None if cancelled else outcome,
                NOW,
                NOW,
                "interrupted" if cancelled else "not_ready",
            ),
        ]

    asyncio.run(scenario())


def test_stale_round_rechecks_latest_after_audit_changes_the_pending_snapshot():
    """A stale no-plan outcome skips its status update, then rechecks work queued by the audit."""

    async def scenario():
        """Replace the selected input during calculation and reselect it from the first audit."""
        original = capture(NOW)
        replacement = replace(original, snapshot_id="new-input")
        attempts, audited = [], []
        publish = AsyncMock()

        async def calculate(snapshot):
            """Make the first attempt stale before returning the same ordinary no-plan outcome."""
            attempts.append(snapshot)
            if len(attempts) == 1:
                coordinator.submit(replacement)
            return PlanningOutcome(None, "no_usable_plan", None)

        async def record(snapshot, _outcome, timing):
            """Reselect the original while the stale attempt's history callback still owns the round."""
            audited.append((snapshot, timing.reason))
            if len(audited) == 1:
                coordinator.submit(original)

        coordinator = PlanningCoordinator(
            SimpleNamespace(calculate=calculate),
            publish,
            clock=lambda: NOW,
            record_calculation=record,
        )
        coordinator.submit(original)
        await coordinator.wait()
        assert attempts == [original, original]
        assert audited == [(original, "no_usable_plan"), (original, "no_usable_plan")]
        assert (coordinator.status, coordinator.reason) == ("failed", "no_usable_plan")
        publish.assert_not_awaited()

    asyncio.run(scenario())


def test_default_worker_passes_two_minute_budget_with_process_overhead(monkeypatch):
    """Forward 120 solver seconds under a 150-second process bound without waiting for either limit."""
    from open_energy_planner.optimization.adapters.process import worker

    expected_result = SolveResult(Status.NO_CANDIDATE, None, "time_limit", 0, 120, None)

    def bounded_child(target, problem, timeout_s, options, *, on_progress, cancel):
        """Inspect the actual child invocation at the production process boundary."""
        assert target is worker.solve_in_child
        assert timeout_s == 150
        assert options.time_limit_s == 120
        assert callable(on_progress)
        assert not cancel.is_set()
        return expected_result

    monkeypatch.setattr(worker, "run_child", bounded_child)
    assert asyncio.run(ProcessSolver().solve(capture(NOW).problem)) is expected_result


def test_worker_models_whole_watts_without_exceeding_fractional_capacity():
    """Use fractional capacity. Require integer dispatch of 493 W and -0.03451 cost because 0.12325 kWh captures a 0.28 spread."""

    async def scenario():
        snapshot = capture(NOW)
        snapshot = replace(
            snapshot,
            problem=replace(
                snapshot.problem,
                batteries=(
                    replace(
                        snapshot.problem.batteries[0],
                        battery=replace(
                            snapshot.problem.batteries[0].battery, capacity_kwh=0.123456
                        ),
                    ),
                ),
            ),
        )
        outcome = await service(ProcessSolver()).calculate(snapshot)
        assert outcome.reason == "validated"
        assert outcome.document["steps"][0]["devices"]["battery"]["power_w"] == -493
        assert outcome.document["steps"][1]["devices"]["battery"]["power_w"] == 493
        assert outcome.document["independent_costs"]["objective"] == pytest.approx(-0.03451)

    asyncio.run(scenario())


@pytest.mark.parametrize("index", [0, 1, 2])
def test_production_worker_retains_known_cost_negative_price_and_terminal_cases(index):
    """Run independent core cases through the spawned worker. Preserve spread, paid-charge and final-stock economics."""
    from open_energy_planner.installation.validation import validate
    from tests.app.solver_regression.cases import CORE

    async def scenario():
        case = CORE[index]
        result = await ProcessSolver().solve(case.problem)
        assert result.status == Status.OPTIMAL
        costs = validate(case.problem, result.plan)
        assert costs.cash_cost == pytest.approx(float(case.cash))
        assert costs.terminal_value == pytest.approx(float(case.terminal))
        assert costs.objective == pytest.approx(float(case.objective))

    asyncio.run(scenario())


def test_shutdown_signal_reaps_a_real_maximum_budget_native_child(monkeypatch):
    """Cancel a truly spawned child paused in reserve search without waiting for its parent deadline."""
    from threading import Event

    from open_energy_planner.optimization.adapters.process import worker

    async def verify():
        """Observe an active child and confirm the coordinated stop returns promptly without a plan."""
        reached = Event()

        def observe(progress):
            if progress.phase is SolvePhase.RESERVE:
                reached.set()

        solver = ProcessSolver(timeout_s=270, solver_time_limit_s=240)
        running = asyncio.create_task(
            asyncio.to_thread(
                solver._run,
                (capture(NOW).problem, SolvePhase.RESERVE),
                observe=observe,
            )
        )
        assert await asyncio.to_thread(reached.wait, 10)
        solver.request_stop()
        outcome = await asyncio.wait_for(running, 5)
        assert outcome.plan is None and outcome.status is Status.ERROR

    monkeypatch.setattr(worker, "solve_in_child", pause_at_solver_phase)
    asyncio.run(verify())
