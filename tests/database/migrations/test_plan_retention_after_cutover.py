"""Verify original plan identity across database movement and retirement."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import event, select

from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.evidence import activation_history
from open_energy_planner.storage.adapters.lifecycle.migration import migrate_archive
from open_energy_planner.storage.adapters.lifecycle.retention import thin
from open_energy_planner.storage.adapters.lifecycle.schema_versions import (
    SCHEMA_VERSION,
    read_schema_version,
)
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
from tests.database.migrations.test_archive_migration import route
from tests.ha_contract.support.commands import command_plan

__all__ = ["route"]


def _activations(engine):
    """Read the chronological identity view across live and detached history links."""
    history = activation_history()
    with engine.connect() as connection:
        return connection.execute(
            select(history.c.activated_at, history.c.plan_id).order_by(history.c.activated_at)
        ).all()


def test_migrated_archive_retires_without_changing_activation_identity(route):
    """Every migration route retains the source and originally published active and historical IDs."""
    (source, target), root = route
    start = datetime(2026, 11, 24, tzinfo=UTC)
    source_plans = SqlPlanRepository(root / "source", engine=source)
    expected = {}
    history_ids = ("historical-a", "historical-b", "historical-c")
    for minute, identity in enumerate(("original-keeper", *history_ids, "active")):
        document = command_plan(start + timedelta(minutes=minute), powers=(0, None))
        document.update(
            plan_id=identity,
            input_snapshot={"problem": {"intervals": [{"duration_h": 0.25, "price": -0.123}]}},
        )
        expected[identity] = document
        source_plans.state["plan"] = document
        source_plans.save()
    expected_activations = _activations(source)
    expected_history = {identity: source_plans.get_context(identity) for identity in history_ids}

    migrate_archive(source, target, overwrite_target=True)
    source.dispose()
    restored = SqlPlanRepository(root / "target", engine=target)
    assert restored.state["instance_id"] == source_plans.state["instance_id"]
    assert restored.state["plan"] == expected["active"]

    for engine in source, target:
        with engine.connect() as connection:
            assert read_schema_version(connection) == SCHEMA_VERSION

    reads = []

    def capture_context_reads(_conn, _cursor, statement, _params, _context, _many):
        """Count reads of candidate context status and payload, without recording source data."""
        sql = " ".join(statement.upper().split())
        if sql.startswith(
            (
                "SELECT OEP_PLAN_CONTEXTS.PLAN_ID, EXISTS",
                "SELECT OEP_PLAN_CONTEXTS.PAYLOAD, OEP_PLAN_CONTEXTS.PAYLOAD_HASH",
            )
        ):
            reads.append(sql.split(" FROM ", 1)[0])

    event.listen(target, "before_cursor_execute", capture_context_reads)
    try:
        assert thin(SqlDocuments(target, "savings"), start + timedelta(days=2), "UTC") == 3
    finally:
        event.remove(target, "before_cursor_execute", capture_context_reads)
    assert len(reads) == 2
    _assert_plan_retirement(restored, source_plans, expected, expected_history)
    assert _activations(target) == expected_activations
    assert _activations(source) == expected_activations


def _assert_plan_retirement(restored, source_plans, expected, expected_history):
    """Verify retained and retired identities explicitly without query loops."""
    assert restored.get_plan("active") == expected["active"]
    assert restored.get_context("historical-a") == expected_history["historical-a"]
    assert restored.get_context("historical-b") == expected_history["historical-b"]
    assert restored.get_context("historical-c") == expected_history["historical-c"]
    assert restored.get_plan("original-keeper") == expected["original-keeper"]
    assert restored.get_plan("historical-a") is None
    assert restored.get_plan("historical-b") is None
    assert restored.get_plan("historical-c") is None
    assert source_plans.get_plan("original-keeper") == expected["original-keeper"]
    assert source_plans.get_plan("historical-a") == expected["historical-a"]
    assert source_plans.get_plan("historical-b") == expected["historical-b"]
    assert source_plans.get_plan("historical-c") == expected["historical-c"]
    assert source_plans.get_plan("active") == expected["active"]
