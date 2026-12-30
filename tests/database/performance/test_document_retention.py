"""Large forecast archives use bounded, payload-free indexed expiry."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, select

from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.archive_ids import next_archive_id
from open_energy_planner.storage.adapters.lifecycle.document_retention import maintain_documents
from open_energy_planner.storage.adapters.lifecycle.retention import collect_blocks, stamp, thin
from open_energy_planner.storage.adapters.lifecycle.schema import (
    DOCUMENT_METADATA,
    DOCUMENTS,
    PLANS,
)
from open_energy_planner.storage.document_reference import versioned_document, versioned_references
from tests.database.support.backends import BACKENDS
from tests.database.support.document_retention import metadata_key as document_metadata_key
from tests.database.support.document_retention import seed_orphan_plan_values
from tests.database.support.forecast_blocks import forecast

NOW = datetime(2026, 5, 1, 12, tzinfo=UTC)


def test_steady_state_expiry_never_loads_large_forecast_or_unrelated_archive_bodies(
    settlement, monkeypatch, record_testsuite_property
):
    """A 160-forecast and 400-large-root archive expires one bounded batch with only its small cursor decoded."""
    _runtime, _store, maintenance, engine, _plans = settlement
    solar, unrelated = SqlDocuments(engine, "solar"), SqlDocuments(engine, "contracts")
    padding = "synthetic archived forecast evidence " * 2048
    steps = forecast(0, 24)["forecast"]["steps"]
    for index in range(160):
        identity = f"{index:064x}"
        solar.write(
            f"forecast-{identity}.json", {"version": identity, "detail": padding, "steps": steps}
        )
    for index in range(400):
        unrelated.write(f"unrelated-{index:04}.json", {"configuration": padding})
    with engine.begin() as connection:
        connection.execute(
            DOCUMENT_METADATA.update()
            .where(document_metadata_key(namespace="solar"))
            .values(created_at=(NOW - timedelta(days=31)).isoformat(timespec="microseconds"))
        )
    maintenance.write("archive-retention.json", {"stage": "complete", "after": None})
    decoded, statements = [], []
    from open_energy_planner.storage.adapters import documents as document_adapter

    original_decode = document_adapter.unpack_binary_payload

    def decode_small_progress(encoding, payload):
        """Count decoded bytes and reject accidental reconstruction of the large retained documents."""
        value = original_decode(encoding, payload)
        decoded.append(len(value))
        assert len(value) < 2048
        return value

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        """Observe physical statements instead of implementation helper call counts."""
        statements.append(statement)

    monkeypatch.setattr(document_adapter, "unpack_binary_payload", decode_small_progress)
    event.listen(engine, "before_cursor_execute", capture)
    try:
        removed = maintain_documents(maintenance, NOW)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert removed == 128
    assert len(decoded) == 1
    assert len(statements) <= 40, len(statements)
    payload_reads = [
        statement
        for statement in statements
        if statement.lstrip().upper().startswith("SELECT") and "oep_documents.payload" in statement
    ]
    assert len(payload_reads) == 1
    assert sum(solar.exists(f"forecast-{index:064x}.json") for index in range(160)) == 32
    record_testsuite_property("document_retention_statements", len(statements))
    record_testsuite_property("document_retention_decoded_bytes", sum(decoded))


def seed_metadata(connection, rows):
    """Build matching catalogue and metadata rows without per-document writes."""
    first = next_archive_id(connection, DOCUMENTS)
    connection.execute(
        DOCUMENTS.insert(),
        [
            {
                "id": document_id,
                "namespace": row.pop("namespace"),
                "name": row.pop("name"),
                "payload": b"null",
            }
            for document_id, row in enumerate(rows, first)
        ],
    )
    connection.execute(
        DOCUMENT_METADATA.insert(),
        [{"document_id": document_id, **row} for document_id, row in enumerate(rows, first)],
    )


def seed_sqlite_expiry_page(engine, solar, old, young, protected):
    """Write a protected page before a later old page and leave unrelated index history."""
    for index in range(256):
        identity = f"{index:064x}"
        solar.write(f"forecast-{identity}.json", {"version": identity})
    solar.write(
        "quality-day-frozen.json",
        {},
        references=versioned_references("solar", "forecast", protected),
    )
    with engine.begin() as connection:
        connection.execute(
            DOCUMENT_METADATA.update()
            .where(DOCUMENT_METADATA.c.kind == "forecast")
            .values(created_at=old)
        )
    with engine.begin() as connection:
        seed_metadata(
            connection,
            [
                {
                    "namespace": "contracts",
                    "name": f"root-{index:05}.json",
                    "created_at": old,
                    "identity": None,
                    "kind": None,
                }
                for index in range(20000)
            ]
            + [
                {
                    "namespace": "solar",
                    "name": f"forecast-{index + 100000:064x}.json",
                    "created_at": young,
                    "identity": f"{index + 100000:064x}",
                    "kind": "forecast",
                }
                for index in range(20000)
            ],
        )


def _assert_protected_forecasts_exist(engine, protected):
    """Verify every protected solar forecast document remains archived."""
    with engine.connect() as connection:
        existing = set(
            connection.scalars(
                select(DOCUMENTS.c.name).where(
                    DOCUMENTS.c.namespace == "solar",
                    DOCUMENTS.c.name.in_([f"forecast-{item}.json" for item in protected]),
                )
            )
        )
    assert existing == {f"forecast-{item}.json" for item in protected}


@pytest.mark.parametrize(
    "settlement", [backend for backend in BACKENDS if backend[0] == "sqlite"], indirect=True
)
def test_expiry_seeks_index_ranges_despite_many_old_roots_and_young_forecasts(
    settlement, record_testsuite_property
):
    """SQLite VM work stays bounded across cursor restart with 40,000 irrelevant metadata rows."""
    _runtime, _store, maintenance, engine, _plans = settlement
    solar = SqlDocuments(engine, "solar")
    old = (NOW - timedelta(days=31)).isoformat(timespec="microseconds")
    young = NOW.isoformat(timespec="microseconds")
    protected = [f"{index:064x}" for index in range(128)]
    seed_sqlite_expiry_page(engine, solar, old, young, protected)
    with engine.connect() as connection:
        last_id = connection.scalar(
            select(DOCUMENTS.c.id).where(DOCUMENTS.c.name == f"forecast-{255:064x}.json")
        )
    counts, plans, handles = [], [], set()
    costs = {}

    def observe(_connection, cursor, statement, parameters, _context, _many):
        """Count actual SQLite instructions and inspect the production candidate-selection plan."""
        raw = cursor.connection

        def tick():
            costs[statement] = costs.get(statement, 0) + 100
            counts.append(100)
            return 0

        raw.set_progress_handler(tick, 100)
        handles.add(raw)
        if (
            statement.lstrip().upper().startswith("SELECT")
            and "oep_document_metadata.kind =" in statement
        ):
            probe = raw.cursor()
            try:
                plans.append(
                    probe.execute("EXPLAIN QUERY PLAN " + statement, parameters).fetchall()
                )
            finally:
                probe.close()

    event.listen(engine, "before_cursor_execute", observe)
    try:
        assert maintain_documents(maintenance, NOW) == 0
        first_steps = sum(counts)
        cursor = maintenance.read("archive-retention.json")["after"]
        assert len(cursor) == 3 and cursor[0] == "forecast"
        with engine.begin() as connection:
            seed_metadata(
                connection,
                [
                    {
                        "namespace": "demand",
                        "name": f"forecast-{index + 200000:064x}.json",
                        "created_at": old,
                        "identity": f"{index + 200000:064x}",
                        "kind": "forecast",
                    }
                    for index in range(20000)
                ],
            )
        counts.clear()
        reopened = SqlDocuments(engine, "savings")
        assert maintain_documents(reopened, NOW) == 128
        second_steps = sum(counts)
        assert reopened.read("archive-retention.json")["after"] == [
            "forecast",
            old,
            last_id,
        ]
    finally:
        event.remove(engine, "before_cursor_execute", observe)
        for handle in handles:
            handle.set_progress_handler(None, 0)
    assert plans
    for plan in plans:
        detail = " ".join(row[3] for row in plan)
        assert "SEARCH oep_document_metadata USING INDEX oep_document_expiry" in detail
        assert "TEMP B-TREE" not in detail
    assert max(first_steps, second_steps) < 100000, sorted(costs.items(), key=lambda row: -row[1])[
        :3
    ]
    _assert_protected_forecasts_exist(engine, protected)
    record_testsuite_property("document_retention_first_page_vm_steps", first_steps)
    record_testsuite_property("document_retention_resumed_page_vm_steps", second_steps)


def _mysql_expiry_metadata_rows(offset, count, old, identity):
    """Build matching solar metadata rows for MySQL expiry resume coverage."""
    return [
        {
            "namespace": "solar",
            "name": f"forecast-{index + offset:064x}.json",
            "created_at": old,
            "identity": f"{index + offset:064x}" if identity else None,
            "kind": "forecast" if identity else None,
        }
        for index in range(count)
    ]


def _mysql_metadata_plan(plans):
    """Find the metadata table access plan in parsed MySQL EXPLAIN JSON."""
    pending = [plans[0]]
    tables = []
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            if "used_key_parts" in value:
                tables.append(value)
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return next(item for item in tables if item["table_name"] == "oep_document_metadata")


@pytest.mark.parametrize(
    "settlement", [backend for backend in BACKENDS if backend[0] == "mysql"], indirect=True
)
def test_mysql_resumed_expiry_uses_full_scalar_composite_index_range(
    settlement, record_testsuite_property
):
    """MySQL seeks beyond twenty thousand earlier same-age keys using all three expiry index parts."""
    _runtime, _store, maintenance, engine, _plans = settlement
    solar = SqlDocuments(engine, "solar")
    old = (NOW - timedelta(days=31)).isoformat(timespec="microseconds")
    with engine.begin() as connection:
        connection.execute(
            DOCUMENT_METADATA.update()
            .where(DOCUMENT_METADATA.c.kind == "forecast")
            .values(created_at=old)
        )
        seed_metadata(connection, _mysql_expiry_metadata_rows(0, 20000, old, True))
    with engine.begin() as connection:
        seed_metadata(connection, _mysql_expiry_metadata_rows(26000, 20000, old, False))
    with engine.connect() as connection:
        last_old = connection.scalar(
            select(DOCUMENTS.c.id).where(DOCUMENTS.c.name == f"forecast-{19999:064x}.json")
        )
    for index in range(128):
        identity = f"{index + 60000:064x}"
        solar.write(f"forecast-{identity}.json", {"version": identity})
    with engine.begin() as connection:
        connection.execute(
            DOCUMENT_METADATA.update()
            .where(DOCUMENT_METADATA.c.kind == "forecast")
            .values(created_at=old)
        )
    maintenance.write(
        "archive-retention.json", {"stage": "complete", "after": ["forecast", old, last_old]}
    )
    plans = []

    def explain(_connection, cursor, statement, parameters, _context, _many):
        """Inspect the exact production keyset query with the server's optimizer."""
        if (
            statement.lstrip().upper().startswith("SELECT")
            and "oep_document_metadata.kind =" in statement
        ):
            probe = cursor.connection.cursor()
            try:
                probe.execute("EXPLAIN FORMAT=JSON " + statement, parameters)
                plans.append(json.loads(probe.fetchone()[0]))
            finally:
                probe.close()

    event.listen(engine, "before_cursor_execute", explain)
    try:
        assert maintain_documents(maintenance, NOW) == 128
    finally:
        event.remove(engine, "before_cursor_execute", explain)
    assert plans
    table = _mysql_metadata_plan(plans)
    assert table["key"] == "oep_document_expiry"
    assert table["access_type"] == "range"
    assert table["used_key_parts"] == ["kind", "created_at", "document_id"]
    assert table["rows_examined_per_scan"] < 512
    record_testsuite_property(
        "document_retention_mysql_resume_estimated_rows", table["rows_examined_per_scan"]
    )


def test_collecting_a_full_leaf_page_releases_links_in_one_statement(settlement):
    """Garbage collection releases every owner in a page without per-leaf deletes."""
    _runtime, _store, maintenance, engine, _plans = settlement
    seed_orphan_plan_values(engine, 128, (versioned_document("solar", "forecast", "a" * 64),))

    deletes = []

    def count_link_deletes(statement, parameters, **_unused):
        """Count DBAPI operations and the number of owner IDs in each delete."""
        if " ".join(statement.upper().split()).startswith("DELETE FROM OEP_DOCUMENT_LINKS"):
            deletes.append(len(parameters))

    event.listen(engine, "before_cursor_execute", count_link_deletes, named=True)
    try:
        with maintenance.transaction():
            assert collect_blocks(maintenance.pending.connection) == 128
    finally:
        event.remove(engine, "before_cursor_execute", count_link_deletes)
    assert deletes == [128]


def test_plan_thinning_checks_distinct_buckets_in_one_round_trip(settlement):
    """Resume after an earlier survivor and keep the first original in each of twelve quarters."""
    _runtime, _store, maintenance, engine, plans = settlement
    original = plans.get_plan("original-plan")
    start = NOW - timedelta(days=2)
    keepers, extras = [], []
    for quarter in range(12):
        generated = start + timedelta(minutes=15 * quarter)
        keeper, extra = f"anchor-{quarter:02}", f"extra-{quarter:02}"
        keepers.append(keeper)
        extras.append(extra)
        later = generated + timedelta(minutes=quarter % 2)
        for identity, instant in ((keeper, generated), (extra, later)):
            plans.state["plan"] = {
                **original,
                "plan_id": identity,
                "generated_at": instant.isoformat(),
            }
            plans.save()
    plans.state["plan"] = {**original, "plan_id": "still-active", "generated_at": NOW.isoformat()}
    plans.save()
    maintenance.write("retention.json", {"after": [stamp(start), keepers[0]]})

    reads = []

    def count_bucket_reads(statement, **_unused):
        """Count actual chronology range reads without depending on the bound values."""
        if f"{PLANS.name}.generated_at >=" in statement:
            reads.append(statement)

    event.listen(engine, "before_cursor_execute", count_bucket_reads, named=True)
    try:
        assert thin(maintenance, NOW, "UTC") == 12
    finally:
        event.remove(engine, "before_cursor_execute", count_bucket_reads)

    assert len(reads) == 1
    assert all(plans.get_plan(identity) is not None for identity in keepers)
    assert all(plans.get_plan(identity) is None for identity in extras)
    assert plans.state["plan"]["plan_id"] == "still-active"
