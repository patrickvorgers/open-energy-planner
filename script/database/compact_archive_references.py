"""Copy schema 1 to a new schema-2 archive while the application is stopped."""

import argparse
import json
from datetime import datetime
from pathlib import Path

from sqlalchemy import MetaData, Table, create_engine, event, func, inspect, select, tuple_
from sqlalchemy.engine import URL

from open_energy_planner.storage.adapters.lifecycle.document_references import (
    EXPIRING_KINDS,
    utc_stamp,
)
from open_energy_planner.storage.adapters.lifecycle.migration import _batches
from open_energy_planner.storage.adapters.lifecycle.schema import (
    ACTIVATION_CONTEXTS,
    ACTIVATIONS,
    DOCUMENT_LINK_OWNERS,
    DOCUMENT_METADATA,
    DOCUMENTS,
    FORECAST_BLOCK_LINKS,
    META,
    PARTS,
    PLAN_CONTEXTS,
    PLAN_IDENTITIES,
    PLANS,
    RECORDS,
    SCHEMA,
    STATE,
    VALUES,
)
from open_energy_planner.storage.adapters.lifecycle.schema_versions import (
    SCHEMA_META_ID,
    read_schema_version,
)
from open_energy_planner.storage.adapters.payloads import decode_payload, encode_payload

MANIFEST_TABLE = "oep_forecast_manifests"
OLD_VERSION = 1
NEW_VERSION = 2


def _source_tables(connection):
    """Reflect the old layout without advancing or writing its schema marker."""
    old_metadata = MetaData()
    names = (set(SCHEMA.tables) - {PLAN_IDENTITIES.name}) | {MANIFEST_TABLE}
    return {
        name: Table(name, old_metadata, autoload_with=connection, resolve_fks=False)
        for name in sorted(names)
    }


def _reset_expiry_cursor(payload):
    """Restart at the first page after changing the tie-break from text to IDs."""
    progress = json.loads(decode_payload(payload))
    if (
        not isinstance(progress, dict)
        or set(progress) != {"stage", "after"}
        or progress["stage"] != "complete"
    ):
        raise ValueError("Invalid old document retention progress")
    cursor = progress["after"]
    if cursor is None:
        return payload
    if (
        not isinstance(cursor, list)
        or len(cursor) != 4
        or not all(isinstance(part, str) and part for part in cursor)
        or cursor[0] not in EXPIRING_KINDS
        or utc_stamp(datetime.fromisoformat(cursor[1])) != cursor[1]
    ):
        raise ValueError("Invalid old document retention cursor")
    return encode_payload('{"after":null,"stage":"complete"}')


class ReferenceCopy:
    """Assign private IDs and translate the old relationships inside a fresh target transaction."""

    def __init__(self, source, target, old_tables):
        """Use separate connections so source cursors never own the target transaction."""
        self.source = source
        self.target = target
        self.old = old_tables
        self.ids = {}
        self.counts = {}

    def _plan_identities(self):
        """Keep identities from both full originals and detached historical plans."""
        originals = self.old[PLANS.name].c.plan_id
        contexts = self.old[PLAN_CONTEXTS.name].c.plan_id
        query = select(originals).union(select(contexts)).order_by("plan_id")
        with self.source.execute(query) as identities:
            while batch := identities.fetchmany(250):
                yield (
                    {"id": self._id(PLAN_IDENTITIES, name), "plan_id": name} for (name,) in batch
                )

    def _id(self, table, key):
        """Allocate one sequence per private identity dictionary."""
        keys = self.ids.setdefault(table, {})
        return keys.setdefault(key, len(keys) + 1)

    def _lookup(self, table, key):
        """Require that every nonnull old reference resolves to a copied owner."""
        if key is not None:
            try:
                return self.ids[table][key]
            except KeyError:
                raise ValueError(f"Unresolved reference in {table.name}") from None
        return None

    def _change_row(self, table, row):
        if table is META and row["id"] == SCHEMA_META_ID:
            row["version"] = NEW_VERSION
        if table in (RECORDS, VALUES):
            row["id"] = self._id(table, row["digest"])
        if table is DOCUMENTS:
            row["id"] = self._id(table, (row["namespace"], row["name"]))
            if (row["namespace"], row["name"]) == ("savings", "archive-retention.json"):
                row["payload"] = _reset_expiry_cursor(row["payload"])
        if table is DOCUMENT_METADATA:
            row["document_id"] = self._lookup(DOCUMENTS, (row.pop("namespace"), row.pop("name")))
        if table is PARTS:
            row["owner"] = self._lookup(RECORDS, row["owner"])
            row["value_ref"] = self._lookup(VALUES, row["value_ref"])
        if table in (PLANS, PARTS):
            row["record_ref"] = self._lookup(RECORDS, row["record_ref"])
        if table in (PLANS, PLAN_CONTEXTS, STATE, ACTIVATIONS, ACTIVATION_CONTEXTS):
            row["plan_id"] = self._lookup(PLAN_IDENTITIES, row["plan_id"])
        if table is DOCUMENT_LINK_OWNERS:
            kind, namespace, name = (
                row.pop(key) for key in ("owner_kind", "owner_namespace", "owner_name")
            )
            if kind == "document":
                row.update(document_id=self._lookup(DOCUMENTS, (namespace, name)), value_id=None)
            elif kind == "value" and not namespace:
                row.update(document_id=None, value_id=self._lookup(VALUES, name))
            else:
                raise ValueError("Invalid old document link owner")
        if table is FORECAST_BLOCK_LINKS:
            row["document_id"] = self._lookup(FORECAST_BLOCK_LINKS, row.pop("manifest_id"))
        return row

    def _batches(self, table):
        if table is PLAN_IDENTITIES:
            yield from self._plan_identities()
            return
        if table is FORECAST_BLOCK_LINKS:
            self.ids[table] = {
                row["id"]: self._lookup(DOCUMENTS, (row["namespace"], row["name"]))
                for batch in _batches(self.source, self.old[MANIFEST_TABLE])
                for row in batch
            }
        for batch in _batches(self.source, self.old[table.name]):
            yield (self._change_row(table, row) for row in batch)

    def copy_and_verify(self):
        """Verify all translated rows and table counts before allowing a target commit."""
        for table in SCHEMA.sorted_tables:
            columns = tuple(table.primary_key.columns)
            count = 0
            for batch in self._batches(table):
                expected = {tuple(row[key.name] for key in columns): row for row in batch}
                self.target.execute(table.insert(), list(expected.values()))
                readback = self.target.execute(select(table).where(tuple_(*columns).in_(expected)))
                actual = {
                    tuple(row[key.name] for key in columns): dict(row)
                    for row in readback.mappings()
                }
                if actual != expected:
                    raise ValueError(f"Archive copy content mismatch: {table.name}")
                count += len(expected)
            if table is not PLAN_IDENTITIES:
                source_count = self.source.scalar(
                    select(func.count()).select_from(self.old[table.name])
                )
                if source_count != count:
                    raise ValueError(f"Archive copy count mismatch: {table.name}")
            if self.target.scalar(select(func.count()).select_from(table)) != count:
                raise ValueError(f"Archive copy count mismatch: {table.name}")
            self.counts[table.name] = count
        return self.counts


def compact_archive_references(source, target):
    """Prepare a fresh target for explicit activation. Rollback uses the untouched source."""
    if source.url.set(password=None) == target.url.set(password=None):
        raise ValueError("Source and target must be separate databases")
    with source.connect() as original:
        if read_schema_version(original) != OLD_VERSION:
            raise ValueError("Expected archive schema version 1")
        old_tables = _source_tables(original)
        if "id" in old_tables[DOCUMENTS.name].c:
            raise ValueError("Expected the original schema-1 reference layout")
        with target.begin() as converted:
            if inspect(converted).get_table_names():
                raise ValueError("Target database must be empty")
            SCHEMA.create_all(converted)
            return ReferenceCopy(original, converted, old_tables).copy_and_verify()


def _sqlite_engine(path, *, read_only):
    """Use a bound SQLite URI and enable FK checks on every connection."""
    if read_only:
        url = URL.create("sqlite", database=path.as_uri(), query={"mode": "ro", "uri": "true"})
    else:
        url = URL.create("sqlite", database=str(path))
    engine = create_engine(url)

    @event.listens_for(engine, "connect")
    def enforce_foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys = ON")

    return engine


def main():
    """Copy a stopped SQLite archive to a separate file through its read-only source URI."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    source_path, target_path = args.source.resolve(strict=True), args.target.resolve()
    if not source_path.is_file():
        parser.error("Source must be a SQLite archive file")
    if target_path.exists():
        parser.error("Target must be a new SQLite archive file")
    source = _sqlite_engine(source_path, read_only=True)
    target = _sqlite_engine(target_path, read_only=False)
    try:
        for name, count in compact_archive_references(source, target).items():
            print(f"{name}: {count}")
    finally:
        source.dispose()
        target.dispose()


if __name__ == "__main__":
    main()
