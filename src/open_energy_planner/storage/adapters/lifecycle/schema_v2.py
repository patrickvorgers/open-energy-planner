"""Convert the released v1 archive without editing the source graph before verification."""

from dataclasses import dataclass
from hashlib import sha256
from re import compile as regex

from sqlalchemy import Double, MetaData, Table, func, inspect, select, text, tuple_
from sqlalchemy.schema import CreateTable

from ..payloads import (
    _inflate_single_member,
    decode_payload,
    pack_binary_payload,
    unpack_binary_payload,
)
from .archive_ids import intern_archive_ids
from .compact_types import ArchiveDigest, ArchiveInstant
from .schema import (
    ACTIVITIES,
    DOCUMENTS,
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
TABLES = tuple(SCHEMA.sorted_tables)
DICTIONARIES = (PART_FIELDS, PRICE_VERSIONS)
LEGACY_TABLES = tuple(table for table in TABLES if table not in DICTIONARIES)
FORECAST_MANIFEST_PREFIX = "oep:forecast-blocks:"
GZIP_HEADER = bytes.fromhex("1f8b")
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


def _legacy_bytes(table, value, row):
    """Decode the released formats and validate independent compact forecast block identities."""
    if value is None:
        return None
    if table == FORECAST_BLOCKS.name:
        payload = bytes(value)
        original = _inflate_single_member(payload) if payload.startswith(GZIP_HEADER) else payload
        if sha256(original).hexdigest() != row["digest"]:
            raise ValueError("Invalid stored forecast block")
        return original
    if table == DOCUMENTS.name and value.startswith(FORECAST_MANIFEST_PREFIX):
        manifest = decode_payload(value.removeprefix(FORECAST_MANIFEST_PREFIX))
        return (FORECAST_MANIFEST_PREFIX + manifest).encode("utf-8")
    return decode_payload(value).encode("utf-8")


@dataclass(frozen=True)
class _Copy:
    """Pair each old physical table with its typed destination."""

    original: object
    staged: object
    reference_columns: dict[str, tuple[str, ...]]

    def transfer(self, row, dialect, references, *, verify):
        """Check exact value equivalence after applying each transparent storage adapter."""
        result = dict(row)
        if self.original.name == META.name and row["id"] == 1:
            result["version"] = 2
        for name, encoding in PAYLOAD_COLUMNS.get(self.original.name, ()):
            payload = _legacy_bytes(self.original.name, row[name], row)
            if verify:
                result[name] = payload
            else:
                result[encoding], result[name] = (
                    (0, None) if payload is None else pack_binary_payload(payload)
                )
        for name, ids in references.items():
            result[name] = ids[row[name]]
        for column in self.staged.c:
            if isinstance(column.type, (ArchiveInstant, ArchiveDigest)):
                binary = column.type.process_bind_param(result[column.name], dialect)
                result[column.name] = column.type.process_result_value(binary, dialect)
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


def _copy_archive(connection, copies, staged, *, verify):
    """Copy or independently verify all rows before publishing the replacement catalogue."""
    total = sum(
        connection.scalar(select(func.count()).select_from(copy.original)) for copy in copies
    )
    phase = SchemaPhase.VERIFYING if verify else SchemaPhase.CONVERTING
    done = 0
    report_schema_progress(phase, done=done, total=total)
    for copy in copies:
        count = 0
        for rows in _rows(connection, copy.original):
            references = {}
            for table, columns in copy.reference_columns.items():
                ids = _reference_ids(connection, staged[table], columns, rows, verify=verify)
                references.update(dict.fromkeys(columns, ids))
            converted = [
                copy.transfer(row, connection.dialect, references, verify=verify) for row in rows
            ]
            if verify:
                _verify_page(connection, copy, converted)
            else:
                connection.execute(copy.staged.insert(), converted)
            count += len(rows)
            done += len(rows)
            report_schema_progress(phase, done=done, total=total)
        if verify and count != connection.scalar(select(func.count()).select_from(copy.staged)):
            raise ValueError("Database update record count changed")


def _verify_page(connection, copy, rows):
    """Compare by converted primary key rather than assuming old and new storage order match."""
    table = copy.staged
    keys = tuple(table.primary_key.columns)
    expected = {tuple(row[key.name] for key in keys): row for row in rows}
    selector = (
        tuple_(*keys).in_(expected) if len(keys) > 1 else keys[0].in_([key[0] for key in expected])
    )
    actual = {
        tuple(row[key.name] for key in keys): dict(row)
        for row in connection.execute(select(table).where(selector)).mappings()
    }
    for row in actual.values():
        for name, encoding in PAYLOAD_COLUMNS.get(copy.original.name, ()):
            code = row.pop(encoding)
            if row[name] is not None:
                row[name] = unpack_binary_payload(code, row[name])
            elif code != 0:
                raise ValueError("Database update encountered an invalid empty value")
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
    report_schema_progress(SchemaPhase.INDEXING)
    _drop_owned_tables(connection, SOURCE_PREFIX)
    for table in TABLES:
        for index in sorted(table.indexes, key=lambda item: item.name):
            index.create(connection, checkfirst=True)
    connection.exec_driver_sql(f"DROP TABLE {MARKER}")


def convert_v1_archive(connection):
    """Build and verify compact payloads and references in one shadow archive."""
    names = _physical_tables(connection)
    if not {table.name for table in LEGACY_TABLES} <= names:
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
    _copy_archive(connection, copies, staged, verify=False)
    _copy_archive(connection, copies, staged, verify=True)
    _rename_graph(connection)
    finish_compact_upgrade(connection)
