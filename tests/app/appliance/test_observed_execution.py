"""A claimed start needs actual evidence, and confirmed nonexecution may rearm only its own task."""

from datetime import timedelta

import pytest

from open_energy_planner.appliances.cycles.start_authority import StartAuthority
from tests.app.appliance.support import (
    ENTITY,
    NOW,
    POWER,
    complete_running_readings,
    readings,
    running_readings,
)


def issue_due_plan(service, task_id, start, plan_id):
    """Publish one validated schedule and obtain its real bounded attempt from the tick path."""
    plan = {
        "plan_id": plan_id,
        "valid_until": (start + timedelta(hours=4)).isoformat(),
        "appliance_schedule": [{"task_id": task_id, "start": start.isoformat()}],
    }
    service.accept_plan(plan)
    service.tick(start, True, plan)
    return plan, service.state["tasks"][ENTITY]["attempt"]["id"]


def test_claim_nonexecution_rearm_and_observed_completion_keep_exact_attempt(service):
    """One confirmed nonexecution permits a distinct attempt, while observed work never authorizes a third."""
    initial = NOW - timedelta(hours=1)
    service.learn_history(ENTITY, POWER, readings(cycles=1), False, initial)
    service.configure(ENTITY, True)
    task = service.submit(ENTITY, "ready", initial, NOW + timedelta(hours=6), initial)
    task_id = task["id"]
    original, first = issue_due_plan(service, task_id, initial, "first-plan")
    assert (
        service.claim(ENTITY, task_id, first, StartAuthority(initial, True, original))["authorized"]
        is True
    )
    service.feedback(ENTITY, task_id, first, "not_started", initial, initial, cancelled=True)
    assert service.state["tasks"][ENTITY]["status"] == "pending"

    retry = initial + timedelta(seconds=10)
    replacement, second = issue_due_plan(service, task_id, retry, "second-plan")
    assert second != first
    assert (
        service.claim(ENTITY, task_id, second, StartAuthority(retry, True, replacement))[
            "authorized"
        ]
        is True
    )
    with pytest.raises(ValueError, match="Unknown or stale appliance task/attempt"):
        service.feedback(ENTITY, task_id, first, "started", initial, retry)

    service.learn_history(ENTITY, POWER, running_readings(), False, NOW)
    assert service.state["tasks"][ENTITY]["status"] == "execution_observed"
    service.feedback(ENTITY, task_id, second, "started", NOW - timedelta(minutes=45), NOW)
    later = NOW + timedelta(minutes=90)
    service.learn_history(ENTITY, POWER, complete_running_readings(), False, later)
    assert service.state["devices"][ENTITY]["observed_run"]["status"] == "complete"
    service.feedback(ENTITY, task_id, second, "completed", NOW + timedelta(minutes=30), later)
    stale, retained = issue_due_plan(service, task_id, later, "must-not-reissue")
    assert retained == second
    assert service.document(later, True, stale)["devices"][0]["request"] is None
    final = service.state["tasks"][ENTITY]
    assert final["status"] == "execution_observed"
    assert final["attempt"]["status"] == "completed"
    assert [event["attempt_id"] for event in final["events"]] == [first, second, second]
    assert [event["event"] for event in final["events"]] == ["not_started", "started", "completed"]
