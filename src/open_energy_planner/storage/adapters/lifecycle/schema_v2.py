"""Convert legacy archive data to the explicit binary encoding."""

from dataclasses import dataclass
from hashlib import sha256

from sqlalchemy import MetaData, Table, bindparam, func, inspect, select, tuple_

from ..payloads import (
    PayloadEncoding,
    _inflate_single_member,
    decode_payload,
    pack_binary_payload,
    unpack_binary_payload,
)
from .schema import (
    ACTIVITIES,
    DOCUMENTS,
    FORECAST_BLOCKS,
    PLAN_CONTEXTS,
    SAVINGS_DAYS,
    SCHEMA,
    SETTLEMENT_EVALUATIONS,
    SETTLEMENT_FRAMES,
    SETTLEMENT_STATE,
    STATE,
    VALUES,
)
from .schema_progress import SchemaPhase, report_schema_progress

CONVERSION_BATCH_ROWS = 128
GZIP_HEADER = bytes.fromhex("1f8b")
FORECAST_MANIFEST_PREFIX = "oep:forecast-blocks:"
BINARY_COLUMN_SQL = {
    "sqlite": "BLOB NOT NULL DEFAULT X''",
    "postgresql": "BYTEA NOT NULL DEFAULT decode('', 'hex')",
    "mysql": "LONGBLOB NOT NULL DEFAULT (X'')",
    "mariadb": "LONGBLOB NOT NULL DEFAULT (X'')",
}


def convert_v1_archive(connection):
    """Convert retained data in key order and preserve its uncompressed identity.

    DDL can commit independently on MySQL and MariaDB. The encoding column
    is added idempotently and the data updates and version use the caller's
    transaction. A restarted conversion may also read already encoded rows.
    """
    inspector = inspect(connection)
    if not SCHEMA.tables.keys() <= set(inspector.get_table_names()):
        raise OSError("Active archive schema is incomplete. Restore it before starting")
    required = {
        "oep_documents": {"id", "namespace", "name"},
        "oep_forecast_blocks": {"id", "digest", "full_bucket", "payload"},
    }
    for name, keys in required.items():
        if not keys <= {column["name"] for column in inspector.get_columns(name)}:
            raise OSError("Archive tables do not match the active schema")
    _convert_forecast_blocks(connection)
    _convert_documents(connection)
    for conversion in ARCHIVE_PAYLOADS:
        _convert_text(connection, conversion)
    report_schema_progress(SchemaPhase.VERIFYING)


def _convert_forecast_blocks(connection):
    """Rewrite raw and gzip block bytes without rewriting their IDs or archive links."""
    table = FORECAST_BLOCKS
    columns = {column["name"] for column in inspect(connection).get_columns(table.name)}
    if "encoding" not in columns:
        connection.exec_driver_sql(
            "ALTER TABLE oep_forecast_blocks ADD COLUMN encoding SMALLINT NOT NULL DEFAULT 0 "
            "CHECK (encoding IN (0, 1))"
        )
    total = connection.scalar(select(func.count()).select_from(table))
    report_schema_progress(SchemaPhase.CONVERTING, done=0, total=total)
    statement = select(table).order_by(table.c.id).limit(CONVERSION_BATCH_ROWS)
    update = (
        table.update()
        .where(table.c.id == bindparam("source_id"))
        .values(payload=bindparam("converted_payload"), encoding=bindparam("converted_encoding"))
    )
    after = None
    done = 0
    while rows := connection.execute(
        statement if after is None else statement.where(table.c.id > after)
    ).all():
        batch = [_convert_block(row) for row in rows]
        connection.execute(update, batch)
        after = rows[-1].id
        done += len(rows)
        report_schema_progress(SchemaPhase.CONVERTING, done=done, total=total)
    if done != total:
        raise ValueError("Database update record count changed")


def _convert_block(row):
    """Read bounds-checked v1 data, verify identity and choose the v2 representation."""
    payload = bytes(row.payload)
    if row.encoding == PayloadEncoding.RAW and payload.startswith(GZIP_HEADER):
        original = _inflate_single_member(payload)
    else:
        original = unpack_binary_payload(row.encoding, payload)
    if sha256(original).hexdigest() != row.digest:
        raise ValueError("Invalid stored forecast block")
    encoding, compressed = pack_binary_payload(original)
    return {"source_id": row.id, "converted_payload": compressed, "converted_encoding": encoding}


@dataclass(frozen=True)
class _TextConversion:
    """Identify one legacy text field and its portable binary staging columns."""

    table: str
    field: str = "payload"
    nullable: bool = False

    @property
    def encoding(self):
        """Use a separate format column for each binary field in a table."""
        return "encoding" if self.field == "payload" else f"{self.field}_encoding"

    @property
    def staged(self):
        """Keep new bytes separate until the source payload has been copied."""
        return f"{self.field}_v2"

    @property
    def legacy(self):
        """Keep the original column through independent verification after rename."""
        return f"{self.field}_legacy"


ARCHIVE_PAYLOADS = (
    _TextConversion(STATE.name),
    _TextConversion(VALUES.name),
    _TextConversion(PLAN_CONTEXTS.name, nullable=True),
    _TextConversion(PLAN_CONTEXTS.name, field="controls"),
    _TextConversion(ACTIVITIES.name),
    _TextConversion(SETTLEMENT_FRAMES.name),
    _TextConversion(SETTLEMENT_EVALUATIONS.name),
    _TextConversion(SETTLEMENT_STATE.name),
    _TextConversion(SAVINGS_DAYS.name),
)


def _convert_documents(connection):
    """Preserve both plain documents and exact shared-block manifests."""
    _convert_text(connection, _TextConversion(DOCUMENTS.name))


def _convert_text(connection, spec):
    """Stage exact text bytes, verify them, and resume any interrupted column swap."""
    name, field, encoding, staged, legacy = (
        spec.table,
        spec.field,
        spec.encoding,
        spec.staged,
        spec.legacy,
    )
    columns = {column["name"]: column for column in inspect(connection).get_columns(name)}
    if (
        legacy not in columns
        and staged not in columns
        and encoding in columns
        and columns[field]["type"].python_type is bytes
    ):
        return
    if encoding not in columns:
        connection.exec_driver_sql(
            f"ALTER TABLE {name} ADD COLUMN {encoding} SMALLINT NOT NULL DEFAULT 0 "
            f"CHECK ({encoding} IN (0, 1))"
        )
    if legacy not in columns:
        if staged not in columns:
            definition = BINARY_COLUMN_SQL[connection.dialect.name]
            if spec.nullable:
                definition = definition.split()[0]
            connection.exec_driver_sql(f"ALTER TABLE {name} ADD COLUMN {staged} {definition}")
        _document_rows(connection, spec, field, staged, write=True)
        connection.exec_driver_sql(f"ALTER TABLE {name} RENAME COLUMN {field} TO {legacy}")
    if legacy not in columns or field not in columns:
        connection.exec_driver_sql(f"ALTER TABLE {name} RENAME COLUMN {staged} TO {field}")
    _document_rows(connection, spec, legacy, field, write=False)
    connection.exec_driver_sql(f"ALTER TABLE {name} DROP COLUMN {legacy}")


def _legacy_document(value):
    """Restore the bytes of a plain document or the exact persisted forecast manifest."""
    if value is None:
        return None
    if value.startswith(FORECAST_MANIFEST_PREFIX):
        manifest = decode_payload(value.removeprefix(FORECAST_MANIFEST_PREFIX))
        return (FORECAST_MANIFEST_PREFIX + manifest).encode("utf-8")
    return decode_payload(value).encode("utf-8")


def _document_rows(connection, spec, source_name, target_name, *, write):
    """Write or compare bounded key pages before dropping the legacy values."""
    table = Table(spec.table, MetaData(), autoload_with=connection)
    source, target = table.c[source_name], table.c[target_name]
    keys = tuple(table.primary_key.columns)
    index = tuple_(*keys) if len(keys) > 1 else keys[0]
    bind_names = tuple(f"source_key_{index}" for index in range(len(keys)))
    format_column = table.c[spec.encoding]
    total = connection.scalar(select(func.count()).select_from(table))
    phase = SchemaPhase.CONVERTING if write else SchemaPhase.VERIFYING
    report_schema_progress(phase, done=0, total=total)
    statement = (
        select(*keys, source, target, format_column).order_by(*keys).limit(CONVERSION_BATCH_ROWS)
    )
    save = (
        table.update()
        .where(*(column == bindparam(name) for column, name in zip(keys, bind_names, strict=True)))
        .values({target: bindparam("new_payload"), format_column: bindparam("new_encoding")})
    )
    after = None
    done = 0
    while rows := connection.execute(
        statement if after is None else statement.where(index > after)
    ).all():
        if write:
            connection.execute(
                save,
                [
                    _new_document(dict(zip(bind_names, row[:-3], strict=True)), row[-3])
                    for row in rows
                ],
            )
        elif any(
            (None if new is None else unpack_binary_payload(encoding, new)) != _legacy_document(old)
            for *_, old, new, encoding in rows
        ):
            raise ValueError("Database update document verification failed")
        after = tuple(rows[-1][:-3]) if len(keys) > 1 else rows[-1][0]
        done += len(rows)
        report_schema_progress(phase, done=done, total=total)
    if done != total:
        raise ValueError("Database update record count changed")


def _new_document(keys, old):
    """Preserve original bytes or absence behind the new encoding field."""
    original = _legacy_document(old)
    if original is None:
        return {**keys, "new_payload": None, "new_encoding": PayloadEncoding.RAW}
    encoding, payload = pack_binary_payload(original)
    return {**keys, "new_payload": payload, "new_encoding": encoding}
