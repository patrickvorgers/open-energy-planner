"""Appliance settings fingerprints and bounded authority in committed read models."""

from datetime import datetime, timedelta

import pytest

from tests.app.appliance.support import ENTITY, NOW, POWER, readings


@pytest.fixture
def tasks(service):
    """Enable shifting after the shared fixture learns one measured cycle."""
    service.learn_history(ENTITY, POWER, readings(cycles=1), False, NOW)
    service.configure(ENTITY, True)
    return service


def scheduled(tasks):
    """Publish one due start and let the normal worker issue its two-minute attempt."""
    task = tasks.submit(ENTITY, "readiness", NOW, NOW + timedelta(hours=6), NOW)
    plan = {
        "plan_id": "original",
        "valid_until": (NOW + timedelta(minutes=20)).isoformat(),
        "appliance_schedule": [{"task_id": task["id"], "start": NOW.isoformat()}],
    }
    tasks.accept_plan(plan)
    tasks.tick(NOW, True, plan)
    return tasks.state["tasks"][ENTITY], plan


@pytest.mark.parametrize("first_expiry", ["attempt", "plan"])
def test_appliance_read_projection_ends_at_the_first_lease(tasks, first_expiry):
    """The committed read exposes the same request right up to its first expiring authority."""
    current, plan = scheduled(tasks)
    attempt = current["attempt"]
    attempt_expiry = datetime.fromisoformat(attempt["expires_at"])
    if first_expiry == "plan":
        expiry = attempt_expiry - timedelta(seconds=15)
        plan = {**plan, "valid_until": expiry.isoformat()}
    else:
        expiry = attempt_expiry
    committed = tasks.read_view()

    [valid] = committed.document(expiry - timedelta(microseconds=1), True, plan)["devices"]
    [expired] = committed.document(expiry, True, plan)["devices"]

    assert valid["request"] == {
        "task_id": current["id"],
        "attempt_id": attempt["id"],
        "expires_at": attempt["expires_at"],
    }
    assert expired["request"] is None
    assert committed.same_inputs(tasks.read_view())
    assert tasks.state["tasks"][ENTITY] == current


def test_appliance_fingerprint_distinguishes_waiting_work_and_live_attempt(tasks):
    """Deadline draft edits and a waiting schedule keep identity until start authority changes."""
    now = NOW
    before = tasks.revision, tasks.planning_revision
    tasks.set_deadline_field(
        ENTITY, "date", (now + timedelta(days=1)).date().isoformat(), "UTC", now
    )
    tasks.set_deadline_field(ENTITY, "time", "07:15", "UTC", now)
    [device] = tasks.document()["devices"]
    assert device["finish_before"] == "2026-10-30T07:15:00+00:00"
    assert (tasks.revision, tasks.planning_revision) == before
    current = tasks.submit(ENTITY, "readiness", now, now + timedelta(hours=6), now)
    waiting = tasks.revision, tasks.planning_revision
    assert waiting[0] != before[0]
    assert waiting[1] != before[1]
    plan = {
        "plan_id": "independent-waiting-plan",
        "valid_until": (now + timedelta(minutes=20)).isoformat(),
        "appliance_schedule": [{"task_id": current["id"], "start": now.isoformat()}],
    }
    tasks.accept_plan(plan)
    assert tasks.state["tasks"][ENTITY]["status"] == "scheduled"
    assert (tasks.revision, tasks.planning_revision) == waiting

    tasks.tick(now, True, plan)

    assert tasks.state["tasks"][ENTITY]["attempt"]["status"] == "requested"
    assert tasks.revision != waiting[0]
    assert tasks.planning_revision != waiting[1]
