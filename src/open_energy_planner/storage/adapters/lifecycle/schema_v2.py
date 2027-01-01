"""Convert the released v1 archive without editing the source graph before verification."""

import base64
import binascii
import zlib
from dataclasses import dataclass
from hashlib import sha256
from re import compile as regex

from sqlalchemy import Double, MetaData, Table, and_, func, inspect, or_, select, text, tuple_
from sqlalchemy.schema import CreateTable

from ..payloads import (
    MAX_COMPRESSED_JSON_BYTES,
    _inflate_single_member,
    pack_binary_payload,
    unpack_binary_payload,
)
from .archive_ids import intern_archive_ids
from .compact_types import ArchiveDigest, ArchiveInstant
from .schema import (
    ACTIVITIES,
    DOCUMENTS,
    FORECAST_BLOCK_LINKS,
    FORECAST_BLOCK_SET_TABLES,
    FORECAST_BLOCKS,
    META,
    PART_FIELDS,
    PLAN_CONTEXTS,
    PRICE_VERSIONS,
    SAVINGS_DAYS,
    SCHEMA,
    SETTLEMENT_EVALUATIONS,
    SETTLEMENT_FRAMES,
    SETTLEMENT_STATE,
    STATE,
    VALUES,
)
from .schema_progress import SchemaPhase, report_schema_progress

STAGE_PREFIX = "oep_v2_stage_"
SOURCE_PREFIX = "oep_v2_source_"
MARKER = "oep_v2_conversion"
PAGE_SIZE = 128
TABLES = tuple(
    table for table in SCHEMA.sorted_tables if table not in FORECAST_BLOCK_SET_TABLES
) + (FORECAST_BLOCK_LINKS,)
DICTIONARIES = (PART_FIELDS, PRICE_VERSIONS)
LEGACY_TABLES = tuple(table for table in TABLES if table not in DICTIONARIES)
FORECAST_MANIFEST_PREFIX = "oep:forecast-blocks:"
LEGACY_GZIP_HEADER = bytes.fromhex("1f8b")
LEGACY_GZIP_PREFIX = "oep:gzip:1:"
LEGACY_GZIP_WINDOW_BITS = 31
PAYLOAD_COLUMNS = {
    table.name: (("payload", "encoding"),)
    for table in (
        ACTIVITIES,
        DOCUMENTS,
        FORECAST_BLOCKS,
        SAVINGS_DAYS,
        SETTLEMENT_EVALUATIONS,
        SETTLEMENT_FRAMES,
        SETTLEMENT_STATE,
        STATE,
        VALUES,
    )
}
PAYLOAD_COLUMNS[PLAN_CONTEXTS.name] = (("payload", "encoding"), ("controls", "controls_encoding"))


def _prefixed(name, prefix):
    """Build a bounded migration-owned identifier from a trusted archive table name."""
    return prefix + name.removeprefix("oep_")


def _ident(connection, name):
    """Quote static archive identifiers using the connected backend's SQL rules."""
    return connection.dialect.identifier_preparer.quote(name)


def _physical_tables(connection):
    """Read the presently visible names rather than reusing a pre-DDL inspection cache."""
    return set(inspect(connection).get_table_names())


def _stage_ddl(connection, table):
    """Retarget trusted schema DDL to the staging graph, including foreign keys."""
    sql = str(CreateTable(table).compile(dialect=connection.dialect))
    replacements = {item.name: _prefixed(item.name, STAGE_PREFIX) for item in TABLES}
    replacements.update(
        {
            constraint.name: "v2_" + constraint.name
            for constraint in table.constraints
            if constraint.name
        }
    )
    tokens = regex(r"\b(?:" + "|".join(replacements) + r")\b")
    return tokens.sub(lambda match: replacements[match[0]], sql)


def _drop_owned_tables(connection, prefix):
    """Remove only migration-owned tables in reverse dependency order."""
    existing = _physical_tables(connection)
    for table in reversed(TABLES):
        name = _prefixed(table.name, prefix)
        if name in existing:
            connection.exec_driver_sql(f"DROP TABLE {_ident(connection, name)}")


def _reserve(connection):
    """Persist ownership before creating any objects that recovery may later remove."""
    names = _physical_tables(connection)
    if MARKER not in names:
        if any(name.startswith((STAGE_PREFIX, SOURCE_PREFIX)) for name in names):
            raise OSError("Unrecognized database update tables. Restore the backup before starting")
        connection.exec_driver_sql(f"CREATE TABLE {MARKER} (id INTEGER NOT NULL PRIMARY KEY)")
    marker = connection.scalar(text(f"SELECT id FROM {MARKER}"))
    if marker is None:
        connection.exec_driver_sql(f"INSERT INTO {MARKER} (id) VALUES (1)")
    elif marker != 1:
        raise OSError("Unrecognized database update state. Restore the backup before starting")


def _original_schema(connection):
    """Reflect the old physical column types so old values are read without new SQL adapters."""
    original = {}
    for table in LEGACY_TABLES:
        legacy = Table(table.name, MetaData(), autoload_with=connection, resolve_fks=False)
        # MySQL/MariaDB reflection defaults DOUBLE to rounded Decimal. The released
        # registry used binary doubles, so keep its exact float read behavior.
        for column in table.c:
            if isinstance(column.type, Double):
                legacy.c[column.name].type = column.type
        original[table.name] = legacy
    return original


def _rows(connection, table):
    """Seek by primary key in bounded pages without keeping an open streaming cursor."""
    keys = tuple(table.primary_key.columns)
    index = tuple_(*keys) if len(keys) > 1 else keys[0]
    query = select(table).order_by(*keys).limit(PAGE_SIZE)
    after = None
    while (
        page := connection.execute(query if after is None else query.where(index > after))
        .mappings()
        .all()
    ):
        yield page
        boundary = tuple(page[-1][key.name] for key in keys)
        after = boundary if len(keys) > 1 else boundary[0]


def _legacy_text(value):
    """Read the released gzip envelope only while upgrading schema 1."""
    if not value.startswith("oep:gzip:"):
        return value
    try:
        if not value.startswith(LEGACY_GZIP_PREFIX) or len(value) > MAX_COMPRESSED_JSON_BYTES:
            raise ValueError
        compressed = base64.b64decode(value[len(LEGACY_GZIP_PREFIX) :], validate=True)
        return _inflate_single_member(compressed, wbits=LEGACY_GZIP_WINDOW_BITS).decode("utf-8")
    except (ValueError, UnicodeError, binascii.Error, zlib.error):
        raise ValueError("Invalid compressed schema-1 archive document") from None


def _legacy_block(value, digest):
    """Decode and validate a released raw or gzip forecast block."""
    payload = bytes(value)
    original = (
        _inflate_single_member(payload, wbits=LEGACY_GZIP_WINDOW_BITS)
        if payload.startswith(LEGACY_GZIP_HEADER)
        else payload
    )
    if sha256(original).hexdigest() != digest:
        raise ValueError("Invalid stored forecast block")
    return original


def _legacy_bytes(table, value, row):
    """Decode the released format without rewriting original document content."""
    if value is None:
        return None
    if table == FORECAST_BLOCKS.name:
        return _legacy_block(value, row["digest"])
    if table == DOCUMENTS.name and value.startswith(FORECAST_MANIFEST_PREFIX):
        manifest = _legacy_text(value.removeprefix(FORECAST_MANIFEST_PREFIX))
        return (FORECAST_MANIFEST_PREFIX + manifest).encode("utf-8")
    return _legacy_text(value).encode("utf-8")


def _normalize_compact_keys(table, row, dialect):
    """Use the same public representation for bound and independently read SQL keys."""
    for column in table.c:
        if isinstance(column.type, (ArchiveInstant, ArchiveDigest)):
            binary = column.type.process_bind_param(row[column.name], dialect)
            row[column.name] = column.type.process_result_value(binary, dialect)


def _legacy_payloads(table, row):
    """Resolve the original payloads once for each row and conversion phase."""
    return [
        (name, encoding, _legacy_bytes(table, row[name], row))
        for name, encoding in PAYLOAD_COLUMNS.get(table, ())
    ]


def _encode_conversion_payloads(table, row):
    """Stage encoded bytes and a separate encoding marker for each field."""
    for name, encoding, payload in _legacy_payloads(table, row):
        row[encoding], row[name] = (0, None) if payload is None else pack_binary_payload(payload)


def _decode_conversion_source(table, row):
    """Prepare just the original logical bytes for independent comparison."""
    row.update((name, payload) for name, _, payload in _legacy_payloads(table, row))


@dataclass(frozen=True)
class _Copy:
    """Pair each old physical table with its typed destination."""

    original: object
    staged: object
    reference_columns: dict[str, tuple[str, ...]]

    def transfer(self, row, dialect, references, payloads):
        """Adapt logical data to the staged schema while preserving source evidence."""
        result = dict(row)
        if self.original.name == META.name and row["id"] == 1:
            result["version"] = 2
        payloads(self.original.name, result)
        result.update((name, ids[row[name]]) for name, ids in references.items())
        _normalize_compact_keys(self.staged, result, dialect)
        return result


def _reference_ids(connection, dictionary, columns, rows, *, verify):
    """Match legacy text against the new dictionary before applying foreign keys."""
    values = dict.fromkeys(row[name] for row in rows for name in columns)
    key = dictionary.c.identity
    if not verify:
        ids, _ = intern_archive_ids(connection, dictionary, key, values)
        return ids
    ids = dict(connection.execute(select(key, dictionary.c.id).where(key.in_(values))).all())
    if ids.keys() != values.keys():
        raise ValueError("Database update reference verification failed")
    return ids


def _copy_page(connection, copy, staged, rows, payloads, *, verify):
    """Resolve each dictionary in bulk before writing or checking one bounded page."""
    references = {}
    for table, columns in copy.reference_columns.items():
        ids = _reference_ids(connection, staged[table], columns, rows, verify=verify)
        references.update(dict.fromkeys(columns, ids))
    converted = [copy.transfer(row, connection.dialect, references, payloads) for row in rows]
    if verify:
        _verify_page(connection, copy, converted)
    else:
        connection.execute(copy.staged.insert(), converted)


def _row_count(connection, table):
    """Count once per table instead of issuing a lookup for each record."""
    return connection.scalar(select(func.count()).select_from(table))


def _copy_archive(connection, copies, staged, counts, *, verify):
    """Traverse the same source graph for conversion and independent verification."""
    phase = SchemaPhase.VERIFYING if verify else SchemaPhase.CONVERTING
    payloads = _decode_conversion_source if verify else _encode_conversion_payloads
    total = sum(counts)
    done = 0
    report_schema_progress(phase, done=done, total=total)
    for copy, expected in zip(copies, counts, strict=True):
        for rows in _rows(connection, copy.original):
            _copy_page(connection, copy, staged, rows, payloads, verify=verify)
            done += len(rows)
            report_schema_progress(phase, done=done, total=total)
        if verify and _row_count(connection, copy.staged) != expected:
            raise ValueError("Database update record count changed")
    if done != total:
        raise ValueError("Database update record count changed")


def _decode_staged_payloads(table, row):
    """Read back via the current codec and check the encoding of absent values."""
    for name, encoding in PAYLOAD_COLUMNS.get(table, ()):
        code = row.pop(encoding)
        if row[name] is not None:
            row[name] = unpack_binary_payload(code, row[name])
        elif code != 0:
            raise ValueError("Database update encountered an invalid empty value")


def _verification_selector(backend, keys, identities):
    """Use individual primary-key seeks on SQLite for composite identities."""
    if len(keys) == 1:
        return keys[0].in_([identity[0] for identity in identities])
    if backend != "sqlite":
        return tuple_(*keys).in_(identities)
    return or_(
        *(
            and_(*(column == value for column, value in zip(keys, identity, strict=True)))
            for identity in identities
        )
    )


def _verify_page(connection, copy, rows):
    """Compare by converted primary key rather than assuming old and new storage order match."""
    table = copy.staged
    keys = tuple(table.primary_key.columns)
    expected = {tuple(row[key.name] for key in keys): row for row in rows}
    selector = _verification_selector(connection.dialect.name, keys, expected)
    actual = {
        tuple(row[key.name] for key in keys): dict(row)
        for row in connection.execute(select(table).where(selector)).mappings()
    }
    for row in actual.values():
        _decode_staged_payloads(copy.original.name, row)
    if expected != actual:
        fields = sorted(
            {
                name
                for key in expected.keys() & actual.keys()
                for name in expected[key]
                if expected[key][name] != actual[key][name]
            }
        )
        raise ValueError(
            f"Database update verification failed for {copy.original.name}: "
            f"{len(expected)} expected records, {len(actual)} read, differing fields {fields}"
        )


def _rename_graph(connection):
    """Switch complete graphs atomically, retaining the old graph until the new one is visible."""
    rename = []
    for table in TABLES:
        original = _ident(connection, table.name)
        source = _ident(connection, _prefixed(table.name, SOURCE_PREFIX))
        stage = _ident(connection, _prefixed(table.name, STAGE_PREFIX))
        if table in LEGACY_TABLES:
            rename.append((original, source))
        rename.append((stage, original))
    if connection.dialect.name in {"mysql", "mariadb"}:
        connection.exec_driver_sql(
            "RENAME TABLE " + ", ".join(f"{before} TO {after}" for before, after in rename)
        )
    else:
        for before, after in rename:
            connection.exec_driver_sql(f"ALTER TABLE {before} RENAME TO {after}")


def finish_compact_upgrade(connection):
    """Resume index creation and old-graph disposal after a committed MySQL-family swap."""
    names = _physical_tables(connection)
    if MARKER not in names:
        return
    if connection.scalar(text(f"SELECT id FROM {MARKER}")) != 1 or any(
        name.startswith(STAGE_PREFIX) for name in names
    ):
        raise OSError("Incomplete database update. Restore the backup before starting")
    if connection.dialect.name != "sqlite":
        report_schema_progress(SchemaPhase.RELEASING)
    _drop_owned_tables(connection, SOURCE_PREFIX)
    report_schema_progress(SchemaPhase.INDEXING)
    for table in TABLES:
        for index in sorted(table.indexes, key=lambda item: item.name):
            index.create(connection, checkfirst=True)
    connection.exec_driver_sql(f"DROP TABLE {MARKER}")


def has_v1_archive_tables(names):
    """Identify the released source inventory independently of the schema marker."""
    return all(table.name in names for table in LEGACY_TABLES)


def convert_v1_archive(connection):
    """Build and verify compact payloads and references in one shadow archive."""
    names = _physical_tables(connection)
    if not has_v1_archive_tables(names):
        raise OSError("Active archive schema is incomplete. Restore it before starting")
    _reserve(connection)
    if any(name.startswith(SOURCE_PREFIX) for name in names):
        raise OSError("Unexpected previous database tables. Restore the backup before starting")
    _drop_owned_tables(connection, STAGE_PREFIX)
    old = _original_schema(connection)
    staged = {}
    for table in TABLES:
        connection.exec_driver_sql(_stage_ddl(connection, table))
        staged[table.name] = table.to_metadata(MetaData(), name=_prefixed(table.name, STAGE_PREFIX))
    copies = [
        _Copy(
            old[table.name],
            staged[table.name],
            {
                dictionary.name: columns
                for dictionary in DICTIONARIES
                if (
                    columns := tuple(
                        fk.parent.name for fk in table.foreign_keys if fk.column.table is dictionary
                    )
                )
            },
        )
        for table in LEGACY_TABLES
    ]
    counts = [_row_count(connection, copy.original) for copy in copies]
    _copy_archive(connection, copies, staged, counts, verify=False)
    _copy_archive(connection, copies, staged, counts, verify=True)
    _rename_graph(connection)
    finish_compact_upgrade(connection)
