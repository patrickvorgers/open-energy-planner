"""Readiness intent keeps local deadline drafts and archived requests independent."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from tests.app.appliance.support import ENTITY, NOW, POWER, readings


def test_readiness_replay_uses_canonical_archive_after_replacement(service):
    """An expired prior identity returns its cancelled task without altering the current task."""
    service.learn_history(ENTITY, POWER, readings(cycles=1), False, NOW)
    service.configure(ENTITY, True)
    first_deadline = NOW + timedelta(hours=2)
    original = service.submit(ENTITY, "owned-ready", NOW, first_deadline, NOW)
    cancelled = service.cancel_task(ENTITY, original["id"])
    later = first_deadline + timedelta(minutes=1)
    replacement = service.submit(ENTITY, "replacement", later, later + timedelta(hours=3), later)
    frozen_revision = service.planning_revision

    assert service.submit(ENTITY, "owned-ready", NOW, first_deadline, later) == json.loads(
        json.dumps(cancelled)
    )
    with pytest.raises(
        ValueError, match="Readiness identity reused with different times or program"
    ):
        service.submit(ENTITY, "owned-ready", NOW, first_deadline + timedelta(minutes=1), later)

    assert service.state["tasks"][ENTITY] == replacement
    assert service.planning_revision == frozen_revision


def test_split_deadline_draft_uses_second_fall_back_occurrence_after_first_passes(service):
    """The repeated 02:30 wall time resolves to the still-future 01:30 UTC without creating work."""
    service.configure(ENTITY, True)
    now = datetime(2026, 10, 25, 0, 45, tzinfo=UTC)
    zone = "Europe/Amsterdam"
    service.set_deadline_field(ENTITY, "time", "02:30", zone, now)
    assert service.state["devices"][ENTITY]["finish_before"] is None
    service.set_deadline_field(ENTITY, "date", "2026-10-25", zone, now)

    [device] = service.document()["devices"]
    assert device["finish_before"] == "2026-10-25T01:30:00+00:00"
    assert device["finish_date"] == "2026-10-25"
    assert device["finish_time"] == "02:30:00"
    assert device["task"] is None
