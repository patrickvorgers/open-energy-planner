"""Activity retention and cross-backend transfer preserve execution evidence on every backend."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.exc import SQLAlchemyError

from open_energy_planner.storage.adapters.activities import ActivityStore
from open_energy_planner.storage.adapters.lifecycle.migration import migrate_archive
from open_energy_planner.storage.adapters.lifecycle.schema import SCHEMA
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import (
    SqlPlanRepository,
    archive_engine,
)
from tests.database.support.backends import BACKENDS

NOW = datetime(2026, 10, 25, 12, tzinfo=UTC)


def _activity_row(index, state, *, started_at=NOW):
    """Provide an independent archived outcome with context retained across backends."""
    return {
        "id": f"{index:032x}",
        "started_at": started_at.isoformat(),
        "finished_at": None,
        "owner": "prices:nord_pool",
        "kind": "prices",
        "state": state,
        "title": "Fetch published prices",
        "detail": "Market: NL. No private provider payload.",
        "recovered": False,
        "usable": state == "completed",
        "context": {
            "label": "Nord Pool",
            "start": "2026-10-25T00:00:00+00:00",
            "end": "2026-10-26T00:00:00+00:00",
        },
    }


@pytest.mark.parametrize("backend", BACKENDS, ids=[name for name, _ in BACKENDS])
def test_activity_restart_paging_retention_and_backend_transfer(tmp_path, backend):
    """Transfer full payloads and indexes, then operate without the old database."""
    name, url = backend
    engine = archive_engine(tmp_path / "source") if name == "sqlite" else create_engine(url)
    SCHEMA.drop_all(engine)
    repository = SqlPlanRepository(tmp_path / "source", engine=engine)
    target = archive_engine(tmp_path / "target")
    try:
        store = ActivityStore(engine)
        for index, state in enumerate(("completed", "running", "failed")):
            store.write(_activity_row(index, state), NOW)
        assert store.read(NOW - timedelta(days=1), NOW + timedelta(days=1), kind="weather") == []
        original = store.read(NOW - timedelta(days=1), NOW + timedelta(days=1))
        counts = migrate_archive(engine, target, overwrite_target=True)
        assert counts["oep_activities"] == 3
        transferred = ActivityStore(target)
        assert transferred.read(NOW - timedelta(days=1), NOW + timedelta(days=1)) == original
        assert transferred.restart(NOW + timedelta(minutes=1))[0] == {
            ("prices:nord_pool", "prices")
        }
        rows = transferred.read(NOW - timedelta(days=1), NOW + timedelta(days=1), limit=1)
        remaining = transferred.read(
            NOW - timedelta(days=1), NOW + timedelta(days=1), (rows[0]["started_at"], rows[0]["id"])
        )
        assert len({row["id"] for row in rows + remaining}) == 3
        assert all(row["context"] == original[0]["context"] for row in rows + remaining)
        assert sorted(row["state"] for row in rows + remaining) == [
            "completed",
            "failed",
            "interrupted",
        ]
        transferred.restart(NOW + timedelta(days=8))
        assert transferred.read(NOW - timedelta(days=1), NOW + timedelta(days=9)) == []
        assert store.read(NOW - timedelta(days=1), NOW + timedelta(days=1)) == original
    finally:
        repository.close()
        SCHEMA.drop_all(engine)
        engine.dispose()
        target.dispose()


@pytest.mark.parametrize("backend", BACKENDS, ids=[name for name, _ in BACKENDS])
@pytest.mark.parametrize(
    ("running_count", "fail_after_write", "expected_updates"),
    [
        (3, False, 1),
        (129, False, 2),
        (129, True, 1),
    ],
)
def test_restart_interrupts_running_activity_in_bounded_atomic_updates(
    tmp_path, backend, running_count, fail_after_write, expected_updates
):
    """Native updates preserve cursor order and roll back even after the first real batch."""
    name, url = backend
    engine = archive_engine(tmp_path / "restart") if name == "sqlite" else create_engine(url)
    SCHEMA.drop_all(engine)
    repository = SqlPlanRepository(tmp_path / "restart", engine=engine)
    try:
        _exercise_restart_transaction(
            ActivityStore(engine), running_count, fail_after_write, expected_updates
        )
    finally:
        repository.close()
        SCHEMA.drop_all(engine)
        engine.dispose()


def _exercise_restart_transaction(store, running_count, fail_after_write, expected_updates):
    """Observe actual SQL execution before asserting all detached payloads and ordering."""
    at_restart = NOW + timedelta(minutes=1)
    expiring = NOW - timedelta(days=7) + timedelta(seconds=1)
    old_row = _activity_row(10_000, "completed", started_at=expiring)
    store.write(old_row, NOW)
    current = [
        _activity_row(0, "completed"),
        {**_activity_row(1, "failed"), "finished_sequence": 17},
        *(_activity_row(index + 2, "running") for index in range(running_count)),
    ]
    for row in current:
        store.write(row, NOW)

    observed = []

    def after_write(_connection, _cursor, _statement, _parameters, context, executemany):
        """Fail after the database has applied the actual batch when requested."""
        if context.isupdate:
            observed.append(executemany)
            if fail_after_write:
                raise SQLAlchemyError("Synthetic failure after activity update")

    event.listen(store.engine, "after_cursor_execute", after_write)
    try:
        if fail_after_write:
            with pytest.raises(OSError, match="Activity history could not be recovered"):
                store.restart(at_restart)
        else:
            assert store.restart(at_restart) == ({("prices:nord_pool", "prices")}, 17)
    finally:
        event.remove(store.engine, "after_cursor_execute", after_write)

    assert observed == [False] * expected_updates
    before = expiring - timedelta(seconds=1)
    rows = store.read(before, at_restart, limit=2)
    cursor = rows[-1]["started_at"], rows[-1]["id"]
    remaining = store.read(before, at_restart, cursor)
    if len(remaining) == 100:
        cursor = remaining[-1]["started_at"], remaining[-1]["id"]
        remaining += store.read(before, at_restart, cursor)
    if fail_after_write:
        archived = [*reversed(current), old_row]
    else:
        archived = [_expected_after_restart(row, at_restart) for row in reversed(current)]
    assert rows + remaining == archived


def _expected_after_restart(row, at_restart):
    """Describe only the three fields the recovery policy changes in a running execution."""
    if row["state"] != "running":
        return row
    return {
        **row,
        "state": "interrupted",
        "finished_at": at_restart.isoformat(),
        "detail": "Restarted before a definitive outcome was recorded.",
    }
