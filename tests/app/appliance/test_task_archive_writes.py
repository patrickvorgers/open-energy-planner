"""Canonical task persistence on ordinary profile edits."""

from datetime import timedelta

import pytest
from sqlalchemy import event, select

from open_energy_planner.appliances.cycles.service import ApplianceService
from open_energy_planner.storage.adapters.lifecycle.document_references import _replace_links
from open_energy_planner.storage.adapters.lifecycle.schema import (
    DOCUMENT_LINK_OWNERS,
    DOCUMENT_METADATA,
    DOCUMENTS,
)
from tests.app.appliance.support import ENTITY, NOW, POWER, readings
from tests.database.support.document_retention import metadata_key as document_metadata_key
from tests.database.support.reference_links import LINK_ROWS

REFERENCE = "a" * 64


@pytest.fixture
def tasks(service):
    """Retain eight independent tasks through the ordinary readiness entrypoint."""
    entities = [f"sensor.load_{index}_energy" for index in range(8)]
    service.consumers.sync(
        {
            "entities": [{"entity_id": entity, "name": entity} for entity in entities],
            "suggestions": {
                "consumers": [
                    {
                        "entity_id": entity,
                        "upstream": None,
                        "power_entity": entity.replace("_energy", "_power"),
                    }
                    for entity in entities
                ]
            },
        }
    )
    service.consumers.save(
        [{"entity_id": entity, "weather_sensitive": False} for entity in entities],
        service.consumers.version,
    )
    for entity in entities:
        service.set_manual_profile(entity, 60, 1, service.revision)
        service.configure(entity, True)
    return {
        entity: service.submit(
            entity, REFERENCE if idx == 0 else f"ready-{idx}", NOW, NOW + timedelta(hours=4), NOW
        )
        for idx, entity in enumerate(entities)
    }


def test_profile_edit_skips_unchanged_archives_with_complete_indices(service, tasks, monkeypatch):
    """An ordinary device edit checks original task documents in one indexed read."""
    entity = next(iter(tasks))
    calls, statements = [], []
    write = service.documents.write

    def track(name, value, **kwargs):
        calls.append(name)
        return write(name, value, **kwargs)

    def sql(_connection, _cursor, statement, parameters, *_):
        statements.append((statement.lower(), parameters))

    monkeypatch.setattr(service.documents, "write", track)
    event.listen(service.documents.engine, "before_cursor_execute", sql)
    try:
        service.set_manual_profile(entity, 60, 2, service.revision)
    finally:
        event.remove(service.documents.engine, "before_cursor_execute", sql)

    assert service.state["tasks"] == tasks
    assert not any(name.startswith("appliance-task-") for name in calls)
    task_keys = {f"appliance-task-{task['id']}.json" for task in tasks.values()}
    archive_checks = [
        statement
        for statement, parameters in statements
        if task_keys.intersection(parameters) and "left outer join oep_document_links" in statement
    ]
    assert len(archive_checks) == 1
    version_writes = [name for name in calls if name.startswith("appliance-device-version-")]
    assert len(version_writes) == 1
    print(f"archive writes={len(calls)}, SQL statements={len(statements)}")


def test_learning_a_new_cycle_keeps_the_admitted_task_archive(service, monkeypatch):
    """A newly measured cycle updates learning without rewriting an admitted task."""
    rows = readings()
    service.learn_history(ENTITY, POWER, rows[6:33], False, NOW)
    service.configure(ENTITY, True)
    task = service.submit(ENTITY, REFERENCE, NOW, NOW + timedelta(hours=4), NOW)
    key = f"appliance-task-{task['id']}.json"
    write = service.documents.write
    archive_writes = []
    archived = service.documents.read(key)

    def track(name, value, **kwargs):
        if name == key:
            archive_writes.append(name)
        return write(name, value, **kwargs)

    monkeypatch.setattr(service.documents, "write", track)
    service.learn_history(ENTITY, POWER, rows[45:72], False, NOW)

    [device] = service.document()["devices"]
    assert device["profile"]["samples"] == 2
    assert device["task"]["profile"] == task["profile"]
    assert service.documents.read(key) == archived
    assert archive_writes == []


@pytest.mark.parametrize("damage", ["missing", "payload", "compression", "metadata", "link"])
def test_restores_incomplete_canonical_task_atomically(service, tasks, monkeypatch, damage):
    """An incomplete task archive heals only after the surrounding state commits."""
    entity, task = next(iter(tasks.items()))
    key = f"appliance-task-{task['id']}.json"
    documents = service.documents
    archived = documents.read(key)
    document_key = (DOCUMENTS.c.namespace == "planning") & (DOCUMENTS.c.name == key)
    metadata_key = document_metadata_key(key, "planning")
    link_key = (
        (LINK_ROWS.c.owner_kind == "document")
        & (LINK_ROWS.c.owner_namespace == "planning")
        & (LINK_ROWS.c.owner_name == key)
    )
    if damage == "missing":
        documents.delete(key)
    else:
        with documents.transaction():
            connection = documents.pending.connection
            if damage in ("payload", "compression"):
                payload, encoding = (b"{}", 0) if damage == "payload" else (b"invalid", 1)
                connection.execute(
                    DOCUMENTS.update()
                    .where(document_key)
                    .values(payload=payload, encoding=encoding)
                )
            elif damage == "metadata":
                connection.execute(DOCUMENT_METADATA.delete().where(metadata_key))
            else:
                owner = connection.scalar(select(DOCUMENTS.c.id).where(document_key))
                _replace_links(connection, DOCUMENT_LINK_OWNERS.c.document_id, {owner: {REFERENCE}})

    def archive():
        with documents.engine.connect() as connection:
            return (
                connection.scalar(select(DOCUMENTS.c.payload).where(document_key)),
                connection.scalar(
                    select(DOCUMENTS.c.name)
                    .select_from(DOCUMENT_METADATA.join(DOCUMENTS))
                    .where(metadata_key)
                ),
                list(connection.scalars(select(LINK_ROWS.c.target_hash).where(link_key))),
            )

    damaged = archive()
    state = service.state
    persisted = documents.read("appliance-state.json")
    write = documents.write

    def fail_at_pointer(name, value, **kwargs):
        if name == "appliance-state.json":
            raise OSError("synthetic pointer failure")
        return write(name, value, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(documents, "write", fail_at_pointer)
        with pytest.raises(OSError, match="synthetic pointer failure"):
            service.set_manual_profile(entity, 60, 2, service.revision)
    assert archive() == damaged
    assert service.state is state
    assert ApplianceService(documents, service.consumers).state == persisted

    service.set_manual_profile(entity, 60, 2, service.revision)
    assert documents.read(key) == archived
    assert archive()[1:] == (key, [])
