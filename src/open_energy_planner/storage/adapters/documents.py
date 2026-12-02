"""Transactional SQLAlchemy documents for durable configuration and source/model archives."""

import json
from contextlib import contextmanager, nullcontext
from itertools import batched
from threading import local

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from open_energy_planner.storage.adapters.lifecycle.document_references import (
    DOCUMENT_OWNER,
    forget_documents,
    index_document,
    reference_hashes,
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
from open_energy_planner.storage.adapters.payloads import decode_payload, encode_payload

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

    def read(self, name):
        """Read detached JSON, preserving explicit missing/corrupt historical data errors."""
        key = self._key(name)
        try:
            with (
                nullcontext(self.pending.connection)
                if getattr(self.pending, "connection", None) is not None
                else self.engine.connect() as connection
            ):
                payload = connection.scalar(select(DOCUMENTS.c.payload).where(key))
        except SQLAlchemyError:
            raise OSError("Document archive read failed") from None
        if payload is None:
            raise FileNotFoundError("Archived document is missing")
        return json.loads(decode_payload(payload))

    def read_many(self, names):
        """Snapshot known document pointers in one SQL statement. Missing identities remain absent."""
        names = tuple(dict.fromkeys(names))
        for name in names:
            self._key(name)
        if not names:
            return {}
        try:
            with (
                nullcontext(self.pending.connection)
                if getattr(self.pending, "connection", None) is not None
                else self.engine.connect() as connection
            ):
                rows = connection.execute(
                    select(DOCUMENTS.c.name, DOCUMENTS.c.payload).where(
                        DOCUMENTS.c.namespace == self.namespace, DOCUMENTS.c.name.in_(names)
                    )
                ).all()
        except SQLAlchemyError:
            raise OSError("Document archive read failed") from None
        return {name: json.loads(decode_payload(payload)) for name, payload in rows}

    def write(self, name, value):
        """Persist finite JSON without exposing connection parameters in errors."""
        key = self._key(name)
        serialized = _serialize(value)
        payload = encode_payload(serialized)
        with self.transaction():
            connection = self.pending.connection
            metadata_key = (DOCUMENT_METADATA.c.namespace == self.namespace) & (
                DOCUMENT_METADATA.c.name == name
            )
            document_exists, metadata_exists = connection.execute(
                select(
                    select(DOCUMENTS.c.name).where(key).exists(),
                    select(DOCUMENT_METADATA.c.name).where(metadata_key).exists(),
                )
            ).one()
            if document_exists:
                connection.execute(DOCUMENTS.update().where(key).values(payload=payload))
            else:
                connection.execute(
                    DOCUMENTS.insert().values(namespace=self.namespace, name=name, payload=payload)
                )
            index_document(
                connection,
                self.namespace,
                name,
                json.loads(serialized),
                metadata_exists=metadata_exists,
            )

    def ensure_unchanged(self, values):
        """Repair expected retained documents missing content, metadata or outgoing links."""
        if not values:
            return
        with self.transaction():
            for batch in batched(values.items(), ARCHIVE_BATCH_ROWS):
                names = tuple(name for name, _ in batch)
                for name in names:
                    self._key(name)
                existing = self._indexed_payloads(names)
                for name, value in batch:
                    serialized = _serialize(value)
                    expected = encode_payload(serialized), reference_hashes(json.loads(serialized))
                    if existing.get(name) != expected:
                        self.write(name, value)

    def _indexed_payloads(self, names):
        """Read payload and exact reference index state together in the writer transaction."""
        documents = (
            DOCUMENTS.join(
                DOCUMENT_METADATA,
                (DOCUMENT_METADATA.c.namespace == DOCUMENTS.c.namespace)
                & (DOCUMENT_METADATA.c.name == DOCUMENTS.c.name),
            )
            .outerjoin(
                DOCUMENT_LINK_OWNERS,
                (DOCUMENT_LINK_OWNERS.c.owner_kind == DOCUMENT_OWNER)
                & (DOCUMENT_LINK_OWNERS.c.owner_namespace == DOCUMENTS.c.namespace)
                & (DOCUMENT_LINK_OWNERS.c.owner_name == DOCUMENTS.c.name),
            )
            .outerjoin(DOCUMENT_LINKS)
            .outerjoin(DOCUMENT_LINK_TARGETS)
        )
        rows = self.pending.connection.execute(
            select(DOCUMENTS.c.name, DOCUMENTS.c.payload, DOCUMENT_LINK_TARGETS.c.target_hash)
            .select_from(documents)
            .where(DOCUMENTS.c.namespace == self.namespace, DOCUMENTS.c.name.in_(names))
        )
        indexed = {}
        for name, payload, reference in rows:
            _, links = indexed.setdefault(name, (payload, set()))
            if reference is not None:
                links.add(reference)
        return indexed

    def first_before(self, prefix, boundary):
        """Read the first namespace-owned document below a lexical boundary without scanning payloads."""
        self._key(prefix)
        self._key(boundary)
        try:
            with (
                nullcontext(self.pending.connection)
                if getattr(self.pending, "connection", None) is not None
                else self.engine.connect() as connection
            ):
                row = connection.execute(
                    select(DOCUMENTS.c.name, DOCUMENTS.c.payload)
                    .where(
                        DOCUMENTS.c.namespace == self.namespace,
                        DOCUMENTS.c.name >= prefix,
                        DOCUMENTS.c.name.startswith(prefix, autoescape=True),
                        DOCUMENTS.c.name < boundary,
                    )
                    .order_by(DOCUMENTS.c.name)
                    .limit(1)
                ).first()
        except SQLAlchemyError:
            raise OSError("Document archive read failed") from None
        return (row.name, json.loads(decode_payload(row.payload))) if row else None

    def delete(self, name):
        """Idempotently delete one exact namespace-owned identity in the shared transaction."""
        key = self._key(name)
        with self.transaction():
            self.pending.connection.execute(DOCUMENTS.delete().where(key))
            forget_documents(self.pending.connection, self.namespace, (name,))

    def iter_prefix(self, prefix):
        """Stream namespace-bound JSON, reusing an active transaction and bounding reconstruction memory."""
        self._key(prefix)
        try:
            with (
                nullcontext(self.pending.connection)
                if getattr(self.pending, "connection", None) is not None
                else self.engine.connect() as connection
            ):
                rows = connection.execute(
                    select(DOCUMENTS.c.payload)
                    .where(
                        DOCUMENTS.c.namespace == self.namespace,
                        DOCUMENTS.c.name.startswith(prefix, autoescape=True),
                    )
                    .execution_options(yield_per=ARCHIVE_BATCH_ROWS)
                )
                for (payload,) in rows:
                    yield json.loads(decode_payload(payload))
        except SQLAlchemyError:
            raise OSError("Document archive read failed") from None
