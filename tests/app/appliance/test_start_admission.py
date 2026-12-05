"""A validated schedule, one issued attempt and one durable claim have distinct authority."""

from copy import deepcopy
from datetime import datetime, timedelta

import pytest

from open_energy_planner.appliances.cycles.start_authority import StartAuthority
from tests.app.appliance.support import ENTITY, NOW, POWER, readings


@pytest.mark.parametrize("still_scheduled", [False, True])
def test_replacement_plan_cannot_extend_or_reissue_the_current_start(service, still_scheduled):
    """A matching plan can inherit the bounded attempt. A removed row cannot authorize a claim."""
    service.learn_history(ENTITY, POWER, readings(cycles=1), False, NOW)
    service.configure(ENTITY, True)
    task = service.submit(ENTITY, "ready", NOW, NOW + timedelta(hours=4), NOW)
    original = {
        "plan_id": "original",
        "valid_until": (NOW + timedelta(minutes=30)).isoformat(),
        "appliance_schedule": [{"task_id": task["id"], "start": NOW.isoformat()}],
    }
    service.accept_plan(original)
    assert service.state["tasks"][ENTITY]["attempt"] is None
    service.tick(NOW, True, original)
    attempt = deepcopy(service.state["tasks"][ENTITY]["attempt"])
    old_expiry = datetime.fromisoformat(attempt["expires_at"])
    earlier_expiry = old_expiry - timedelta(seconds=45)
    replacement = {
        "plan_id": "replacement",
        "valid_until": earlier_expiry.isoformat(),
        "appliance_schedule": original["appliance_schedule"] if still_scheduled else [],
    }

    service.accept_plan(replacement)
    service.tick(NOW + timedelta(seconds=5), True, replacement)

    current = service.state["tasks"][ENTITY]
    assert current["attempt"] == attempt
    assert current["plan_id"] == ("replacement" if still_scheduled else "original")
    claim_time = earlier_expiry - timedelta(seconds=1)
    if still_scheduled:
        assert service.claim(
            ENTITY, task["id"], attempt["id"], StartAuthority(claim_time, True, replacement)
        ) == {
            "authorized": True,
            "task_id": task["id"],
            "attempt_id": attempt["id"],
            "expires_at": earlier_expiry.isoformat(),
        }
    with pytest.raises(ValueError, match="expired, superseded, paused or already claimed"):
        service.claim(
            ENTITY, task["id"], attempt["id"], StartAuthority(claim_time, True, replacement)
        )
    service.tick(old_expiry, True, replacement)
    assert service.state["tasks"][ENTITY]["status"] == "start_not_confirmed"
    assert service.state["tasks"][ENTITY]["attempt"] == {**attempt, "status": "unknown"}


@pytest.mark.parametrize("fence", ["expired", "superseded", "paused", "issue", "claimed"])
def test_current_attempt_requires_authority_at_read_and_claim(service, fence):
    """The dashboard and durable claim consult the same live authority fences."""
    service.learn_history(ENTITY, POWER, readings(cycles=1), False, NOW)
    service.configure(ENTITY, True)
    task = service.submit(ENTITY, "ready", NOW, NOW + timedelta(hours=4), NOW)
    plan = {
        "plan_id": "original",
        "valid_until": (NOW + timedelta(minutes=30)).isoformat(),
        "appliance_schedule": [{"task_id": task["id"], "start": NOW.isoformat()}],
    }
    service.accept_plan(plan)
    service.tick(NOW, True, plan)
    request = service.document(NOW, True, plan)["devices"][0]["request"]
    assert request is not None
    attempt_id = request["attempt_id"]

    now, enabled = NOW, True
    if fence == "expired":
        now = datetime.fromisoformat(request["expires_at"])
    elif fence == "superseded":
        plan = {**plan, "plan_id": "replacement"}
    elif fence == "paused":
        enabled = False
    elif fence == "issue":
        service.issue = "Missing forecast evidence"
    elif fence == "claimed":
        assert service.claim(ENTITY, task["id"], attempt_id, StartAuthority(now, enabled, plan))[
            "authorized"
        ]

    assert service.document(now, enabled, plan)["devices"][0]["request"] is None
    with pytest.raises(ValueError, match="expired, superseded, paused or already claimed"):
        service.claim(ENTITY, task["id"], attempt_id, StartAuthority(now, enabled, plan))


@pytest.mark.parametrize(("offset", "can_start"), [(-1, False), (0, True), (59, True), (60, False)])
def test_start_issuance_uses_the_exact_plan_window(service, offset, can_start):
    """The first planned second can issue a lease. The exact plan end cannot."""
    service.learn_history(ENTITY, POWER, readings(cycles=1), False, NOW)
    service.configure(ENTITY, True)
    ready = NOW - timedelta(minutes=5)
    task = service.submit(ENTITY, "ready", ready, NOW + timedelta(hours=4), ready)
    end = NOW + timedelta(minutes=1)
    plan = {
        "plan_id": "original",
        "valid_until": end.isoformat(),
        "appliance_schedule": [{"task_id": task["id"], "start": NOW.isoformat()}],
    }
    service.accept_plan(plan)
    service.tick(NOW + timedelta(seconds=offset), True, plan)
    attempt = service.state["tasks"][ENTITY]["attempt"]
    if can_start:
        assert attempt["status"] == "requested"
        assert attempt["expires_at"] == end.isoformat()
    else:
        assert attempt is None
