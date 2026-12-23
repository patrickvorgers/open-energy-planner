"""Exercise shared forecast integrity after the archive lifecycle copies and retires data."""

from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.archive_ids import next_archive_id
from open_energy_planner.storage.adapters.lifecycle.document_retention import maintain_documents
from open_energy_planner.storage.adapters.lifecycle.migration import migrate_archive
from open_energy_planner.storage.adapters.lifecycle.retention import thin
from open_energy_planner.storage.adapters.lifecycle.schema import (
    DOCUMENT_METADATA,
    DOCUMENTS,
    FORECAST_BLOCKS,
)
from open_energy_planner.storage.adapters.lifecycle.schema_versions import (
    SCHEMA_VERSION,
    read_schema_version,
)
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
from tests.database.migrations.test_archive_migration import route
from tests.database.support.document_retention import metadata_key as document_metadata_key
from tests.database.support.forecast_blocks import EDGE, FULL, change_stored_value, forecast
from tests.ha_contract.support.commands import command_plan

__all__ = ["route"]

START = datetime(2026, 11, 24, tzinfo=UTC)
NOW = START + timedelta(days=32)
LEGACY = "forecast-" + "d" * 64 + ".json"


def archive_snapshot(engine):
    """Observe the schema marker and the exact binary block rows without replay."""
    with engine.connect() as connection:
        blocks = connection.execute(
            select(
                FORECAST_BLOCKS.c.id,
                FORECAST_BLOCKS.c.digest,
                FORECAST_BLOCKS.c.payload,
                FORECAST_BLOCKS.c.encoding,
            ).order_by(FORECAST_BLOCKS.c.id)
        ).all()
        return read_schema_version(connection), blocks


def seed_forecasts_and_plans(repository, full, edge, legacy):
    """Use a retained plan to keep the shared edge when older archive owners expire."""
    documents = SqlDocuments(repository.engine, "demand")
    documents.write(FULL, full)
    documents.write(EDGE, edge)
    with repository.engine.begin() as connection:
        connection.execute(
            DOCUMENTS.insert().values(
                id=next_archive_id(connection, DOCUMENTS),
                namespace="demand",
                name=LEGACY,
                payload=legacy.encode("utf-8"),
            )
        )
        connection.execute(
            DOCUMENT_METADATA.update()
            .where(document_metadata_key(FULL) | document_metadata_key(EDGE))
            .values(created_at=START.isoformat(timespec="microseconds"))
        )

    for minute, plan_id in enumerate(("keeper", "retired", "active")):
        document = command_plan(START + timedelta(minutes=minute), powers=(0, None))
        document.update(
            plan_id=plan_id,
            input_snapshot={
                "problem": {"intervals": [{"duration_h": 0.25, "price": -0.123}]},
                "demand_evidence": [{"forecast_version": "b" * 64}] if plan_id == "keeper" else [],
            },
        )
        repository.state["plan"] = document
        repository.save()


def test_transferred_and_retained_forecast_keeps_original_block_identity(route):
    """Copy exact current-schema evidence, retire owners, then reject changed values on replay."""
    (source, target), root = route
    full, edge = forecast(0, 48), forecast(12, 36)
    legacy = '{"forecast":{"issue":"legacy plain representation","steps":[]}}'
    with closing(SqlPlanRepository(root / "source", engine=source)) as repository:
        seed_forecasts_and_plans(repository, full, edge, legacy)
        original = archive_snapshot(source)
        assert original[0] == SCHEMA_VERSION
        assert len(original[1]) == 2
        migrate_archive(source, target, overwrite_target=True)
    source.dispose()

    assert archive_snapshot(target) == original
    documents = SqlDocuments(target, "demand")
    maintenance = SqlDocuments(target, "savings")
    with closing(SqlPlanRepository(root / "target", engine=target)) as reopened:
        assert reopened.get_plan("retired") is not None
        assert documents.read_many([FULL, EDGE]) == {FULL: full, EDGE: edge}
        assert thin(maintenance, NOW, "UTC") == 1
        assert reopened.get_plan("retired") is None
        assert reopened.get_context("retired") is not None
        assert maintain_documents(maintenance, NOW) == 1
        assert not documents.exists(FULL)
        assert documents.read(EDGE) == edge
        assert documents.read(LEGACY)["forecast"]["issue"] == "legacy plain representation"
        assert archive_snapshot(target) == original

        with target.begin() as connection:
            change_stored_value(connection, original[1][0].id, "kwh")
        with pytest.raises(ValueError, match="Stored forecast blocks are invalid or missing"):
            documents.read(EDGE)
        assert documents.read(LEGACY)["forecast"]["issue"] == "legacy plain representation"
