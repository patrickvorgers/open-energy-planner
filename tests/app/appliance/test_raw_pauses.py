"""Repeatable measured pauses can delay closure without changing the cycle clock."""

from datetime import timedelta

import pytest

from open_energy_planner.appliances.cycles.model import instant
from open_energy_planner.appliances.cycles.service import ApplianceService
from tests.app.appliance.raw_support import follow_raw_trace, raw_trace
from tests.app.appliance.support import NOW


def trace(start, *, gap=25, resumed_power=300):
    """Provide independent cumulative readings at each original power transition."""
    body = raw_trace()
    finish = 30 + gap + (15 if resumed_power else 0)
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
