"""Exercise the shared database version through ordinary repository startup on each backend."""

import pytest
from sqlalchemy import inspect, select

from open_energy_planner.storage.adapters.lifecycle import schema_versions
from open_energy_planner.storage.adapters.lifecycle.schema import DOCUMENTS, META, SAVINGS_CASH_DAYS
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository


def version(connection):
    """Read the real singleton row using the documented storage contract."""
    return connection.scalar(select(META.c.version).where(META.c.id == 1))


def test_new_archive_marks_current_version_and_reopens(settlement):
    """A fresh archive records the common SQL version and preserves its full active state."""
    _runtime, _store, _documents, engine, source = settlement
    with engine.connect() as connection:
        assert version(connection) == 1
    assert SqlPlanRepository(".", engine=engine).state == source.state


@pytest.mark.parametrize("unsupported", [0, 2])
def test_unregistered_versions_reject_without_repairing_old_tables(settlement, unsupported):
    """Invalid and future markers leave the archive intact on an incompatible start."""
    _runtime, _store, _documents, engine, source = settlement
    with engine.begin() as connection:
        connection.execute(META.update().where(META.c.id == 1).values(version=unsupported))
        SAVINGS_CASH_DAYS.drop(connection)
    with pytest.raises(ValueError, match="Unsupported archive schema version"):
        SqlPlanRepository(".", engine=engine)
    with engine.connect() as connection:
        assert version(connection) == unsupported
        assert not inspect(connection).has_table(SAVINGS_CASH_DAYS.name)
    assert source.get_plan(source.state["plan"]["plan_id"]) == source.state["plan"]


def test_development_marker_reset_preserves_archive(settlement, monkeypatch):
    """An offline reset changes only the singleton and reopens the existing archive."""
    _runtime, _store, _documents, engine, source = settlement
    with engine.begin() as connection:
        connection.execute(META.update().where(META.c.id == 1).values(version=2))
        connection.execute(META.insert().values(id=99, version=2))
        before = {
            table.name: set(connection.execute(select(table)).all())
            for table in META.metadata.sorted_tables
            if table is not META
        }

    with pytest.raises(ValueError, match="Unsupported archive schema version"):
        SqlPlanRepository(".", engine=engine)
    with engine.begin() as connection:
        changed = connection.execute(
            META.update().where(META.c.id == 1, META.c.version == 2).values(version=1)
        )
        assert changed.rowcount == 1
        assert version(connection) == 1
        assert connection.scalar(select(META.c.version).where(META.c.id == 99)) == 2
        assert {
            table.name: set(connection.execute(select(table)).all())
            for table in META.metadata.sorted_tables
            if table is not META
        } == before

    reopened = SqlPlanRepository(".", engine=engine)
    assert reopened.state == source.state
    assert reopened.get_plan(source.state["plan"]["plan_id"]) == source.state["plan"]

    with engine.begin() as connection:
        changed = connection.execute(
            META.update().where(META.c.id == 1, META.c.version == 1).values(version=2)
        )
        assert changed.rowcount == 1
        assert version(connection) == 2
        assert {
            table.name: set(connection.execute(select(table)).all())
            for table in META.metadata.sorted_tables
            if table is not META
        } == before

    monkeypatch.setattr(schema_versions, "SCHEMA_VERSION", 2)
    assert SqlPlanRepository(".", engine=engine).state == source.state


def test_current_schema_with_missing_table_is_not_recreated(settlement):
    """A current marker cannot silently legitimize a database that lost a table."""
    _runtime, _store, _documents, engine, _source = settlement
    with engine.begin() as connection:
        SAVINGS_CASH_DAYS.drop(connection)
    with pytest.raises(OSError, match="Active archive schema is incomplete"):
        SqlPlanRepository(".", engine=engine)
    assert not inspect(engine).has_table(SAVINGS_CASH_DAYS.name)


def test_lost_version_marker_without_binding_cannot_relabel_live_data(settlement):
    """An injected engine with existing application data also needs its metadata."""
    _runtime, _store, _documents, engine, _source = settlement
    with engine.begin() as connection:
        connection.execute(META.delete())
    with pytest.raises(OSError, match="Active archive metadata is missing"):
        SqlPlanRepository(".", engine=engine)
    with engine.connect() as connection:
        assert version(connection) is None


def _write_conversion_evidence(connection):
    """Write observable synthetic data using only the connection passed to the step."""
    assert version(connection) == 1
    connection.execute(
        DOCUMENTS.insert().values(namespace="test", name="step.json", payload='{"step":2}')
    )


def test_registered_path_advances_in_order_and_runs_once(settlement, monkeypatch):
    """Each step sees the preceding version and the completed path survives reopening."""
    _runtime, _store, _documents, engine, source = settlement
    monkeypatch.setattr(schema_versions, "SCHEMA_VERSION", 3)

    def verify_first_step(connection):
        """Confirm the first step and its marker are visible in the same transaction."""
        assert version(connection) == 2
        assert (
            connection.scalar(select(DOCUMENTS.c.payload).where(DOCUMENTS.c.namespace == "test"))
            == '{"step":2}'
        )

    monkeypatch.setattr(
        schema_versions, "SCHEMA_CONVERSIONS", {1: _write_conversion_evidence, 2: verify_first_step}
    )
    for _restart in range(2):
        assert SqlPlanRepository(".", engine=engine).state == source.state
    with engine.connect() as connection:
        assert version(connection) == 3


def test_missing_step_blocks_before_first_conversion(settlement, monkeypatch):
    """A gap is detected before invoking an earlier conversion that cannot reach the target."""
    _runtime, _store, _documents, engine, _source = settlement
    monkeypatch.setattr(schema_versions, "SCHEMA_VERSION", 3)

    def unexpected_step(_connection):
        """Fail the test if any step was attempted for an incomplete path."""
        pytest.fail("A partial conversion path was attempted")

    monkeypatch.setattr(schema_versions, "SCHEMA_CONVERSIONS", {1: unexpected_step})
    with pytest.raises(ValueError, match="Unsupported archive schema version"):
        SqlPlanRepository(".", engine=engine)
    with engine.connect() as connection:
        assert version(connection) == 1


def test_failed_step_rolls_back_version_and_earlier_writes(settlement, monkeypatch):
    """A later DML failure cannot commit an intermediate version or the first step's writes."""
    _runtime, _store, _documents, engine, _source = settlement
    monkeypatch.setattr(schema_versions, "SCHEMA_VERSION", 3)

    def fail_step(connection):
        """Reject the second step after the first staged its changes."""
        assert version(connection) == 2
        raise ValueError("Synthetic conversion failure")

    monkeypatch.setattr(
        schema_versions, "SCHEMA_CONVERSIONS", {1: _write_conversion_evidence, 2: fail_step}
    )
    with pytest.raises(ValueError, match="Synthetic conversion failure"):
        SqlPlanRepository(".", engine=engine)
    with engine.connect() as connection:
        assert version(connection) == 1
        assert (
            connection.scalar(select(DOCUMENTS.c.payload).where(DOCUMENTS.c.namespace == "test"))
            is None
        )
