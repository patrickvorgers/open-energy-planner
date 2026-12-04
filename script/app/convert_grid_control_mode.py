"""One-off offline conversion of stored grid commands to the schema-3 plan contract."""

import argparse
import json
from itertools import batched
from pathlib import Path

from sqlalchemy import bindparam, case, inspect, select
from sqlalchemy.exc import SQLAlchemyError

from open_energy_planner.storage.adapters.lifecycle.document_references import index_plan_values
from open_energy_planner.storage.adapters.lifecycle.schema import (
    META,
    PARTS,
    PLAN_CONTEXTS,
    PLANS,
    RECORDS,
    STATE,
    VALUES,
)
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import (
    SCHEMA_VERSION,
    STATE_KEY,
    SqlPlanRepository,
    archive_engine,
    canonical,
    digest,
)
from open_energy_planner.storage.adapters.lifecycle.transactions import lifecycle_transaction
from open_energy_planner.storage.adapters.payloads import decode_payload, encode_payload

BATCH_SIZE = 32
PLAN_BATCH_BYTES = 8 * 1024 * 1024
LOOKUP_BATCH_SIZE = 128


def _pages(connection, table, *columns):
    """Read bounded pages without an open result cursor during writes to the same table."""
    previous = None
    while True:
        query = select(table.c.plan_id, *columns).order_by(table.c.plan_id).limit(BATCH_SIZE)
        if previous is not None:
            query = query.where(table.c.plan_id > previous)
        rows = connection.execute(query).mappings().all()
        if not rows:
            return
        yield rows
        previous = rows[-1]["plan_id"]


def _convert_grid_step(step, schema):
    """Apply one legacy command or verify the stored current command."""
    if "grid_active" in step:
        active = step.pop("grid_active")
        if type(active) is not bool or "grid_control_mode" in step:
            raise ValueError("Invalid or conflicting archived grid modes")
        step["grid_control_mode"] = "zero_grid" if active else "inactive"
        return True
    if ("grid_control_mode" in step or schema in (2, 3)) and step.get("grid_control_mode") not in (
        "zero_grid",
        "inactive",
    ):
        raise ValueError("Invalid or missing archived grid mode")
    return False


def _convert(document):
    """Rewrite the old boolean in place, preserving all other step and document fields."""
    changed = False
    schema = document.get("schema")
    for step in document.get("steps", []):
        changed |= _convert_grid_step(step, schema)
    if schema == 2:
        document["schema"] = 3
        return True
    return changed


def convert_archive(engine, *, apply=False):
    """Verify and count affected documents, optionally replacing them atomically by identity.

    Run with all app writers stopped. Reuse the archive codec and keep original
    publication IDs, state and activations. Rehash changed records and detached
    context payloads, then verify through the same storage reader before commit.
    """
    with lifecycle_transaction(engine) as connection:
        if (
            connection.scalar(select(META.c.version).where(META.c.id == STATE_KEY))
            != SCHEMA_VERSION
            or connection.scalar(select(STATE.c.id).where(STATE.c.id == STATE_KEY)) is None
        ):
            raise ValueError("Unsupported archive metadata or missing active state")
        plans = _convert_plan_records(connection, apply=apply)
        contexts = _convert_plan_contexts(connection, apply=apply)
        return plans, contexts


def _converted_plans(connection, page):
    """Check every original against its publication identity before converting its steps."""
    for row in page:
        plan = SqlPlanRepository._read_record(connection, row["record_ref"], {})
        if plan.get("plan_id") != row["plan_id"]:
            raise ValueError("Archived plan identity mismatch")
        if _convert(plan):
            yield plan


def _plan_batches(plans):
    """Bound retained plan bodies without rejecting a previously supported large plan."""
    batch, total = [], 0
    for plan in plans:
        size = len(canonical(plan))
        if batch and total + size > PLAN_BATCH_BYTES:
            yield batch
            batch, total = [], 0
        batch.append(plan)
        total += size
    if batch:
        yield batch


def _missing_hashes(connection, table, hashes):
    """Keep lookup bind counts bounded even when a plan has many fields."""
    missing = set(hashes)
    for keys in batched(sorted(missing), LOOKUP_BATCH_SIZE):
        missing.difference_update(
            connection.scalars(select(table.c.digest).where(table.c.digest.in_(keys)))
        )
    return missing


def _store_plan_batch(connection, plans):
    """Write shared canonical plan content and reference indexes before advancing any pointer."""
    if len(plans) == 1:
        return [SqlPlanRepository._store_plan_record(connection, plans[0])]
    values, records, parts = {}, set(), []
    references = [
        SqlPlanRepository._pack(plan, values, records, parts, nested_field="input_snapshot")
        for plan in plans
    ]
    new_values = _missing_hashes(connection, VALUES, values)
    if new_values:
        connection.execute(
            VALUES.insert(),
            [{"digest": key, "payload": encode_payload(values[key])} for key in sorted(new_values)],
        )
        index_plan_values(connection, ((key, values[key]) for key in sorted(new_values)))
    new_records = _missing_hashes(connection, RECORDS, records)
    if new_records:
        connection.execute(RECORDS.insert(), [{"digest": key} for key in sorted(new_records)])
        connection.execute(PARTS.insert(), [row for row in parts if row["owner"] in new_records])
    return references


def _verified_plan_batch(connection, plans):
    """Re-read every stored record independently before moving its publication reference."""
    replacements = {}
    references = _store_plan_batch(connection, plans)
    for plan, reference in zip(plans, references, strict=True):
        if SqlPlanRepository._read_record(connection, reference, {}) != plan:
            raise ValueError("Converted plan verification failed")
        replacements[plan["plan_id"]] = reference
    return replacements


def _replace_plan_page(connection, plans):
    """Publish the page's references together after all of its records have been read back."""
    replacements = {}
    for batch in _plan_batches(plans):
        replacements.update(_verified_plan_batch(connection, batch))
    if replacements:
        connection.execute(
            PLANS.update()
            .where(PLANS.c.plan_id.in_(replacements))
            .values(record_ref=case(replacements, value=PLANS.c.plan_id))
        )
    return len(replacements)


def _convert_plan_records(connection, *, apply):
    """Count affected originals and apply their fully verified replacements page by page."""
    count = 0
    for page in _pages(connection, PLANS, PLANS.c.record_ref):
        plans = _converted_plans(connection, page)
        count += _replace_plan_page(connection, plans) if apply else sum(1 for _ in plans)
    return count


def _converted_context(row):
    """Validate a detached original and return its complete converted content."""
    if row["payload"] is None:
        return None
    context = json.loads(decode_payload(row["payload"]))
    if digest(context) != row["payload_hash"] or context.get("plan_id") != row["plan_id"]:
        raise ValueError("Archived plan context integrity check failed")
    return context if _convert(context) else None


def _replace_contexts(connection, replacements):
    """Write changed detached contexts and verify every committed candidate by hash."""
    connection.execute(
        PLAN_CONTEXTS.update()
        .where(PLAN_CONTEXTS.c.plan_id == bindparam("context_identity"))
        .values(payload=bindparam("context_payload"), payload_hash=bindparam("context_hash")),
        replacements,
    )
    expected = {row["context_identity"]: row["context_hash"] for row in replacements}
    query = select(
        PLAN_CONTEXTS.c.plan_id, PLAN_CONTEXTS.c.payload, PLAN_CONTEXTS.c.payload_hash
    ).where(PLAN_CONTEXTS.c.plan_id.in_(expected))
    with connection.execute(query, execution_options={"stream_results": True}) as rows:
        for row in rows:
            expected_hash = expected.pop(row.plan_id, None)
            if (
                expected_hash is None
                or row.payload_hash != expected_hash
                or digest(json.loads(decode_payload(row.payload))) != expected_hash
            ):
                raise ValueError("Converted plan context verification failed")
    if expected:
        raise ValueError("Converted plan context verification failed")


def _convert_plan_contexts(connection, *, apply):
    """Verify and re-encode detached historical contexts without changing their identities."""
    count = 0
    for page in _pages(
        connection, PLAN_CONTEXTS, PLAN_CONTEXTS.c.payload, PLAN_CONTEXTS.c.payload_hash
    ):
        replacements = []
        for row in page:
            context = _converted_context(row)
            if context is None:
                continue
            count += 1
            if apply:
                replacements.append(
                    {
                        "context_identity": row["plan_id"],
                        "context_payload": encode_payload(canonical(context)),
                        "context_hash": digest(context),
                    }
                )
        if replacements:
            _replace_contexts(connection, replacements)
    return count


def main(argv=None):
    """Read the archive's existing backend binding without printing credentials."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Existing OEP data directory")
    parser.add_argument("--apply", action="store_true", help="Write the verified conversion")
    args = parser.parse_args(argv)
    root = args.directory
    try:
        binding = json.loads((root / "archive-backend.json").read_text(encoding="utf-8"))
        url = binding["url"]
        if url is None and not (root / "archive.sqlite3").is_file():
            parser.exit(1, "The bound SQLite archive is missing. Restore the archive first.\n")
        engine = archive_engine(root, url)
        try:
            if not inspect(engine).has_table(META.name):
                parser.exit(1, "The active OEP archive was not found.\n")
            plans, contexts = convert_archive(engine, apply=args.apply)
        finally:
            engine.dispose()
    except (OSError, SQLAlchemyError, KeyError, TypeError, ValueError):
        parser.exit(
            1, "Archive conversion failed. Check the backend binding and archive integrity.\n"
        )
    print(f"{'Converted' if args.apply else 'Would convert'} plans: {plans}, contexts: {contexts}")


if __name__ == "__main__":
    main()
