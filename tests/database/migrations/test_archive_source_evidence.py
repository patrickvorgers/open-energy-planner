"""Transfer preflight reads original plans without modifying the source archive."""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import Index, event, inspect

from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.migration import migrate_archive
from open_energy_planner.storage.adapters.lifecycle.retention import thin
from open_energy_planner.storage.adapters.lifecycle.schema import PLANS, VALUES
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import (
    SqlPlanRepository,
    archive_engine,
    digest,
)
from open_energy_planner.storage.adapters.payloads import encode_payload


def _index_names(engine):
    """Read the physical catalogue rather than the declared schema."""
    return {entry["name"] for entry in inspect(engine).get_indexes(PLANS.name)}


def test_transfer_leaves_original_schema_and_plan_evidence_untouched(settlement, tmp_path):
    """Verify historical plans on all source engines without rebuilding a missing source index."""
    _runtime, _store, _docs, source, plans = settlement
    original = plans.get_plan("original-plan")
    original_context = plans.get_context("original-plan")
    second = {**original, "plan_id": "newer-plan"}
    plans.state["plan"] = second
    plans.save()
    tracked_index = next(
        index for index in PLANS.indexes if index.name == "oep_plan_record_reference"
    )
    # MySQL/MariaDB must retain a supporting FK index even for this legacy-index fixture.
    substitute = Index("fixture_plan_fk_index", PLANS.c.record_ref)
    substitute.create(source)
    PLANS.indexes.remove(substitute)
    tracked_index.drop(source)
    original_indexes = _index_names(source)
    assert tracked_index.name not in original_indexes
    source_statements = []

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        """Record migration I/O through the native cursor, without storing database values."""
        source_statements.append(" ".join(statement.upper().split()))

    target = archive_engine(tmp_path / "migration-target")
    try:
        event.listen(source, "before_cursor_execute", capture)
        try:
            counts = migrate_archive(source, target, overwrite_target=True)
        finally:
            event.remove(source, "before_cursor_execute", capture)
        assert counts[PLANS.name] == 2
        assert _index_names(source) == original_indexes
        assert not any(
            statement.startswith(("CREATE ", "DROP ", "INSERT ", "UPDATE ", "DELETE "))
            for statement in source_statements
        )
        assert not any(statement.startswith("SELECT COUNT(") for statement in source_statements)
        assert not any(
            "SELECT OEP_ARCHIVE_PLANS.RECORD_REF FROM" in statement
            for statement in source_statements
        )
        restored = SqlPlanRepository(tmp_path / "migration-target", engine=target)
        assert restored.get_plan("original-plan") == original
        assert restored.get_plan("newer-plan") == second
        assert restored.get_context("original-plan") == original_context
        assert plans.get_plan("original-plan") == original
    finally:
        target.dispose()


def test_transfer_rejects_bad_historical_leaf_before_rebuilding_target(settlement, tmp_path):
    """Verify even the inactive original's hash before replacing any target archive.

    The current plan remains valid. A validation pass restricted to the active
    publication would wrongly permit replacing the target in this fixture.
    """
    _runtime, _store, _docs, source, plans = settlement
    original = plans.get_plan("original-plan")
    current = {**original, "plan_id": "active-plan"}
    plans.state["plan"] = current
    plans.save()
    with source.begin() as connection:
        connection.execute(
            VALUES.update()
            .where(VALUES.c.digest == digest("original-plan"))
            .values(payload=encode_payload('"altered-value"'))
        )
    assert plans.get_plan("active-plan") == current
    target = archive_engine(tmp_path / "migration-target")
    try:
        existing = SqlPlanRepository(tmp_path / "migration-target", engine=target)
        current_target = {**original, "plan_id": "preserve-on-rejection"}
        existing.state["plan"] = current_target
        existing.save()
        with pytest.raises(ValueError, match="Archive input hash mismatch"):
            migrate_archive(source, target, overwrite_target=True)
        assert existing.get_plan("preserve-on-rejection") == current_target
        assert existing.get_plan("active-plan") is None
        assert plans.get_plan("active-plan") == current
    finally:
        target.dispose()


def test_verified_transfer_reopens_and_thins_with_original_context(settlement, tmp_path):
    """Start from the copied target alone before removing an old duplicate on each backend."""
    _runtime, _store, _docs, target, fixture_plans = settlement
    original = fixture_plans.get_plan("original-plan")
    generated_at = datetime.fromisoformat(original["generated_at"])
    source_dir = tmp_path / "retention-source"
    source = archive_engine(source_dir)
    try:
        original_repository = SqlPlanRepository(source_dir, engine=source)
        plan_documents = {
            "earliest": {**original, "plan_id": "earliest"},
            "retire": {
                **original,
                "plan_id": "retire",
                "generated_at": (generated_at + timedelta(minutes=1)).isoformat(),
            },
            "active": {
                **original,
                "plan_id": "active",
                "generated_at": (generated_at + timedelta(minutes=2)).isoformat(),
            },
        }
        for document in plan_documents.values():
            original_repository.state["plan"] = document
            original_repository.save()
        original_context = original_repository.get_context("retire")
        migrate_archive(source, target, overwrite_target=True)
        source.dispose()
        target.dispose()
        reopened = SqlPlanRepository(tmp_path, engine=target)
        assert reopened.state["plan"] == plan_documents["active"]
        assert reopened.get_plan("retire") == plan_documents["retire"]
        assert reopened.get_context("retire") == original_context
        documents = SqlDocuments(target, "savings")
        now = generated_at + timedelta(days=2)
        assert thin(reopened, documents, now, "UTC") == 1
        assert reopened.get_plan("earliest") == plan_documents["earliest"]
        assert reopened.get_plan("active") == plan_documents["active"]
        assert reopened.get_plan("retire") is None
        assert reopened.get_context("retire") == original_context
        assert thin(reopened, documents, now, "UTC") == 0
        assert original_repository.get_plan("retire") == plan_documents["retire"]
    finally:
        source.dispose()
