"""Exact physical feedback is replayable after replacement without partially writing the archive."""

from copy import deepcopy
from datetime import timedelta

import pytest

from tests.app.appliance.support import ENTITY, NOW, POWER, readings


def test_archived_feedback_retry_commits_event_and_canonical_task_together(service, monkeypatch):
    """A failure after the event write leaves the old archive and new active task unchanged."""
    service.learn_history(ENTITY, POWER, readings(cycles=1), False, NOW)
    service.configure(ENTITY, True)
    task = service.submit(ENTITY, "old", NOW, NOW + timedelta(hours=3), NOW)
    plan = {
        "plan_id": "old-plan",
        "valid_until": (NOW + timedelta(minutes=30)).isoformat(),
        "appliance_schedule": [{"task_id": task["id"], "start": NOW.isoformat()}],
    }
    service.accept_plan(plan)
    service.tick(NOW, True, plan)
    attempt = service.state["tasks"][ENTITY]["attempt"]
    service.cancel_task(ENTITY, task["id"])
    later = NOW + timedelta(minutes=5)
    replacement = service.submit(ENTITY, "new", later, later + timedelta(hours=3), later)
    active = deepcopy(replacement)
    active_revision = service.planning_revision
    archive_key = f"appliance-task-{task['id']}.json"
    archived = service.documents.read(archive_key)
    original_write = service.documents.write

    def fail_task_write(name, value):
        """Fail the second durable write only, after the immutable event has been staged."""
        if name == archive_key:
            raise OSError("Synthetic archive pointer failure")
        return original_write(name, value)

    monkeypatch.setattr(service.documents, "write", fail_task_write)
    with pytest.raises(OSError, match="Synthetic archive pointer failure"):
        service.feedback(
            ENTITY, task["id"], attempt["id"], "not_started", NOW, later, cancelled=True
        )
    assert service.documents.read(archive_key) == archived
    assert list(service.documents.iter_prefix("appliance-feedback-")) == []
    assert service.state["tasks"][ENTITY] == active
    assert service.planning_revision == active_revision

    monkeypatch.setattr(service.documents, "write", original_write)
    completed = service.feedback(
        ENTITY, task["id"], attempt["id"], "not_started", NOW, later, cancelled=True
    )
    assert completed["status"] == "cancelled"
    assert completed["attempt"]["status"] == "not_started"
    assert (
        service.feedback(
            ENTITY, task["id"], attempt["id"], "not_started", NOW, later, cancelled=True
        )
        == completed
    )
    assert service.documents.read(archive_key) == completed
    assert list(service.documents.iter_prefix("appliance-feedback-")) == [completed]
    assert service.state["tasks"][ENTITY] == active
    assert service.planning_revision == active_revision
