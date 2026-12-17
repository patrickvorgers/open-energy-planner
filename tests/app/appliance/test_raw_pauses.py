"""Repeatable measured pauses can delay closure without changing the cycle clock."""

from datetime import timedelta

import pytest

from open_energy_planner.appliances.cycles import raw
from open_energy_planner.appliances.cycles.model import instant
from open_energy_planner.appliances.cycles.observed import work as observed_work
from open_energy_planner.appliances.cycles.pauses import PauseHistory
from open_energy_planner.appliances.cycles.service import ApplianceService
from open_energy_planner.appliances.cycles.start_authority import StartAuthority
from tests.app.appliance.raw_support import follow_raw_trace, raw_captures, raw_trace
from tests.app.appliance.support import ENTITY, NOW


def trace(start, *, gap=25, resumed_power=300, resumed_minutes=15):
    """Provide independent cumulative readings at each original power transition."""
    body = raw_trace()
    finish = 30 + gap + (resumed_minutes if resumed_power else 0)
    end = finish + 30
    changes = [(-30, 0), (0, 1000), (30, 0)]
    if resumed_power:
        changes += [(30 + gap, resumed_power), (finish, 0)]
    changes.append((end, 0))
    total, previous, power = 10, -30, 0
    body["power_states"], body["energy_states"] = [], []
    for minute, watts in changes:
        at = (start + timedelta(minutes=minute)).isoformat()
        total += (minute - previous) * power / 60000
        body["power_states"].append({"at": at, "state": str(watts), "unit": "W"})
        body["energy_states"].append({"at": at, "state": str(total), "unit": "kWh"})
        previous, power = minute, watts
    body["start"] = body["power_states"][0]["at"]
    body["end"] = at
    body["power_reported_at"] = body["energy_reported_at"] = at
    return body


def learned_runs(service, after):
    """Read the actual conserved raw archives recorded by the ingestion service."""
    return sorted(
        (
            instant(record["started_at"]),
            instant(record["completed_at"]),
            sum(
                power * seconds / 3600000
                for power, seconds in zip(
                    record["profile"]["power_w"], record["profile"]["phase_durations_seconds"]
                )
            ),
        )
        for record in service.documents.iter_prefix("appliance-raw-")
        if record["training_usable"] and instant(record["started_at"]) >= after
    )


@pytest.mark.parametrize(
    ("gap", "resumed_power", "expected"),
    [
        (35, 300, [(0, 80, 0.575)]),
        (35, 1000, [(0, 30, 0.5), (65, 80, 0.25)]),
        (45, 300, [(0, 30, 0.5), (75, 90, 0.075)]),
        (45, 0, [(0, 30, 0.5)]),
    ],
)
def test_raw_history_uses_repeatable_pause_evidence(service, gap, resumed_power, expected):
    """Reopen original evidence after restart and retain measured boundaries and energy."""
    start = NOW - timedelta(hours=4)
    for days in (2, 1):
        follow_raw_trace(service, trace(start - timedelta(days=days)))
    service = ApplianceService(service.documents, service.consumers)
    service = follow_raw_trace(service, trace(start, gap=gap, resumed_power=resumed_power))
    actual = learned_runs(service, start)
    assert [(first, last) for first, last, _ in actual] == [
        (start + timedelta(minutes=first), start + timedelta(minutes=last))
        for first, last, _ in expected
    ]
    assert [energy for _, _, energy in actual] == pytest.approx(
        [energy for _, _, energy in expected]
    )


def test_one_previous_pause_is_insufficient_to_join_two_runs(service):
    """Keep the original quiet boundary when only one complete reference is available."""
    start = NOW - timedelta(hours=4)
    follow_raw_trace(service, trace(start - timedelta(days=1)))
    service = follow_raw_trace(service, trace(start, gap=35))
    assert [last - first for first, last, _ in learned_runs(service, start)] == [
        timedelta(minutes=30),
        timedelta(minutes=15),
    ]


def test_matching_short_program_prevents_a_pause_extension(service):
    """Treat the same start curve as ambiguous when earlier runs actually ended there."""
    start = NOW - timedelta(hours=4)
    follow_raw_trace(service, trace(start - timedelta(days=3), resumed_power=0))
    for days in (2, 1):
        follow_raw_trace(service, trace(start - timedelta(days=days)))
    service = follow_raw_trace(service, trace(start, gap=35))
    assert [last - first for first, last, _ in learned_runs(service, start)] == [
        timedelta(minutes=30),
        timedelta(minutes=15),
    ]


def test_possible_pause_does_not_intercept_a_pending_task(service):
    """The first usable counter sample in quiet cannot consume an accepted readiness task."""
    start = NOW - timedelta(hours=4)
    for days in (2, 1):
        follow_raw_trace(service, trace(start - timedelta(days=days)))
    service.configure(ENTITY, True)
    task = service.submit(ENTITY, "separate-task", start, start + timedelta(hours=5), start)

    body = trace(start, gap=45, resumed_power=0)
    quiet_capture = start + timedelta(minutes=60)
    body["energy_states"].insert(
        -1, {"at": quiet_capture.isoformat(), "state": "10.5", "unit": "kWh"}
    )
    for frame in raw_captures(body):
        captured = instant(frame["end"])
        if captured < quiet_capture:
            frame["energy_reported_at"] = None
        service.learn_raw_history(frame, captured)
        if captured == quiet_capture:
            observed = service.observed(ENTITY)
            assert observed is None or observed["status"] != "observed"
            assert not learned_runs(service, start)
            assert service.state["tasks"][ENTITY] == task
    assert service.state["tasks"][ENTITY] == task
    assert [last - first for first, last, _ in learned_runs(service, start)] == [
        timedelta(minutes=30)
    ]


def test_future_cycles_cannot_displace_an_earlier_ambiguous_program(service):
    """An older replay still sees its earlier short program even with many later cycles."""
    from open_energy_planner.appliances.cycles.pauses import PauseHistory
    from open_energy_planner.appliances.cycles.raw import analyze

    start = NOW - timedelta(hours=4)
    follow_raw_trace(service, trace(start - timedelta(days=3), resumed_power=0))
    for days in (2, 1):
        follow_raw_trace(service, trace(start - timedelta(days=days)))
    records = list(service.documents.iter_prefix("appliance-raw-"))
    later = [
        {
            **records[-1],
            "started_at": (start + timedelta(days=day)).isoformat(),
            "completed_at": (start + timedelta(days=day, hours=1)).isoformat(),
        }
        for day in range(1, 11)
    ]

    result = analyze(trace(start, gap=35), pause_history=PauseHistory(tuple(records + later), True))
    assert [cycle["profile"].duration_seconds for cycle in result["cycles"]] == [1800, 900]


def test_quiet_pause_cannot_be_confirmed_by_a_matching_average_from_a_spike(service):
    """One minute at 1500 W cannot stand in for five minutes at 300 W."""
    start = NOW - timedelta(hours=4)
    for days in (2, 1):
        follow_raw_trace(service, trace(start - timedelta(days=days)))
    service = follow_raw_trace(service, trace(start, gap=35, resumed_power=1500, resumed_minutes=1))
    assert [last - first for first, last, _ in learned_runs(service, start)] == [
        timedelta(minutes=30)
    ]


def test_overlong_continuation_preserves_the_original_bracketed_runs(service):
    """The twelve-hour limit must not erase the two separately usable runs."""
    from open_energy_planner.appliances.cycles.pauses import PauseHistory
    from open_energy_planner.appliances.cycles.raw import analyze

    start = NOW - timedelta(hours=14)
    for days in (2, 1):
        follow_raw_trace(service, trace(start - timedelta(days=days)))
    records = tuple(service.documents.iter_prefix("appliance-raw-"))
    response = analyze(
        trace(start, gap=35, resumed_minutes=680), pause_history=PauseHistory(records, True)
    )
    assert [cycle["profile"].duration_seconds for cycle in response["cycles"]] == [1800, 40800]
    assert [cycle["profile"].energy_kwh for cycle in response["cycles"]] == pytest.approx(
        [0.5, 3.4]
    )


def test_duplicate_recorder_captures_reuse_chronological_pause_selection(service, monkeypatch):
    """Rechecking an open quiet interval does not reselect the unchanged archives."""
    from open_energy_planner.appliances.cycles.pauses import PauseHistory

    start = NOW - timedelta(hours=4)
    for days in (2, 1):
        follow_raw_trace(service, trace(start - timedelta(days=days)))
    original = PauseHistory._select_before
    selected = []

    def track(history, began):
        selected.append(began)
        return original(history, began)

    monkeypatch.setattr(PauseHistory, "_select_before", track)
    service = follow_raw_trace(service, trace(start, gap=35))
    assert selected.count(start) == 1
    assert [last - first for first, last, _ in learned_runs(service, start)] == [
        timedelta(minutes=80)
    ]


@pytest.mark.parametrize("gap_minute", [67, 72])
def test_power_gap_preserves_the_original_bracketed_run(service, gap_minute):
    """Retain the complete first part even when the resumption cannot be learned."""
    start = NOW - timedelta(hours=4)
    for days in (2, 1):
        follow_raw_trace(service, trace(start - timedelta(days=days)))
    body = trace(start, gap=35)
    body["power_states"].insert(
        4,
        {
            "at": (start + timedelta(minutes=gap_minute)).isoformat(),
            "state": "unavailable",
            "unit": "W",
        },
    )
    service = follow_raw_trace(service, body)
    assert learned_runs(service, start) == [(start, start + timedelta(minutes=30), 0.5)]


def test_counter_reset_preserves_both_independently_conserved_parts(service):
    """A reset during quiet cannot make two otherwise valid parts unusable."""
    start = NOW - timedelta(hours=4)
    for days in (2, 1):
        follow_raw_trace(service, trace(start - timedelta(days=days)))
    body = trace(start, gap=35)
    for row in body["energy_states"][3:]:
        row["state"] = str(float(row["state"]) - 10.5)
    service = follow_raw_trace(service, body)
    actual = learned_runs(service, start)
    assert [(first, last) for first, last, _ in actual] == [
        (start, start + timedelta(minutes=30)),
        (start + timedelta(minutes=65), start + timedelta(minutes=80)),
    ]
    assert [energy for _, _, energy in actual] == pytest.approx([0.5, 0.075])


def test_report_outage_in_pause_keeps_the_independently_followed_first_part(service):
    """Conserved Recorder holds across a live outage cannot replace followed evidence."""
    start = NOW - timedelta(hours=4)
    for days in (2, 1):
        follow_raw_trace(service, trace(start - timedelta(days=days)))
    service = follow_raw_trace(
        service,
        trace(start, gap=35),
        gap_at=(start + timedelta(minutes=65), start + timedelta(minutes=80)),
    )
    assert learned_runs(service, start) == [(start, start + timedelta(minutes=30), 0.5)]


def test_overlong_continuation_archives_first_part_before_rolling_window_moves(service):
    """Store the first part while the active tail is open and the old boundaries are visible."""
    start = NOW - timedelta(hours=15)
    for days in (2, 1):
        follow_raw_trace(service, trace(start - timedelta(days=days)))
    body = trace(start, gap=35, resumed_minutes=680)
    first_part = (start, start + timedelta(minutes=30), 0.5)
    for frame in raw_captures(body):
        captured = instant(frame["end"])
        service.learn_raw_history(frame, captured)
        if captured == start + timedelta(hours=12, minutes=5):
            assert learned_runs(service, start) == [first_part]
            break

    rolled_end = start + timedelta(hours=14, minutes=5)
    rolled = {
        **body,
        "start": (rolled_end - timedelta(hours=14)).isoformat(),
        "end": rolled_end.isoformat(),
        "power_reported_at": rolled_end.isoformat(),
        "energy_reported_at": rolled_end.isoformat(),
    }
    service.learn_raw_history(rolled, rolled_end)
    assert learned_runs(service, start) == [first_part]


@pytest.mark.parametrize("resumed_minutes", [5, 10])
def test_short_learned_resumption_cannot_change_live_task_evidence(service, resumed_minutes):
    """Keep live readiness and start authority governed by ordinary measured activity."""
    start = NOW - timedelta(hours=4)
    for days in (2, 1):
        follow_raw_trace(service, trace(start - timedelta(days=days)))
    service.configure(ENTITY, True)
    ready = start + timedelta(minutes=60)
    body = trace(start, gap=35, resumed_minutes=resumed_minutes)
    for frame in raw_captures(body):
        captured = instant(frame["end"])
        if captured < ready:
            frame["energy_reported_at"] = None
        if captured == ready:
            task = service.submit(ENTITY, "next-load", ready, ready + timedelta(hours=4), ready)
        service.learn_raw_history(frame, captured)
        if captured >= ready:
            assert service.observed(ENTITY) is None
            assert service.state["tasks"][ENTITY] == task
    assert [last - first for first, last, _ in learned_runs(service, start)] == [
        timedelta(minutes=65 + resumed_minutes)
    ]


def test_joined_profile_refusal_still_learns_an_ordinary_part(service, monkeypatch):
    """Recover a continuously followed, conserved part that fits the learning budget."""
    start = NOW - timedelta(hours=4)
    for days in (2, 1):
        follow_raw_trace(service, trace(start - timedelta(days=days)))
    initial_candidate = service._raw_profile_candidate

    def phase_budget(data, entity, settings, records):
        """Refuse the denser combined candidate while keeping normal profile admission."""
        if any(
            instant(record["started_at"]) == start
            and instant(record["completed_at"]) == start + timedelta(minutes=80)
            for record in records.values()
        ):
            return None
        return initial_candidate(data, entity, settings, records)

    monkeypatch.setattr(service, "_raw_profile_candidate", phase_budget)
    body = trace(start, gap=35)
    service = follow_raw_trace(service, body)
    assert learned_runs(service, start)[0] == (start, start + timedelta(minutes=30), 0.5)
    frame = list(raw_captures(body))[-1]
    for _ in range(2):
        service.learn_raw_history(frame, instant(frame["end"]))
        assert len(learned_runs(service, start)) == 2
        visible = service.state["devices"][ENTITY]["raw_history"]
        assert instant(visible["cycle_started_at"]) == start + timedelta(minutes=65)
        assert instant(visible["cycle_completed_at"]) == start + timedelta(minutes=80)


def test_short_learned_resumption_cannot_retime_a_claimed_successor(service):
    """Keep the original start lease and planned start when a short return is learned."""
    start = NOW - timedelta(hours=4)
    for days in (2, 1):
        follow_raw_trace(service, trace(start - timedelta(days=days)))
    service.configure(ENTITY, True)
    ready = start + timedelta(minutes=60)
    body = trace(start, gap=35, resumed_minutes=10)
    for frame in raw_captures(body):
        captured = instant(frame["end"])
        if captured < ready:
            frame["energy_reported_at"] = None
        if captured == ready:
            task = service.submit(ENTITY, "claimed-load", ready, ready + timedelta(hours=4), ready)
            plan = {
                "plan_id": "successor-plan",
                "valid_until": (ready + timedelta(hours=4)).isoformat(),
                "appliance_schedule": [{"task_id": task["id"], "start": ready.isoformat()}],
            }
            service.accept_plan(plan)
            service.tick(ready, True, plan)
            attempt_id = service.state["tasks"][ENTITY]["attempt"]["id"]
            assert service.claim(ENTITY, task["id"], attempt_id, StartAuthority(ready, True, plan))[
                "authorized"
            ]
        service.learn_raw_history(frame, captured)
        if captured == start + timedelta(minutes=75):
            claimed = service.state["tasks"][ENTITY]
            assert claimed["attempt"]["status"] == "claimed"
            assert service._task_work(ENTITY, claimed, captured).fixed_start == ready
            assert service.observed(ENTITY) is None
            break


def test_learning_and_observation_reuse_the_same_completed_profile(monkeypatch):
    """Do not rebuild an unchanged ordinary cycle when both scans find its boundaries."""
    start = NOW - timedelta(hours=4)
    completed = raw._completed_profile
    calls = []

    def record(segments, began, ended, synthetic):
        calls.append((began, ended))
        return completed(segments, began, ended, synthetic)

    monkeypatch.setattr(raw, "_completed_profile", record)
    result = raw.analyze(trace(start, resumed_power=0), pause_history=PauseHistory((), True))
    assert calls == [(start, start + timedelta(minutes=30))]
    assert result["cycles"] == result["observed_cycles"]


def test_joined_tail_keeps_live_timing_without_replaying_the_learned_profile(service):
    """Keep live activity visible while default forecasts cover an uncertain remaining phase."""
    start = NOW - timedelta(hours=4)
    for days in (2, 1):
        follow_raw_trace(service, trace(start - timedelta(days=days)))
    service.configure(ENTITY, True)
    body = trace(start, gap=35, resumed_minutes=35)
    body["energy_states"][4:4] = [
        {"at": (start + timedelta(minutes=minute)).isoformat(), "state": state, "unit": "kWh"}
        for minute, state in ((80, "10.575"), (85, "10.6"))
    ]
    for frame in raw_captures(body):
        captured = instant(frame["end"])
        elapsed = (captured - start).total_seconds() // 60
        if elapsed == 85:
            frame["start"] = (start + timedelta(minutes=35)).isoformat()
        service.learn_raw_history(frame, captured)
        if elapsed in (80, 85):
            observed = service.observed(ENTITY)
            assert instant(observed["started_at"]) == start + timedelta(minutes=65)
            assert observed["profile"] is not None
            assert observed_work(ENTITY, observed, captured) is None
        if elapsed == 85:
            break
