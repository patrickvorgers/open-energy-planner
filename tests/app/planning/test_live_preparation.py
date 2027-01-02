"""Prove worker ownership, cancellation draining and freshness at live snapshot installation."""

import asyncio
import threading
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from open_energy_planner.home_assistant.observation_wire import (
    configuration_document,
    parse_configuration,
    parse_report,
)
from open_energy_planner.home_assistant.observations import MAX_OBSERVATION_AGE_SECONDS
from open_energy_planner.installation.model import slice_interval
from open_energy_planner.live_inputs import LiveInputs
from tests.ha_contract.support.observations import NOW, configuration, report_body
from tests.ha_contract.test_observation_inputs import basis


@pytest.mark.parametrize(
    "expire,close,commit_on_cancel,outcome",
    [
        (False, False, True, "installed"),
        (True, False, True, "expired"),
        (False, True, True, "skipped"),
        (True, True, True, "skipped"),
        (False, False, False, "skipped"),
        (True, False, False, "skipped"),
        (False, True, False, "skipped"),
        (True, True, False, "skipped"),
    ],
)
def test_preparation_keeps_loop_free_and_drains_repeated_cancellation_before_unlock(
    expire, close, commit_on_cancel, outcome
):
    """A cancelled worker retains its state lock and only installs still-fresh input on the loop."""

    async def scenario():
        """Gate preparation with real thread events and independently advance the input clock."""
        entered, release = threading.Event(), threading.Event()
        loop_thread, installed, invalidate = threading.get_ident(), [], Mock()
        clock = [NOW]
        price_versions = ["prices-before"]

        def current_basis(*_args, **_kwargs):
            """Capture one coherent price view on the loop that owns cache publication."""
            assert threading.get_ident() == loop_thread
            return replace(basis(), price_version=price_versions[0])

        def submit(snapshot):
            """Coordinator submission must never execute on the preparation thread."""
            assert threading.get_ident() == loop_thread
            assert not planner.closed
            installed.append(snapshot)

        planner = SimpleNamespace(
            submit=submit,
            invalidate=invalidate,
            closed=False,
            busy=False,
        )
        repository = SimpleNamespace(invalidate_plan=lambda: None)
        live = LiveInputs(
            planner,
            repository,
            SimpleNamespace(current=current_basis),
            clock=lambda: clock[0],
        )
        live.configuration = configuration()
        live.report = parse_report(report_body(), live.configuration, NOW)

        def prepare(snapshot, _now):
            """Simulate expensive device work without blocking the event loop."""
            assert threading.get_ident() != loop_thread
            entered.set()
            assert release.wait(3)
            return snapshot

        live.prepare_snapshot = prepare
        lock = asyncio.Lock()

        async def refresh():
            """Keep application ownership until the preparation worker has stopped."""
            async with lock:
                await live.refresh_async(commit_on_cancel=commit_on_cancel)

        task = asyncio.create_task(refresh())
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            assert lock.locked()
            assert not task.done()
            price_versions[0] = "prices-after"
            if expire:
                clock[0] += timedelta(hours=2)
            planner.closed = close
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not lock.locked()
        assert bool(installed) is (outcome == "installed")
        if installed:
            assert installed[0].price_version == "prices-before"
        assert (live.current_snapshot is None) is (outcome != "installed")
        if outcome == "expired":
            notice = invalidate.call_args.kwargs["block_text"]
            invalidate.assert_called_once_with("report_expired", block_text=notice)
            assert notice.expired_at == NOW + timedelta(seconds=MAX_OBSERVATION_AGE_SECONDS)
        else:
            invalidate.assert_not_called()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "seconds,force,busy,recovered,admitted",
    [
        (59, False, False, False, True),
        (60, False, False, False, False),
        (60, True, False, False, True),
        (59, True, True, False, False),
        (60, False, False, True, True),
    ],
)
def test_prepared_ev_session_respects_submission_window_and_authority_order(
    seconds, force, busy, recovered, admitted
):
    """A prepared session is latched while late or busy and recorded only after coordinator submission."""
    config = configuration()
    clock = [NOW]
    events = Mock()
    events.execution_deviated.return_value = False
    events.unsubmitted_sessions.return_value = {}
    planner = SimpleNamespace(
        submit=events.submit,
        invalidate=Mock(),
        mark_measurements_recovered=Mock(),
        closed=False,
        busy=False,
        published=None,
        active=None,
        reason=None,
    )
    ev = SimpleNamespace(
        issue=None,
        execution_deviated=events.execution_deviated,
        unsubmitted_sessions=events.unsubmitted_sessions,
        record_submitted_sessions=events.record_submitted_sessions,
        accept_execution_deviations=events.accept_execution_deviations,
    )

    def current_basis(*_args, **_kwargs):
        """Keep forecast versions stable so only the EV session schedules the next round."""
        return basis(config)

    live = LiveInputs(
        planner, Mock(), SimpleNamespace(current=current_basis), clock=lambda: clock[0], ev=ev
    )
    live.configuration = config
    live.receive(parse_report(report_body(now=NOW), config, NOW))
    previous = live.current_snapshot
    events.reset_mock()

    boundary = NOW + timedelta(minutes=5)
    clock[0] = boundary + timedelta(seconds=seconds)
    if recovered:
        live.invalidate("report_expired")
    live.report = parse_report(report_body(now=clock[0]), config, clock[0])
    planner.active = previous
    planner.reason = "stale_input"
    published = {"plan_id": "previous"}
    planner.published = (previous, published)
    planner.busy = busy
    sessions = {"session": "synthetic-ev"}
    events.unsubmitted_sessions.return_value = sessions

    def submit(snapshot):
        """Observe coordinator state at the actual promotion point."""
        assert live.current_snapshot is snapshot
        assert live.last_submission == clock[0]
        assert not live.replan_requested

    events.submit.side_effect = submit
    asyncio.run(live.refresh_async(force=force, boundary=boundary))

    snapshot = live.current_snapshot
    assert snapshot.measured_at == clock[0]
    assert previous.measured_at == NOW
    assert events.mock_calls == _ev_submission_calls(
        previous, snapshot, published, sessions, admitted
    )
    assert planner.mark_measurements_recovered.call_count == int(recovered)
    assert live.replan_requested is (not admitted)
    assert live.last_submission == (clock[0] if admitted else NOW)


def _ev_submission_calls(previous, snapshot, published, sessions, admitted):
    """Describe the EV inspection and command authority order observed by the coordinator."""
    calls = [
        call.execution_deviated(published, snapshot.measured_at),
        call.unsubmitted_sessions(snapshot.problem, previous.snapshot_id),
    ]
    if admitted:
        calls.extend(
            [
                call.submit(snapshot),
                call.record_submitted_sessions(
                    sessions, snapshot.snapshot_id, previous.snapshot_id
                ),
                call.accept_execution_deviations(snapshot.measured_at),
            ]
        )
    return calls


@pytest.mark.parametrize("estimate_seconds", [30, 75])
def test_scheduled_round_rechecks_fresh_inputs_after_a_short_interval(estimate_seconds):
    """A short physical step can defer the solver without waiting until the next five-minute tick."""
    config = configuration()
    boundary = NOW + timedelta(minutes=5)
    short_end = boundary + timedelta(seconds=60)
    instant = boundary
    submitted = []
    planner = SimpleNamespace(
        busy=False,
        closed=False,
        reason=None,
        submit=submitted.append,
    )
    live = LiveInputs(
        planner,
        Mock(),
        SimpleNamespace(current=lambda *_a, **_kw: basis(config)),
        clock=lambda: instant,
    )
    live.configuration = config
    live.last_submission = NOW
    live.replan_requested = True

    def send(soc):
        live.report = parse_report(report_body(now=instant, soc=soc), config, instant)

    def simulate_split(snapshot, now):
        """Keep the original quarter energy while giving it an interior device boundary."""
        if now >= short_end:
            return snapshot
        first, *rest = snapshot.problem.intervals
        first_end = first.start + timedelta(hours=first.duration_h)
        steps = (
            slice_interval(first, first.start, short_end),
            slice_interval(first, short_end, first_end),
            *rest,
        )
        return replace(snapshot, problem=replace(snapshot.problem, intervals=steps))

    async def advance(seconds):
        nonlocal instant
        assert seconds == 60
        assert not submitted
        instant += timedelta(seconds=seconds)
        send(25)

    live.prepare_snapshot = simulate_split
    live.estimate_round_duration = lambda _snapshot, _now: timedelta(seconds=estimate_seconds)
    send(75)
    initial_version = live.report.version
    asyncio.run(live._run_scheduled_refresh(asyncio.Lock(), boundary, advance))

    (snapshot,) = submitted
    assert (snapshot.measurement_version != initial_version) is (estimate_seconds == 75)
    assert snapshot.measurement_version == live.report.version
    assert snapshot.measured_at == snapshot.problem.intervals[0].start == instant
    assert not live.replan_requested


def test_prepared_forecasts_expire_before_submission_while_measurements_remain_fresh():
    """An expired forecast withdraws the offer without revoking accepted physical authority."""
    config = configuration()
    clock = [NOW]
    valid_until = NOW + timedelta(seconds=1)
    events = Mock()
    planner = SimpleNamespace(
        submit=events.submit, invalidate=events.invalidate, closed=False, busy=False
    )

    def current_basis(*_args, **_kwargs):
        """Capture a forecast that is valid at preparation start and expires during the work."""
        return replace(basis(config), valid_until=valid_until)

    live = LiveInputs(
        planner, events, SimpleNamespace(current=current_basis), clock=lambda: clock[0]
    )
    live.configuration = config
    live.report = parse_report(report_body(now=NOW), config, NOW)
    live.command_authority_changed = events.command_authority_changed
    live.last_submission = NOW - timedelta(minutes=5)

    def prepare(snapshot, _now):
        """Advance the test clock to the deadline after the original snapshot has been captured."""
        clock[0] = valid_until
        return snapshot

    live.prepare_snapshot = prepare
    asyncio.run(live.refresh_async(force=True))

    assert live.current_snapshot is None
    assert live.replan_requested
    assert live.last_submission == NOW - timedelta(minutes=5)
    notice = events.invalidate.call_args.kwargs["block_text"]
    assert notice.expired_at == valid_until
    assert events.mock_calls == [
        call.invalidate("forecast_or_prices_invalid", block_text=notice),
        call.command_authority_changed(),
    ]


def test_override_transitions_withdraw_commands_and_request_a_new_round():
    """Only transitions in effective authority trigger an immediate calculation."""
    document = configuration_document(configuration())
    role = {
        "key": "battery.battery.skip",
        "entity_id": "input_boolean.skip_limits",
    }
    document["bindings"].append({**role, "quantity": "binary", "required": False})
    config = parse_configuration(document, revision="override-test")
    clock = [NOW]
    planner = Mock(busy=False, published=None, active=None, reason=None)
    repository = Mock()
    live = LiveInputs(
        planner,
        repository,
        SimpleNamespace(current=lambda *_, **kw: basis(config)),
        clock=lambda: clock[0],
    )
    live.configuration = config

    for seconds, value, boundary, planning_calls in (
        (0, 0, 0, 1),
        (1, 1, 1, 2),
        (2, 1, 1, 2),
        (3, 1, 3, 3),
        (4, None, 4, 4),
        (5, 0, 4, 4),
    ):
        now = clock[0] = NOW + timedelta(seconds=seconds)
        body = report_body(config, now=now)
        body["battery_override_boundary"] = (NOW + timedelta(seconds=boundary)).isoformat()
        reading = body["readings"].pop()
        if value is None:
            body["issues"].append({**role, "reason": "unavailable"})
        else:
            body["readings"].append({**reading, "value": value, "unit": "binary"})
        live.receive(parse_report(body, config, now))
        assert planner.submit.call_count == planning_calls
        assert live.battery_power_override_status() == (
            {}
            if value is None
            else {role["key"]: {"entity_id": role["entity_id"], "active": value == 1}}
        )

    accepted_report = live.report
    clock[0] = accepted_report.captured_at + timedelta(seconds=MAX_OBSERVATION_AGE_SECONDS)
    assert live.battery_power_override_status() == {}
    assert live.report is accepted_report

    assert (
        planner.invalidate.call_args_list
        == [call("battery_power_override_changed", block_text=None)] * 3
    )
    assert repository.invalidate_plan.call_count == 3
    assert (
        planner.submit.call_args.args[0].battery_override_boundary
        == (NOW + timedelta(seconds=4)).isoformat()
    )


@pytest.mark.parametrize("required_measurement", [False, True])
def test_refresh_reports_rejected_measurement_after_the_first_interval_ends(required_measurement):
    """Keep the deadline of the rejected input even after a shorter transfer interval ends."""
    config = configuration()
    if required_measurement:
        grid, *other = config.bindings
        config = replace(config, bindings=(replace(grid, maximum_age_s=60), *other))
    clock = [NOW + timedelta(minutes=14, seconds=50)]
    captured_at = clock[0]
    coordinator = Mock(busy=False, published=None, active=None, reason=None)
    live = LiveInputs(
        coordinator,
        Mock(),
        SimpleNamespace(current=lambda *_, **kw: basis(config)),
        clock=lambda: clock[0],
    )
    live.configuration = config
    live.receive(parse_report(report_body(config, now=captured_at), config, captured_at))
    assert live.current_snapshot is not None
    expected = captured_at + timedelta(
        seconds=60 if required_measurement else MAX_OBSERVATION_AGE_SECONDS
    )
    first = live.current_snapshot.problem.intervals[0]
    assert first.start + timedelta(hours=first.duration_h) < expected
    clock[0] = expected
    live.refresh()

    reason = "required_measurement_expired" if required_measurement else "report_expired"
    notice = coordinator.invalidate.call_args.kwargs["block_text"]
    coordinator.invalidate.assert_called_once_with(reason, block_text=notice)
    assert notice.expired_at == expected
    assert ("sensor.grid" in notice.message) is required_measurement
