"""Verify the standalone schema transition against representative schema-1 storage."""

import hashlib
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import MetaData, Table, func, select

from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.forecast_blocks import pack_forecast
from open_energy_planner.storage.adapters.lifecycle.schema import DOCUMENTS, META, SCHEMA
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import (
    SqlPlanRepository,
    archive_engine,
    canonical,
)
from script.database.compact_archive_references import (
    _sqlite_engine,
    compact_archive_references,
)
from tests.database.contracts.test_plan_archive_backends import plan
from tests.database.support.backends import BACKENDS
from tests.database.support.forecast_blocks import CHANGED, EDGE, forecast

# The old layout is deliberately independent of the runtime registry's changed tables.
V1_COLUMNS = {
    "oep_archive_values": "digest TEXT PRIMARY KEY, payload TEXT NOT NULL",
    "oep_archive_records": "digest TEXT PRIMARY KEY",
    "oep_archive_parts": "owner TEXT, field TEXT, value_ref TEXT, record_ref TEXT, PRIMARY KEY(owner, field)",
    "oep_archive_plans": "plan_id TEXT PRIMARY KEY, record_ref TEXT, generated_at TEXT, strategy TEXT, solution_status TEXT",
    "oep_archive_state": "id INTEGER PRIMARY KEY, payload TEXT, plan_id TEXT",
    "oep_plan_contexts": "plan_id TEXT PRIMARY KEY, generated_at TEXT, controls TEXT, controls_hash TEXT, payload TEXT, payload_hash TEXT",
    "oep_plan_activations": "activated_at TEXT PRIMARY KEY, plan_id TEXT, enabled INTEGER, context_hash TEXT",
    "oep_activation_contexts": "activated_at TEXT PRIMARY KEY, plan_id TEXT",
    "oep_documents": "namespace TEXT, name TEXT, payload TEXT, PRIMARY KEY(namespace, name)",
    "oep_document_metadata": "namespace TEXT, name TEXT, created_at TEXT, identity TEXT, kind TEXT, PRIMARY KEY(namespace, name)",
    "oep_document_link_owners": "id INTEGER PRIMARY KEY, owner_kind TEXT, owner_namespace TEXT, owner_name TEXT",
    "oep_forecast_manifests": "id INTEGER PRIMARY KEY, namespace TEXT, name TEXT",
    "oep_forecast_block_links": "manifest_id INTEGER, block_id INTEGER, PRIMARY KEY(manifest_id, block_id)",
}


def _seed_source(path, *, invalid_owner=False):
    """Build snapshots with a text reference graph, forecast blocks and a live plan."""
    engine = _sqlite_engine(path, read_only=False)
    plan_data = plan()
    plan_data["demand_version"] = "b" * 64
    forecast_data = forecast(12, 36)
    active_date = (
        datetime.fromisoformat(plan_data["generated_at"])
        .astimezone(UTC)
        .isoformat(timespec="microseconds")
    )
    values, records, parts = {}, set(), []
    root = SqlPlanRepository._pack(plan_data, values, records, parts, nested_field="input_snapshot")
    context = SqlPlanRepository._context_row(plan_data, plan_data["plan_id"])
    schema = MetaData()
    with engine.begin() as writer:
        for table, columns in V1_COLUMNS.items():
            writer.exec_driver_sql(f"CREATE TABLE {table} ({columns})")
            Table(table, schema, autoload_with=writer)
        for table in SCHEMA.sorted_tables:
            if table.name not in V1_COLUMNS and table.name != "oep_plan_identities":
                table.to_metadata(schema)
        schema.create_all(writer)
        writer.exec_driver_sql("INSERT INTO oep_archive_meta VALUES (1, 1)")
        writer.exec_driver_sql(
            "INSERT INTO oep_archive_records VALUES (?)", [(key,) for key in records]
        )
        writer.exec_driver_sql("INSERT INTO oep_archive_values VALUES (?, ?)", list(values.items()))
        writer.exec_driver_sql(
            "INSERT INTO oep_archive_parts VALUES (?, ?, ?, ?)",
            [(row["owner"], row["field"], row["value_ref"], row["record_ref"]) for row in parts],
        )
        writer.exec_driver_sql(
            "INSERT INTO oep_archive_plans VALUES (?, ?, ?, ?, ?)",
            (
                plan_data["plan_id"],
                root,
                active_date,
                plan_data["strategy"],
                plan_data["solution_status"],
            ),
        )
        writer.exec_driver_sql(
            "INSERT INTO oep_archive_state VALUES (?, ?, ?)",
            (
                1,
                canonical({"enabled": False, "acknowledged_plan": plan_data["plan_id"]}),
                plan_data["plan_id"],
            ),
        )
        writer.exec_driver_sql(
            "INSERT INTO oep_plan_contexts VALUES (?, ?, ?, ?, ?, ?)", tuple(context.values())
        )
        writer.exec_driver_sql(
            "INSERT INTO oep_plan_activations VALUES (?, ?, ?, ?)",
            (active_date, plan_data["plan_id"], 0, ""),
        )
        writer.exec_driver_sql(
            "INSERT INTO oep_activation_contexts VALUES (?, ?)", (active_date, plan_data["plan_id"])
        )
        payload, blocks = pack_forecast(writer, forecast_data)
        progress = canonical(
            {"stage": "complete", "after": ["forecast", active_date, "demand", EDGE]}
        )
        writer.exec_driver_sql(
            "INSERT INTO oep_documents VALUES (?, ?, ?)",
            [("demand", EDGE, payload), ("savings", "archive-retention.json", progress)],
        )
        writer.exec_driver_sql(
            "INSERT INTO oep_document_metadata VALUES (?, ?, ?, ?, ?)",
            ("demand", EDGE, active_date, "b" * 64, "forecast"),
        )
        writer.exec_driver_sql(
            "INSERT INTO oep_forecast_manifests VALUES (?, ?, ?)", (3, "demand", EDGE)
        )
        writer.exec_driver_sql(
            "INSERT INTO oep_forecast_block_links VALUES (?, ?)", [(3, key) for key in blocks]
        )
        writer.exec_driver_sql(
            "INSERT INTO oep_document_link_owners VALUES (?, ?, ?, ?)",
            (7, "document", "demand", "absent.json" if invalid_owner else EDGE),
        )
        writer.exec_driver_sql("INSERT INTO oep_document_link_targets VALUES (?, ?)", (8, "b" * 64))
        writer.exec_driver_sql("INSERT INTO oep_document_links VALUES (?, ?)", (7, 8))
    engine.dispose()
    return plan_data, forecast_data


@pytest.fixture(params=BACKENDS, ids=[item[0] for item in BACKENDS])
def target_archive(request, tmp_path):
    """Reset only the disposable local or dedicated CI target."""
    _name, url = request.param
    target = archive_engine(tmp_path / "target", url)
    SCHEMA.drop_all(target)
    try:
        yield target
    finally:
        SCHEMA.drop_all(target)
        target.dispose()


def _file_digest(path):
    """Check that the original file stays suitable for an exact rollback."""
    return hashlib.sha256(Path(path).read_bytes()).digest()


def test_v1_offline_copy_preserves_archive_and_accepts_new_references(tmp_path, target_archive):
    """Preserve old links and hashes, reopen with the new app, and allocate a subsequent ID."""
    legacy_path = tmp_path / "legacy.sqlite3"
    expected_plan, expected_forecast = _seed_source(legacy_path)
    before = _file_digest(legacy_path)
    source = _sqlite_engine(legacy_path, read_only=True)
    try:
        with pytest.raises(ValueError, match="Unsupported archive schema version"):
            SqlPlanRepository(tmp_path, engine=source)
        counts = compact_archive_references(source, target_archive)
    finally:
        source.dispose()
    assert _file_digest(legacy_path) == before
    assert counts["oep_document_links"] == 1
    assert counts["oep_forecast_block_links"] > 0
    restored = SqlPlanRepository(tmp_path, engine=target_archive)
    assert restored.state["plan"] == expected_plan
    assert restored.get_context(expected_plan["plan_id"])["plan_id"] == expected_plan["plan_id"]
    documents = SqlDocuments(target_archive, "demand")
    assert documents.read(EDGE) == expected_forecast
    assert SqlDocuments(target_archive, "savings").read("archive-retention.json")["after"] is None
    with target_archive.connect() as connection:
        last_id = connection.scalar(select(func.max(DOCUMENTS.c.id)))
    replacement = forecast(12, 36, changed=True)
    documents.write(CHANGED, replacement)
    assert documents.read_many([EDGE, CHANGED]) == {EDGE: expected_forecast, CHANGED: replacement}
    with target_archive.connect() as connection:
        assert (
            connection.scalar(select(DOCUMENTS.c.id).where(DOCUMENTS.c.name == CHANGED)) > last_id
        )
        assert connection.scalar(select(META.c.version).where(META.c.id == 1)) == 2


def test_v1_offline_copy_rolls_back_an_unresolvable_owner(tmp_path, target_archive):
    """Preserve the original bytes and leave an invalid target without a ready marker."""
    legacy_path = tmp_path / "legacy.sqlite3"
    _seed_source(legacy_path, invalid_owner=True)
    before = _file_digest(legacy_path)
    source = _sqlite_engine(legacy_path, read_only=True)
    try:
        with pytest.raises(ValueError, match="Unresolved reference in oep_documents"):
            compact_archive_references(source, target_archive)
    finally:
        source.dispose()
    assert _file_digest(legacy_path) == before
    if META.metadata.bind if False else True:
        from sqlalchemy import inspect

        if inspect(target_archive).has_table(META.name):
            with target_archive.connect() as connection:
                assert connection.scalar(select(META.c.version).where(META.c.id == 1)) is None
