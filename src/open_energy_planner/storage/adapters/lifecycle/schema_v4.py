"""Rebuild explicit document dependencies without changing retained archive payloads."""

import json
from collections import defaultdict
from itertools import groupby

from sqlalchemy import Column, MetaData, Table, func, select

from open_energy_planner.storage.adapters.forecast_blocks import dependency_manifest
from open_energy_planner.storage.adapters.payloads import unpack_binary_payload
from open_energy_planner.storage.document_reference import (
    accuracy_capture_references,
    demand_component_references,
    forecast_evidence_references,
    plan_value_references,
    quality_candidate_references,
    selection_capture_references,
    solar_assessment_references,
    solar_day_references,
    solar_forecast_references,
    solar_training_references,
    solar_training_report_references,
    versioned_references,
)

from .compact_types import ArchiveDigest
from .document_references import _replace_links, reference_keys
from .schema import (
    ARCHIVE_ID,
    DOCUMENT_LINK_OWNERS,
    DOCUMENT_LINK_TARGETS,
    DOCUMENT_LINKS,
    DOCUMENT_METADATA,
    DOCUMENTS,
    PART_FIELDS,
    PARTS,
    VALUES,
)
from .schema_progress import SchemaPhase, report_schema_progress
from .schema_storage import mark_storage_release

PAGE_ROWS = 128
STAGED_DOCUMENT_LINKS = Table(
    "oep_explicit_links_stage",
    MetaData(),
    Column("owner", ARCHIVE_ID, primary_key=True),
    Column("target", ArchiveDigest(), primary_key=True),
    prefixes=["TEMPORARY"],
    mysql_engine="InnoDB",
    mariadb_engine="InnoDB",
)


def _accuracy_or_quality(name, body):
    """Resolve the version fields that participate in an original comparison."""
    if name.startswith(("accuracy-pending-", "accuracy-day-")):
        return accuracy_capture_references(body)
    if name.startswith("quality-day-"):
        return forecast_evidence_references((body["context"] or {}).get("input_snapshot", {}))
    if name.startswith("quality-components-"):
        return demand_component_references(body).union(_legacy_demand_parameters(body))
    if name.startswith(("forecast-", "consumer-forecast-")):
        return _legacy_demand_parameters(body)
    return versioned_references("demand", "daily-models", (body["reference"],))


def _legacy_demand_parameters(body):
    """Keep archived coefficients formerly used to replay a demand forecast."""
    for data in (body, body.get("components") or {}):
        parameters = data.get("model_parameters")
        if isinstance(parameters, dict) and "reference" in parameters:
            yield from versioned_references(
                "demand", "model-parameters", (parameters["reference"],)
            )


def _solar_report_references(name, body):
    """Recognize the archived solar report formats that name expiring documents."""
    if name.startswith("training-current-"):
        return solar_training_references(body)
    if name.startswith("historical-assessment-current-"):
        return versioned_references("solar", "historical-assessment", (body,))
    if name.startswith("historical-assessment-"):
        return solar_assessment_references(body)
    if name.startswith("source-day-"):
        return solar_day_references(body)
    if name.startswith("ml-training-"):
        return solar_training_report_references(body)
    return solar_forecast_references(body)


def _document_refs(namespace, name, body):
    """Use versioned document contracts, without a search through arbitrary JSON fields."""
    if name.startswith("quality-candidates-"):
        return quality_candidate_references(namespace, body)
    if namespace == "planning":
        return selection_capture_references(body)
    if namespace == "solar":
        return _solar_report_references(name, body)
    return _accuracy_or_quality(name, body)


def _is_reference_format(namespace, name):
    """Select the supported source shapes for the expiring document catalogue."""
    if namespace == "planning":
        return name.startswith("model-capture-")
    if namespace == "solar":
        return name.startswith(
            (
                "training-current-",
                "historical-assessment-",
                "forecast-",
                "quality-candidates-",
                "source-day-",
                "ml-training-",
            )
        )
    return namespace == "demand" and name.startswith(
        (
            "daily-training-",
            "accuracy-pending-",
            "accuracy-day-",
            "quality-day-",
            "quality-components-",
            "quality-candidates-",
            "forecast-",
            "consumer-forecast-",
        )
    )


def _pages(connection, select_rows, key):
    """Close each bounded query before decoding related blocks or issuing a write."""
    cursor = 0
    while page := connection.execute(
        select_rows.where(key > cursor).order_by(key).limit(PAGE_ROWS)
    ).all():
        yield page
        cursor = page[-1][0]


def _stage_documents(connection):
    """Read dependency fields without loading unchanged forecast series and model blocks."""
    columns = DOCUMENTS.c
    query = select(columns.id, columns.namespace, columns.name, columns.payload, columns.encoding)
    total = connection.scalar(select(func.count()).select_from(DOCUMENTS))
    done = 0
    for page in _pages(connection, query, columns.id):
        recognized = [row for row in page if _is_reference_format(row.namespace, row.name)]
        known_ids = {row.id for row in recognized}
        _check_unknown_owners(connection, [row for row in page if row.id not in known_ids])
        entries = []
        for row in recognized:
            try:
                body = dependency_manifest(
                    unpack_binary_payload(row.encoding, row.payload).decode()
                )
                keys = reference_keys(_document_refs(row.namespace, row.name, body))
            except (KeyError, TypeError, ValueError, AttributeError) as error:
                raise ValueError(
                    f"Unsupported dependency format for {row.namespace}/{row.name}"
                ) from error
            entries.extend({"owner": row.id, "target": key} for key in sorted(keys))
        if entries:
            connection.execute(STAGED_DOCUMENT_LINKS.insert(), entries)
        done += len(page)
        report_schema_progress(SchemaPhase.INDEXING, done=done, total=total)


def _check_unknown_owners(connection, rows):
    """Refuse an unknown format if its legacy index claims a retained dependency."""
    namespaces = {row.id: row.namespace for row in rows}
    if not namespaces:
        return
    owners = DOCUMENT_LINK_OWNERS.c
    metadata = DOCUMENT_METADATA.c
    targets = DOCUMENT_LINK_TARGETS.c
    unresolved = connection.scalar(
        select(owners.document_id)
        .select_from(DOCUMENT_LINK_OWNERS.join(DOCUMENT_LINKS).join(DOCUMENT_LINK_TARGETS))
        .where(
            owners.document_id.in_(namespaces),
            select(metadata.document_id)
            .where(metadata.identity == targets.target_hash, metadata.kind.is_not(None))
            .exists(),
        )
        .limit(1)
    )
    if unresolved is not None:
        raise ValueError(
            f"Unrecognized {namespaces[unresolved]} archive document dependency format"
        )


def _stage_plan_values(connection):
    """Resolve explicit forecast evidence fields of plans that remain in the archive."""
    value = VALUES.c
    fields = PART_FIELDS.c
    query = select(value.id, value.payload, value.encoding).where(
        select(PARTS.c.value_ref)
        .join(PART_FIELDS, PARTS.c.field == fields.id)
        .where(
            PARTS.c.value_ref == value.id,
            fields.identity.in_(("demand_evidence", "solar_evidence")),
        )
        .exists()
    )
    for page in _pages(connection, query, value.id):
        contexts = defaultdict(set)
        for value_id, field in connection.execute(
            select(PARTS.c.value_ref, fields.identity)
            .join(PART_FIELDS, PARTS.c.field == fields.id)
            .where(
                PARTS.c.value_ref.in_([row.id for row in page]),
                fields.identity.in_(("demand_evidence", "solar_evidence")),
            )
            .distinct()
        ):
            contexts[value_id].add(field)
        entries = []
        for row in page:
            body = json.loads(unpack_binary_payload(row.encoding, row.payload))
            keys = reference_keys(
                reference
                for field in contexts[row.id]
                for reference in plan_value_references(field, body)
            )
            entries.extend({"owner": -row.id, "target": key} for key in sorted(keys))
        if entries:
            connection.execute(STAGED_DOCUMENT_LINKS.insert(), entries)


def _stage_rows(connection):
    """Page by complete owner sets, including sources with many outgoing dependencies."""
    stage = STAGED_DOCUMENT_LINKS.c
    cursor = None
    while True:
        owners = select(stage.owner).distinct().order_by(stage.owner).limit(PAGE_ROWS)
        if cursor is not None:
            owners = owners.where(stage.owner > cursor)
        ids = connection.scalars(owners).all()
        if not ids:
            return
        rows = connection.execute(
            select(stage.owner, stage.target).where(stage.owner.in_(ids)).order_by(stage.owner)
        ).all()
        yield {
            owner: {row.target for row in group}
            for owner, group in groupby(rows, lambda row: row.owner)
        }
        cursor = ids[-1]


def _active_rows(connection, owners):
    """Read the actual replacement edges, resolving their compact dictionary IDs."""
    source = DOCUMENT_LINK_OWNERS.c
    active = defaultdict(set)
    for column, sign in ((source.document_id, 1), (source.value_id, -1)):
        ids = [sign * owner for owner in owners if sign * owner > 0]
        for owner, key in connection.execute(
            select(column, DOCUMENT_LINK_TARGETS.c.target_hash)
            .select_from(DOCUMENT_LINK_OWNERS.join(DOCUMENT_LINKS).join(DOCUMENT_LINK_TARGETS))
            .where(column.in_(ids))
        ):
            active[sign * owner].add(key)
    return active


def _activate(connection):
    """Swap validated index data by DML, so version and edges roll back together on every backend."""
    for table in (DOCUMENT_LINKS, DOCUMENT_LINK_OWNERS, DOCUMENT_LINK_TARGETS):
        connection.execute(table.delete())
    verified = 0
    total = connection.scalar(select(func.count()).select_from(STAGED_DOCUMENT_LINKS))
    for rows in _stage_rows(connection):
        for column, sign in (
            (DOCUMENT_LINK_OWNERS.c.document_id, 1),
            (DOCUMENT_LINK_OWNERS.c.value_id, -1),
        ):
            _replace_links(
                connection,
                column,
                {sign * owner: keys for owner, keys in rows.items() if sign * owner > 0},
            )
        if _active_rows(connection, rows) != rows:
            raise ValueError("Explicit document link verification failed")
        verified += sum(map(len, rows.values()))
        report_schema_progress(SchemaPhase.VERIFYING, done=verified, total=total)
    if (
        verified != total
        or connection.scalar(select(func.count()).select_from(DOCUMENT_LINKS)) != total
    ):
        raise ValueError("Explicit document link count verification failed")


def convert_document_links(connection):
    """Build and verify a parallel index, then record SQLite compaction with the cutover."""
    STAGED_DOCUMENT_LINKS.create(connection)
    try:
        _stage_documents(connection)
        report_schema_progress(SchemaPhase.INDEXING_PLANS)
        _stage_plan_values(connection)
        report_schema_progress(SchemaPhase.REPLACING_INDEX)
        _activate(connection)
        mark_storage_release(connection)
    finally:
        command = (
            "DROP TEMPORARY TABLE"
            if connection.dialect.name in {"mysql", "mariadb"}
            else "DROP TABLE"
        )
        connection.exec_driver_sql(f"{command} {STAGED_DOCUMENT_LINKS.name}")
