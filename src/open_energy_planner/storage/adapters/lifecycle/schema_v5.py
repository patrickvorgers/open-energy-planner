"""Convert archived appliance snapshots without changing their identities."""

import json

from sqlalchemy import func, or_, select

from open_energy_planner.storage.adapters.appliance_snapshots import (
    CURRENT_APPLIANCE_STATE,
    NAMESPACE,
    is_appliance_snapshot,
    snapshot_json,
)
from open_energy_planner.storage.adapters.payloads import unpack_binary_payload

from .schema import DOCUMENTS
from .schema_progress import SchemaPhase, report_schema_progress
from .schema_storage import prepare_storage_release

BATCH_ROWS = 128


def appliance_snapshot_rows():
    """Limit scans to current state and possible historical names."""
    return select(DOCUMENTS).where(
        DOCUMENTS.c.namespace == NAMESPACE,
        or_(
            DOCUMENTS.c.name == CURRENT_APPLIANCE_STATE,
            DOCUMENTS.c.name.startswith("appliance-state-"),
        ),
    )


def _convert_snapshot(documents, row):
    """Preserve original identity, age and any pre-existing explicit outgoing links."""
    if not is_appliance_snapshot(row.namespace, row.name):
        return
    try:
        body = json.loads(unpack_binary_payload(row.encoding, row.payload))
        previous_links = documents._indexed_payloads((row.name,)).get(row.name, ("", set()))[1]
        documents.write_appliance_snapshot(row.name, body, preserve=previous_links)
        if snapshot_json(documents.read(row.name)) != snapshot_json(body):
            raise ValueError("Reconstructed content differs")
    except (ValueError, KeyError, TypeError) as error:
        raise ValueError(f"Unable to convert appliance snapshot {row.name}: {error}") from error


def convert_appliance_snapshots(connection):
    """Reuse the archive transaction while validating every converted original."""
    from open_energy_planner.storage.adapters.documents import SqlDocuments

    documents = SqlDocuments(connection.engine, NAMESPACE)
    query = appliance_snapshot_rows()
    # Count the scan rows, including Recorder captures that only need classification.
    total = connection.scalar(select(func.count()).select_from(query.subquery()))
    if not total:
        return
    prepare_storage_release(connection)
    done = cursor = 0
    report_schema_progress(SchemaPhase.CONVERTING, done=done, total=total)
    documents.pending.connection = connection
    try:
        while rows := connection.execute(
            query.where(DOCUMENTS.c.id > cursor).order_by(DOCUMENTS.c.id).limit(BATCH_ROWS)
        ).all():
            for row in rows:
                _convert_snapshot(documents, row)
            cursor = rows[-1].id
            done += len(rows)
            report_schema_progress(SchemaPhase.CONVERTING, done=done, total=total)
    finally:
        documents.pending.connection = None
