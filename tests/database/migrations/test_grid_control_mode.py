"""Verify the offline grid command conversion on every supported archive backend."""

from copy import deepcopy
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from custom_components.open_energy_planner.protocol import Plan
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle import retention
from open_energy_planner.storage.adapters.lifecycle.schema import (
    ACTIVATION_CONTEXTS,
    ACTIVATIONS,
    DOCUMENT_LINKS,
    META,
    PARTS,
    PLAN_CONTEXTS,
    PLANS,
    RECORDS,
    SCHEMA,
    STATE,
    VALUES,
)
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import (
    SqlPlanRepository,
    archive_engine,
)
from open_energy_planner.storage.adapters.payloads import COMPRESSED_PREFIX, decode_payload
from script.app import convert_grid_control_mode
from script.app.convert_grid_control_mode import convert_archive, main
from tests.database.support.backends import BACKENDS
from tests.ha_contract.support.commands import command_plan

IDENTITY_TABLES = (META, STATE, ACTIVATIONS, ACTIVATION_CONTEXTS)
CONVERSION_TABLES = (PLANS, PLAN_CONTEXTS, RECORDS, PARTS, VALUES, DOCUMENT_LINKS)


def archive_rows(engine, tables):
    """Read exact ordered rows so accidental writes or leaked archive content are visible."""
    with engine.connect() as connection:
        return tuple(
            connection.execute(select(table).order_by(*table.primary_key.columns)).all()
            for table in tables
        )


@pytest.fixture(params=BACKENDS, ids=[name for name, _ in BACKENDS])
def archives(request, tmp_path):
    """Seed a disposable legacy original and a separate detached historical context."""
    _name, url = request.param
    engine = archive_engine(tmp_path, url)
    try:
        SCHEMA.drop_all(engine)
        repository = SqlPlanRepository(tmp_path, engine=engine)
        original = command_plan(datetime(2026, 11, 24, tzinfo=UTC), powers=(0, None))
        original.update(
            schema=2,
            independent_costs={"economic_cost": 1.23},
            expected_flows=[{"grid_import": 0.001, "grid_export": 0}],
            input_snapshot={"problem": {"intervals": [{"duration_h": 0.25}]}},
        )
        for step, active in zip(original["steps"], (False, True), strict=True):
            step.pop("grid_control_mode")
            step["grid_active"] = active
        historical = {**original, "plan_id": "historical"}
        with engine.begin() as connection:
            repository._write_plan(connection, historical)
        repository.state["plan"] = original
        repository.save()
        with engine.begin() as connection:
            repository._write_context(connection, {**original, "plan_id": "detached"})
        yield engine, repository, original
    finally:
        try:
            SCHEMA.drop_all(engine)
        finally:
            engine.dispose()


@pytest.mark.parametrize("plan_batch_bytes", [1, convert_grid_control_mode.PLAN_BATCH_BYTES])
def test_conversion_preserves_active_plan_original_and_detached_context(
    archives, tmp_path, monkeypatch, plan_batch_bytes
):
    """Migrate both boolean modes, preserving every other value and sharing the active plan ID."""
    engine, repository, original = archives
    monkeypatch.setattr(convert_grid_control_mode, "BATCH_SIZE", 2)
    monkeypatch.setattr(convert_grid_control_mode, "PLAN_BATCH_BYTES", plan_batch_bytes)
    old_context = repository.get_context("detached")
    identities = archive_rows(engine, IDENTITY_TABLES)
    old_contents = archive_rows(engine, CONVERSION_TABLES)
    assert convert_archive(engine) == (2, 3)
    assert archive_rows(engine, IDENTITY_TABLES) == identities
    assert archive_rows(engine, CONVERSION_TABLES) == old_contents
    assert convert_archive(engine, apply=True) == (2, 3)
    new_contents = archive_rows(engine, CONVERSION_TABLES)
    assert convert_archive(engine, apply=True) == (0, 0)
    assert archive_rows(engine, IDENTITY_TABLES) == identities
    assert archive_rows(engine, CONVERSION_TABLES) == new_contents
    expected = deepcopy(original)
    expected["schema"] = 3
    for step, mode in zip(expected["steps"], ("inactive", "zero_grid"), strict=True):
        del step["grid_active"]
        step["grid_control_mode"] = mode
    reopened = SqlPlanRepository(tmp_path, engine=engine)
    assert reopened.state["plan"] == expected
    assert reopened.get_plan(original["plan_id"]) == expected
    historical = reopened.get_plan("historical")
    assert historical == {**expected, "plan_id": "historical"}
    assert [step.command.grid_control_mode for step in Plan.parse(expected, "demo-1").steps] == [
        "inactive",
        "zero_grid",
    ]
    assert [step.command.grid_control_mode for step in Plan.parse(historical, "demo-1").steps] == [
        "inactive",
        "zero_grid",
    ]
    assert reopened.get_context("detached") == {**old_context, "steps": expected["steps"]}


def test_invalid_context_rolls_back_plan_record_replacement(archives, monkeypatch):
    """A late context failure rolls back both replaced pages and inserted archive content."""
    engine, repository, original = archives
    monkeypatch.setattr(convert_grid_control_mode, "BATCH_SIZE", 2)
    with engine.begin() as connection:
        repository._write_plan(connection, {**original, "plan_id": "extra-a"})
        repository._write_plan(connection, {**original, "plan_id": "extra-b"})
        connection.execute(
            PLAN_CONTEXTS.update()
            .where(PLAN_CONTEXTS.c.plan_id == "historical")
            .values(payload_hash="0" * 64)
        )
    tables = (*IDENTITY_TABLES, *CONVERSION_TABLES)
    before = archive_rows(engine, tables)
    with pytest.raises(ValueError, match="context integrity"):
        convert_archive(engine, apply=True)
    assert archive_rows(engine, tables) == before
    assert repository.get_plan(original["plan_id"]) == original


def test_offline_conversion_reads_recompressed_legacy_contexts(archives, monkeypatch):
    """Legacy plain contexts survive bounded compression and verified mode conversion."""
    engine, repository, original = archives
    identities = ("legacy-a", "legacy-b")
    tariff = {"label": "Zón tarief " * 600}
    compressed = {}
    with engine.begin() as connection:
        for identity in identities:
            repository._write_context(
                connection,
                {
                    **original,
                    "plan_id": identity,
                    "input_snapshot": {**original["input_snapshot"], "tariff_evidence": tariff},
                },
            )
            context = PLAN_CONTEXTS.c.plan_id == identity
            payload = connection.scalar(select(PLAN_CONTEXTS.c.payload).where(context))
            assert payload.startswith(COMPRESSED_PREFIX)
            compressed[identity] = payload
            connection.execute(
                PLAN_CONTEXTS.update().where(context).values(payload=decode_payload(payload))
            )

    documents = SqlDocuments(engine, "savings")
    completed = [
        table.name
        for table in SCHEMA.sorted_tables
        if table is not PLAN_CONTEXTS and "payload" in table.c
    ]
    documents.write(
        "compression.json", {"table": PLAN_CONTEXTS.name, "after": None, "completed": completed}
    )
    monkeypatch.setattr(retention, "COMPRESSION_BATCH_ROWS", 1)
    assert [retention.recompress(documents) for _ in range(3)] == [1, 1, 0]
    with engine.connect() as connection:
        rows = connection.execute(
            select(PLAN_CONTEXTS.c.plan_id, PLAN_CONTEXTS.c.payload).where(
                PLAN_CONTEXTS.c.plan_id.in_(identities)
            )
        ).all()
        assert dict(rows) == compressed

    tables = (*IDENTITY_TABLES, *CONVERSION_TABLES)
    before = archive_rows(engine, tables)
    assert convert_archive(engine) == (2, 5)
    assert archive_rows(engine, tables) == before

    damaged = PLAN_CONTEXTS.c.plan_id == identities[-1]
    with engine.begin() as connection:
        connection.execute(
            PLAN_CONTEXTS.update().where(damaged).values(payload=COMPRESSED_PREFIX + "AAAA")
        )
    corrupt = archive_rows(engine, tables)
    with pytest.raises(ValueError, match="Stored JSON compression is invalid"):
        convert_archive(engine, apply=True)
    assert archive_rows(engine, tables) == corrupt
    with engine.begin() as connection:
        connection.execute(
            PLAN_CONTEXTS.update().where(damaged).values(payload=compressed[identities[-1]])
        )

    assert convert_archive(engine, apply=True) == (2, 5)
    after = archive_rows(engine, tables)
    assert convert_archive(engine, apply=True) == (0, 0)
    assert archive_rows(engine, tables) == after
    assert after[: len(IDENTITY_TABLES)] == before[: len(IDENTITY_TABLES)]
    expected = deepcopy(original)
    expected["schema"] = 3
    for step, mode in zip(expected["steps"], ("inactive", "zero_grid"), strict=True):
        del step["grid_active"]
        step["grid_control_mode"] = mode

    assert repository.get_plan(original["plan_id"]) == expected
    for identity in identities:
        context = repository.get_context(identity)
        assert context["steps"] == expected["steps"]
        assert context["input_snapshot"] == {
            **original["input_snapshot"],
            "tariff_evidence": tariff,
        }


def test_missing_cli_binding_does_not_create_an_archive(tmp_path):
    """A wrong directory fails without silently converting or creating an empty SQLite archive."""
    with pytest.raises(SystemExit) as failure:
        main([str(tmp_path), "--apply"])
    assert failure.value.code == 1
    assert not (tmp_path / "archive.sqlite3").exists()
