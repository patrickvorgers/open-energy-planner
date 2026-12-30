"""Transactional SQLAlchemy documents for durable configuration and source/model archives."""

import json
from contextlib import contextmanager, nullcontext
from itertools import batched
from threading import local

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from open_energy_planner.storage.adapters.appliance_snapshots import (
    is_appliance_snapshot,
    pack_appliance_snapshot,
    unpack_appliance_snapshot,
    unpack_appliance_snapshots,
)
from open_energy_planner.storage.adapters.forecast_blocks import (
    FORECAST_PAYLOAD_PREFIX,
    archive_has_blocks,
    archive_shares_weather_runs,
    iter_unpacked_documents,
    pack_forecast,
    unpack_document,
    unpack_documents,
)
from open_energy_planner.storage.adapters.forecast_ownership import (
    collect_unused_forecast_sets,
    forecast_set_ids,
    replace_forecast_links,
)
from open_energy_planner.storage.adapters.lifecycle.archive_ids import next_archive_id
from open_energy_planner.storage.adapters.lifecycle.document_references import (
    DocumentIndexRequest,
    _replace_links,
    document_ids,
    forget_documents,
    index_document,
    reference_keys,
)
from open_energy_planner.storage.adapters.lifecycle.schema import (
    DOCUMENT_LINK_OWNERS,
    DOCUMENT_LINK_TARGETS,
    DOCUMENT_LINKS,
    DOCUMENT_METADATA,
    DOCUMENTS,
    IDENTITY_LENGTH,
)
from open_energy_planner.storage.adapters.lifecycle.transactions import lifecycle_transaction
from open_energy_planner.storage.adapters.payloads import pack_binary_payload, unpack_binary_payload

DOCUMENT_NAMESPACES = (
    "contracts",
    "bonus-counters",
    "savings-bonus-counters",
    "demand",
    "solar",
    "weather",
    "installation",
    "prices",
    "savings",
    "planning",
)
ARCHIVE_BATCH_ROWS = 128


def _decode_document(payload, encoding):
    """Recover the exact serialized document or compact forecast manifest."""
    return unpack_binary_payload(encoding, payload).decode("utf-8")


def _decode_named_documents(rows):
    """Restore serialized documents for a bounded page in one pass."""
    return ((name, _decode_document(payload, encoding)) for name, payload, encoding in rows)


def _can_include_appliance_snapshot(namespace, prefix):
    """Route matching prefix readers through the shared snapshot decoder."""
    snapshot_prefix = "appliance-state"
    return namespace == "planning" and (
        prefix.startswith(snapshot_prefix) or snapshot_prefix.startswith(prefix)
    )


def _serialize(value):
    """Serialize document values using the single durable JSON representation."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
        default=lambda item: item.isoformat(),
    )


class SqlDocuments:
    """Borrow the single active engine, keeping versions and pointers in the same transaction.

    Complete transactions share the engine's lifecycle guard with plan publication
    and maintenance. Domain owners still serialize their own changes. A thread-local
    connection supports off-loop saves without sharing connections across threads.
    Bootstrap credentials, certificates and logs never enter this table.
    """

    def __init__(self, engine, namespace):
        """Bind a known durable namespace. Engine ownership stays with the app."""
        if namespace not in DOCUMENT_NAMESPACES:
            raise ValueError("Unknown document namespace")
        self.engine, self.namespace, self.pending = engine, namespace, local()

    def _key(self, name):
        """Validate flat archive identities before querying any database."""
        if (
            not isinstance(name, str)
            or not 1 <= len(name) <= IDENTITY_LENGTH
            or "/" in name
            or "\\" in name
        ):
            raise ValueError("Invalid document identity")
        return (DOCUMENTS.c.namespace == self.namespace) & (DOCUMENTS.c.name == name)

    @contextmanager
    def transaction(self, *related_documents):
        """Commit enrolled namespaces together and yield whether this scope owns the commit."""
        documents = tuple(dict.fromkeys((self, *related_documents)))
        if any(document.engine is not self.engine for document in documents):
            raise ValueError("Document archives must share one database engine")
        connections = [getattr(document.pending, "connection", None) for document in documents]
        if any(connection is not None for connection in connections):
            if connections[0] is None or any(
                connection is not connections[0] for connection in connections
            ):
                raise ValueError("Join document archives at the outer transaction boundary")
            yield False
            return
        try:
            with lifecycle_transaction(self.engine) as connection:
                for document in documents:
                    document.pending.connection = connection
                try:
                    yield True
                finally:
                    for document in documents:
                        document.pending.connection = None
        except SQLAlchemyError:
            raise OSError("Document archive transaction failed") from None

    def exists(self, name):
        """Check the active database only, never a stale legacy file."""
        key = self._key(name)
        try:
            with (
                nullcontext(self.pending.connection)
                if getattr(self.pending, "connection", None) is not None
                else self.engine.connect() as connection
            ):
                return connection.scalar(select(DOCUMENTS.c.name).where(key)) is not None
        except SQLAlchemyError:
            raise OSError("Document archive read failed") from None

    def _read_scope(self, forecast=False):
        """Keep multi-statement forecast reads concurrent-safe under the app writer guard."""
        active = getattr(self.pending, "connection", None)
        if active is not None:
            return nullcontext(active)
        return lifecycle_transaction(self.engine) if forecast else self.engine.connect()

    def read(self, name):
        """Read detached JSON, preserving explicit missing/corrupt historical data errors."""
        key = self._key(name)
        try:
            shared = is_appliance_snapshot(self.namespace, name)
            with self._read_scope(shared or archive_has_blocks(self.namespace, name)) as connection:
                row = connection.execute(
                    select(DOCUMENTS.c.payload, DOCUMENTS.c.encoding).where(key)
                ).first()
                if row is None:
                    raise FileNotFoundError("Archived document is missing")
                payload = _decode_document(row.payload, row.encoding)
                if shared:
                    return unpack_appliance_snapshot(connection, payload)
                return unpack_document(connection, payload)
        except SQLAlchemyError:
            raise OSError("Document archive read failed") from None

    def read_many(self, names):
        """Snapshot known document pointers. Missing identities remain absent."""
        names = tuple(dict.fromkeys(names))
        for name in names:
            self._key(name)
        if not names:
            return {}
        shared = any(is_appliance_snapshot(self.namespace, name) for name in names)
        forecast = any(archive_has_blocks(self.namespace, name) for name in names)
        try:
            with self._read_scope(shared or forecast) as connection:
                rows = connection.execute(
                    select(DOCUMENTS.c.name, DOCUMENTS.c.payload, DOCUMENTS.c.encoding).where(
                        DOCUMENTS.c.namespace == self.namespace, DOCUMENTS.c.name.in_(names)
                    )
                ).all()
                values = dict(_decode_named_documents(rows))
                snapshots = unpack_appliance_snapshots(
                    connection,
                    {
                        name: values.pop(name)
                        for name in names
                        if name in values and is_appliance_snapshot(self.namespace, name)
                    },
                )
                return {**unpack_documents(connection, values.items()), **snapshots}
        except SQLAlchemyError:
            raise OSError("Document archive read failed") from None

    def document_ids(self, names):
        """Get numeric IDs in the writer transaction using bounded lookups."""
        return {
            name: identity
            for batch in batched(names, ARCHIVE_BATCH_ROWS)
            for name, identity in document_ids(
                self.pending.connection, self.namespace, batch
            ).items()
        }

    def write_appliance_snapshot(self, name, body, *, preserve=()):
        """Publish the manifest and all its version dependencies atomically."""
        if not is_appliance_snapshot(self.namespace, name):
            raise ValueError("Invalid appliance snapshot address")
        with self.transaction():
            manifest, references = pack_appliance_snapshot(self, json.loads(_serialize(body)))
            self.write(name, manifest, references=references)
            if preserve:
                _replace_links(
                    self.pending.connection,
                    DOCUMENT_LINK_OWNERS.c.document_id,
                    {self.document_ids((name,))[name]: reference_keys(references) | set(preserve)},
                )

    def write(self, name, value, *, references=()):
        """Persist finite JSON and the exact document dependencies in one transaction."""
        key = self._key(name)
        serialized = _serialize(value)
        document = json.loads(serialized)
        forecast = archive_has_blocks(self.namespace, name)
        with self.transaction():
            connection = self.pending.connection
            if forecast:
                payload, block_ids = pack_forecast(
                    connection,
                    document,
                    share_selection=self.namespace == "demand"
                    and name.startswith("consumer-forecast-"),
                    share_weather_runs=archive_shares_weather_runs(self.namespace, name),
                )
            else:
                payload = serialized
            encoding, encoded = pack_binary_payload(payload.encode("utf-8"))
            existing = connection.execute(
                select(DOCUMENTS.c.id, DOCUMENT_METADATA.c.document_id)
                .select_from(DOCUMENTS.outerjoin(DOCUMENT_METADATA))
                .where(key)
            ).first()
            if existing is None:
                document_id = next_archive_id(connection, DOCUMENTS)
                connection.execute(
                    DOCUMENTS.insert().values(
                        id=document_id,
                        namespace=self.namespace,
                        name=name,
                        payload=encoded,
                        encoding=encoding,
                    )
                )
                metadata_exists = False
            else:
                document_id, indexed_id = existing
                metadata_exists = indexed_id is not None
                connection.execute(
                    DOCUMENTS.update()
                    .where(DOCUMENTS.c.id == document_id)
                    .values(payload=encoded, encoding=encoding)
                )
            if forecast:
                replace_forecast_links(
                    connection, document_id, block_ids, new_document=existing is None
                )
            index_document(
                connection,
                DocumentIndexRequest(
                    self.namespace,
                    name,
                    document,
                    references=references,
                    document_id=document_id,
                    metadata_exists=metadata_exists,
                ),
            )

    def ensure_unchanged(self, values, *, references=None):
        """Repair expected retained documents missing content, metadata or outgoing links."""
        if not values:
            return
        with self.transaction():
            references = references or {}
            for batch in batched(values.items(), ARCHIVE_BATCH_ROWS):
                names = tuple(name for name, _ in batch)
                for name in names:
                    self._key(name)
                existing = self._indexed_payloads(names)
                self._restore_indexed_forecasts(existing)
                for name, value in batch:
                    serialized = _serialize(value)
                    targets = tuple(references.get(name, ()))
                    expected = serialized, reference_keys(targets)
                    if existing.get(name) == expected:
                        continue
                    self.write(name, value, references=targets)

    def _restore_indexed_forecasts(self, existing):
        """Compare retained forecasts in the same canonical encoding as other documents."""
        forecasts = tuple(
            (name, payload)
            for name, (payload, _links) in existing.items()
            if payload is not None and payload.startswith(FORECAST_PAYLOAD_PREFIX)
        )
        for name, restored in iter_unpacked_documents(self.pending.connection, forecasts):
            existing[name] = _serialize(restored), existing[name][1]

    def _indexed_payloads(self, names):
        """Read payload and exact reference index state together in the writer transaction."""
        documents = (
            DOCUMENTS.join(DOCUMENT_METADATA)
            .outerjoin(DOCUMENT_LINK_OWNERS)
            .outerjoin(DOCUMENT_LINKS)
            .outerjoin(DOCUMENT_LINK_TARGETS)
        )
        rows = self.pending.connection.execute(
            select(
                DOCUMENTS.c.name,
                DOCUMENTS.c.payload,
                DOCUMENTS.c.encoding,
                DOCUMENT_LINK_TARGETS.c.target_hash,
            )
            .select_from(documents)
            .where(DOCUMENTS.c.namespace == self.namespace, DOCUMENTS.c.name.in_(names))
        )
        indexed = {}
        for name, payload, encoding, reference in rows:
            if name not in indexed:
                try:
                    decoded = _decode_document(payload, encoding)
                except (UnicodeError, ValueError):
                    # Only reconciliation with authoritative expected content may repair it.
                    decoded = None
                indexed[name] = (decoded, set())
            _, links = indexed[name]
            if reference is not None:
                links.add(reference)
        return indexed

    def first_before(self, prefix, boundary):
        """Read the first namespace-owned document below a lexical boundary without scanning payloads."""
        self._key(prefix)
        self._key(boundary)
        try:
            shared = _can_include_appliance_snapshot(self.namespace, prefix)
            with self._read_scope(shared or self.namespace in {"demand", "solar"}) as connection:
                row = connection.execute(
                    select(DOCUMENTS.c.name, DOCUMENTS.c.payload, DOCUMENTS.c.encoding)
                    .where(
                        DOCUMENTS.c.namespace == self.namespace,
                        DOCUMENTS.c.name >= prefix,
                        DOCUMENTS.c.name.startswith(prefix, autoescape=True),
                        DOCUMENTS.c.name < boundary,
                    )
                    .order_by(DOCUMENTS.c.name)
                    .limit(1)
                ).first()
                if row is None:
                    return None
                payload = _decode_document(row.payload, row.encoding)
                if is_appliance_snapshot(self.namespace, row.name):
                    return row.name, unpack_appliance_snapshot(connection, payload)
                return row.name, unpack_document(connection, payload)
        except SQLAlchemyError:
            raise OSError("Document archive read failed") from None

    def delete(self, name):
        """Idempotently delete one exact namespace-owned identity in the shared transaction."""
        key = self._key(name)
        with self.transaction():
            connection = self.pending.connection
            document_id = connection.scalar(select(DOCUMENTS.c.id).where(key))
            if document_id is not None:
                set_ids = forecast_set_ids(connection, (document_id,))
                forget_documents(connection, (document_id,))
                connection.execute(DOCUMENTS.delete().where(DOCUMENTS.c.id == document_id))
                collect_unused_forecast_sets(connection, set_ids)

    def _shared_prefix_pages(self, prefix):
        """Close the SQL cursor before reading blocks, including on MySQL streaming drivers."""
        cursor = ""
        while True:
            with self._read_scope(forecast=True) as connection:
                rows = connection.execute(
                    select(DOCUMENTS.c.name, DOCUMENTS.c.payload, DOCUMENTS.c.encoding)
                    .where(
                        DOCUMENTS.c.namespace == self.namespace,
                        DOCUMENTS.c.name.startswith(prefix, autoescape=True),
                        DOCUMENTS.c.name > cursor,
                    )
                    .order_by(DOCUMENTS.c.name)
                    .limit(ARCHIVE_BATCH_ROWS)
                ).all()
                payloads = dict(_decode_named_documents(rows))
                snapshots = unpack_appliance_snapshots(
                    connection,
                    {
                        name: payload
                        for name, payload in payloads.items()
                        if is_appliance_snapshot(self.namespace, name)
                    },
                )
                other = unpack_documents(
                    connection,
                    ((name, value) for name, value in payloads.items() if name not in snapshots),
                )
            yield from (snapshots[name] if name in snapshots else other[name] for name in payloads)
            if len(rows) < ARCHIVE_BATCH_ROWS:
                return
            cursor = rows[-1].name

    def iter_prefix(self, prefix):
        """Stream namespace-bound JSON, keeping forecast block reads within a bounded page."""
        self._key(prefix)
        try:
            if self.namespace in {"demand", "solar"} or _can_include_appliance_snapshot(
                self.namespace, prefix
            ):
                yield from self._shared_prefix_pages(prefix)
                return
            with self._read_scope() as connection:
                rows = connection.execute(
                    select(DOCUMENTS.c.payload, DOCUMENTS.c.encoding)
                    .where(
                        DOCUMENTS.c.namespace == self.namespace,
                        DOCUMENTS.c.name.startswith(prefix, autoescape=True),
                    )
                    .execution_options(yield_per=ARCHIVE_BATCH_ROWS)
                )
                for payload, encoding in rows:
                    yield unpack_document(connection, _decode_document(payload, encoding))
        except SQLAlchemyError:
            raise OSError("Document archive read failed") from None
