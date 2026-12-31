"""Exercise startup conversion and later collection through the real backend matrix."""

from contextlib import closing

import pytest
from sqlalchemy import event, func, inspect, select

from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.forecast_ownership import block_ownership
from open_energy_planner.storage.adapters.lifecycle.migration import (
    migrate_archive,
    resume_pending_transfer,
)
from open_energy_planner.storage.adapters.lifecycle.schema import (
    DOCUMENT_FORECAST_BLOCK_SETS,
    FORECAST_BLOCK_LINKS,
    FORECAST_BLOCK_SET_MEMBERS,
    FORECAST_BLOCK_SETS,
    META,
)
from open_energy_planner.storage.adapters.lifecycle.schema_progress import (
    SCHEMA_CONVERSION,
    SCHEMA_PROGRESS,
)
from open_energy_planner.storage.adapters.lifecycle.schema_storage import PENDING_STORAGE_RELEASE
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import (
    SqlPlanRepository,
    archive_engine,
)
from tests.database.contracts.test_document_backends import archive  # noqa: F401
from tests.database.support.forecast_blocks import CHANGED, EDGE, FULL, forecast
from tests.database.support.legacy_forecast_ownership import use_legacy_forecast_ownership


@pytest.mark.parametrize("version", [3, 5])
def test_open_older_archive_with_shared_forecast_sets(archive, tmp_path, version):  # noqa: F811
    """Recover exact histories, model selections and shared ownership in the registered order."""
    engine, _ = archive
    documents = SqlDocuments(engine, "demand")
    selection = {"selected": "ridge", "windows": [{"date": "2026-01-01", "mae": 0.125}]}
    bodies = {
        FULL: {**forecast(0, 48), "model_selection": selection},
        EDGE: {**forecast(0, 48), "model_selection": selection, "issue": "another publication"},
        CHANGED: {**forecast(12, 36, changed=True), "model_selection": selection},
    }
    for name, body in bodies.items():
        documents.write(name, body)
    appliance = SqlDocuments(engine, "planning")
    snapshot = {"devices": {"test": {"enabled": True}}, "tasks": {}}
    if version == 3:
        appliance.write("appliance-state.json", snapshot)
    else:
        appliance.write_appliance_snapshot("appliance-state.json", snapshot)
    with engine.begin() as writer:
        previous = set(writer.execute(block_ownership()))
        use_legacy_forecast_ownership(writer, version)
    observed = []

    def record(*_):
        """Keep the first occurrence of each registered conversion."""
        if (conversion := SCHEMA_CONVERSION.get()) and conversion.label not in observed:
            observed.append(conversion.label)

    token = SCHEMA_PROGRESS.set(record)
    try:
        with closing(SqlPlanRepository(tmp_path, engine=engine)):
            assert documents.read_many(bodies) == bodies
            assert appliance.read("appliance-state.json") == snapshot
    finally:
        SCHEMA_PROGRESS.reset(token)

    assert (
        observed
        == [
            "Update archive references",
            "Split appliance snapshots",
            "Share forecast block sets",
        ][version - 3 :]
    )
    with engine.connect() as reader:
        assert reader.scalar(select(META.c.version).where(META.c.id == 1)) == 6
        assert not inspect(reader).has_table(FORECAST_BLOCK_LINKS.name)
        assert set(reader.execute(block_ownership())) == previous
        assert reader.scalar(select(func.count()).select_from(FORECAST_BLOCK_SETS)) == 2
        assert reader.scalar(select(func.count()).select_from(DOCUMENT_FORECAST_BLOCK_SETS)) == 3

    documents.delete(FULL)
    assert documents.read(EDGE) == bodies[EDGE]
    documents.delete(CHANGED)
    assert documents.read(EDGE) == bodies[EDGE]
    documents.delete(EDGE)
    with engine.connect() as reader:
        assert reader.scalar(select(func.count()).select_from(FORECAST_BLOCK_SETS)) == 0
        assert reader.scalar(select(func.count()).select_from(FORECAST_BLOCK_SET_MEMBERS)) == 0


def test_forecast_block_set_storage_release_resumes(tmp_path):
    """Keep the saved version and ownership when SQLite's VACUUM is interrupted."""
    with closing(SqlPlanRepository(tmp_path)) as repository:
        engine = repository.engine
        documents = SqlDocuments(engine, "demand")
        original = forecast(0, 48)
        documents.write(FULL, original)
        with engine.begin() as writer:
            use_legacy_forecast_ownership(writer, 5)

        def interrupt(_connection, _cursor, statement, *_):
            """Interrupt only SQLite's post-commit storage release."""
            if statement == "VACUUM":
                raise OSError("Interrupted storage release")

        event.listen(engine, "before_cursor_execute", interrupt)
        try:
            with pytest.raises(OSError, match="Interrupted storage release"):
                SqlPlanRepository(tmp_path, engine=engine)
        finally:
            event.remove(engine, "before_cursor_execute", interrupt)
        with engine.connect() as reader:
            assert reader.scalar(select(META.c.version).where(META.c.id == 1)) == 6
            assert not inspect(reader).has_table(FORECAST_BLOCK_LINKS.name)
            assert inspect(reader).has_table(PENDING_STORAGE_RELEASE)

    with closing(SqlPlanRepository(tmp_path)) as reopened:
        assert SqlDocuments(reopened.engine, "demand").read(FULL) == original
        with reopened.engine.connect() as reader:
            assert not inspect(reader).has_table(PENDING_STORAGE_RELEASE)
            assert reader.exec_driver_sql("PRAGMA integrity_check").scalar_one() == "ok"
            assert reader.exec_driver_sql("PRAGMA foreign_key_check").first() is None


@pytest.mark.parametrize("destination_version", [5, 6])
def test_resume_schema_five_transfer_verifies_snapshots_and_block_sets(
    tmp_path, destination_version
):
    """Resume a pending destination from this build or the preceding schema 5 build."""
    before = tmp_path / "before"
    after = tmp_path / "after"
    original = forecast(0, 48)
    with closing(SqlPlanRepository(before)) as source:
        SqlDocuments(source.engine, "demand").write(FULL, original)
        SqlDocuments(source.engine, "planning").write_appliance_snapshot(
            "appliance-state.json", {"devices": {"test": {"enabled": True}}, "tasks": {}}
        )
        with source.engine.begin() as writer:
            use_legacy_forecast_ownership(writer, 5)

        target = archive_engine(after)
        try:
            migrate_archive(source.engine, target, overwrite_target=True)
            if destination_version == 5:
                with target.begin() as writer:
                    use_legacy_forecast_ownership(writer, 5)
                    lost = dict(
                        writer.execute(select(FORECAST_BLOCK_LINKS).limit(1)).mappings().one()
                    )
                    writer.execute(
                        FORECAST_BLOCK_LINKS.delete().where(
                            FORECAST_BLOCK_LINKS.c.document_id == lost["document_id"],
                            FORECAST_BLOCK_LINKS.c.block_id == lost["block_id"],
                        )
                    )
                with pytest.raises(ValueError, match="forecast block ownership verification"):
                    resume_pending_transfer(source.engine, target)
                with target.begin() as writer:
                    assert writer.scalar(select(META.c.version).where(META.c.id == 1)) == 5
                    writer.execute(FORECAST_BLOCK_LINKS.insert(), lost)
            assert resume_pending_transfer(source.engine, target)
            with target.begin() as writer:
                assert writer.scalar(select(META.c.version).where(META.c.id == 1)) == 6
                writer.execute(DOCUMENT_FORECAST_BLOCK_SETS.delete())
            with pytest.raises(ValueError, match="forecast block ownership verification"):
                resume_pending_transfer(source.engine, target)
        finally:
            target.dispose()
