"""Verify the stored appliance upgrade through the shared backend matrix."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, inspect, select

from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle import schema_storage
from open_energy_planner.storage.adapters.lifecycle.document_retention import maintain_documents
from open_energy_planner.storage.adapters.lifecycle.schema import DOCUMENTS, META
from open_energy_planner.storage.adapters.lifecycle.schema_progress import (
    SCHEMA_CONVERSION,
    SCHEMA_PROGRESS,
    SchemaPhase,
)
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
from tests.database.support.legacy_forecast_ownership import use_legacy_forecast_ownership

FIRST = "appliance-state-" + "a" * 64 + ".json"
SECOND = "appliance-state-" + "b" * 64 + ".json"
CURRENT = "appliance-state.json"
RECORDER = "appliance-state-history-" + "e" * 64 + ".json"
REFERENCE_DATE = datetime(2090, 1, 1, tzinfo=UTC)


def _legacy_archive(engine, version):
    """Write the pre-upgrade snapshot shape independently of the schema 5 writer."""
    documents = SqlDocuments(engine, "planning")
    original = {
        "devices": {
            "sensor.washer": {"profile": {"energy": 1.0}},
            "sensor.dryer": {"enabled": False},
        },
        "tasks": {"sensor.washer": {"id": "test-task", "status": "pending"}},
    }
    updated = deepcopy(original)
    updated["devices"]["sensor.washer"]["profile"]["energy"] = 2.0
    for name, body in (
        (FIRST, original),
        (SECOND, updated),
        (CURRENT, updated),
        (RECORDER, {"source": "fixture"}),
    ):
        documents.write(name, body)
    with engine.begin() as writer:
        use_legacy_forecast_ownership(writer, version)
    return documents, original, updated


def _version_ids(engine, role):
    """Return stored version identities for a single appliance role."""
    with engine.connect() as reader:
        return set(
            reader.scalars(
                select(DOCUMENTS.c.id).where(
                    DOCUMENTS.c.namespace == "planning",
                    DOCUMENTS.c.name.startswith(f"appliance-{role}-version-"),
                )
            )
        )


@pytest.mark.parametrize("version", [2, 3, 4])
def test_appliance_snapshot_conversion_reconstructs_archive(settlement, tmp_path, version):
    """Keep archived reads, ownership, and progress on each real backend."""
    _, _, maintenance, engine, _ = settlement
    documents, original, updated = _legacy_archive(engine, version)
    steps = set()

    def record(*_):
        """Record each registered conversion observed during startup."""
        if conversion := SCHEMA_CONVERSION.get():
            steps.add((conversion.step, conversion.total))

    token = SCHEMA_PROGRESS.set(record)
    try:
        SqlPlanRepository(tmp_path, engine=engine)
    finally:
        SCHEMA_PROGRESS.reset(token)
    assert steps == {(index, 6 - version) for index in range(1, 7 - version)}
    assert documents.read_many((FIRST, SECOND, CURRENT, RECORDER)) == {
        FIRST: original,
        SECOND: updated,
        CURRENT: updated,
        RECORDER: {"source": "fixture"},
    }
    assert documents.first_before("appliance-state-", SECOND) == (FIRST, original)
    assert list(documents.iter_prefix("appliance-state-")) == [
        original,
        updated,
        {"source": "fixture"},
    ]
    detached = documents.read_many((FIRST, SECOND))
    detached[FIRST]["devices"]["sensor.dryer"]["enabled"] = True
    assert detached[SECOND] == updated
    assert len(_version_ids(engine, "device")) == 3
    assert len(_version_ids(engine, "task")) == 1

    current = deepcopy(updated)
    current["devices"]["sensor.washer"]["profile"]["energy"] = 3.0
    documents.write_appliance_snapshot(CURRENT, current)
    assert len(_version_ids(engine, "device")) == 4
    assert len(_version_ids(engine, "task")) == 1
    assert maintain_documents(maintenance, REFERENCE_DATE) == 0
    documents.delete(FIRST)
    assert maintain_documents(maintenance, REFERENCE_DATE + timedelta(days=1)) == 1
    assert documents.read(SECOND) == updated
    assert documents.read(CURRENT) == current


def test_invalid_snapshot_rolls_back_without_runtime_fallback(settlement, tmp_path):
    """Reject an invalid snapshot even when an earlier snapshot has already been processed."""
    _, _, _, engine, _ = settlement
    documents, _, _ = _legacy_archive(engine, 4)
    documents.write(SECOND, {"devices": []})
    with pytest.raises(ValueError, match="Unable to convert appliance snapshot"):
        SqlPlanRepository(tmp_path, engine=engine)
    with engine.connect() as reader:
        assert reader.scalar(select(META.c.version).where(META.c.id == 1)) == 4
    assert not _version_ids(engine, "device")
    with pytest.raises(ValueError, match="Invalid appliance snapshot manifest"):
        documents.read(FIRST)


@pytest.mark.parametrize("version, failure", [(3, None), (4, "space"), (4, "vacuum")])
def test_sqlite_snapshot_compaction(tmp_path, monkeypatch, version, failure):
    """Run one release across a multi-step upgrade or resume only an interrupted release."""
    repository = SqlPlanRepository(tmp_path)
    engine = repository.engine
    documents, original, _ = _legacy_archive(engine, version)
    phases = []
    successful_vacuums = []

    def report(phase, *_):
        """Record which phase the restart enters first."""
        phases.append(phase)

    def check_space(_path, _bytes, *, phase):
        """Simulate disk pressure only after the conversion commits."""
        if failure == "space" and phase == "storage release":
            raise OSError("Temporary space unavailable")

    def before(_connection, _cursor, statement, *_):
        """Interrupt the SQLite compaction statement before it executes."""
        if failure == "vacuum" and statement == "VACUUM":
            raise OSError("Interrupted vacuum")

    def after(_connection, _cursor, statement, *_):
        """Count only completed compaction statements."""
        if statement == "VACUUM":
            successful_vacuums.append(statement)

    event.listen(engine, "after_cursor_execute", after)
    token = SCHEMA_PROGRESS.set(report)
    try:
        if failure is None:
            SqlPlanRepository(tmp_path, engine=engine)
        else:
            with monkeypatch.context() as patch:
                patch.setattr(schema_storage, "_check_free_space", check_space)
                event.listen(engine, "before_cursor_execute", before)
                try:
                    with pytest.raises(OSError, match="Temporary space|Interrupted vacuum"):
                        SqlPlanRepository(tmp_path, engine=engine)
                finally:
                    event.remove(engine, "before_cursor_execute", before)
            assert inspect(engine).has_table(schema_storage.PENDING_STORAGE_RELEASE)
            assert documents.read(FIRST) == original
            phases.clear()
            SqlPlanRepository(tmp_path, engine=engine)
            assert phases[0] == SchemaPhase.RELEASING
            assert SchemaPhase.CONVERTING not in phases
        assert successful_vacuums == ["VACUUM"]
        assert not inspect(engine).has_table(schema_storage.PENDING_STORAGE_RELEASE)
        with engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA integrity_check").scalar_one() == "ok"
        assert documents.read(FIRST) == original
    finally:
        SCHEMA_PROGRESS.reset(token)
        repository.close()
