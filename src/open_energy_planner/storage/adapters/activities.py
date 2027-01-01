"""Retain seven days of detached activity evidence in the app-owned database."""

import json
from datetime import timedelta
from itertools import batched

from sqlalchemy import case, delete, select
from sqlalchemy.exc import SQLAlchemyError

from .lifecycle.schema import ACTIVITIES
from .lifecycle.transactions import lifecycle_transaction
from .payloads import binary_payload_fields, unpack_binary_payload

# Each interruption uses five bind values. Stay below the smallest supported
# SQLite parameter limit while keeping the same statement shape across backends.
RESTART_UPDATE_BATCH_SIZE = 128


class ActivityStore:
    """Borrow the active engine and share its complete writer guard. Transfers include the shared table."""

    def __init__(self, engine):
        """Keep connection ownership with the app."""
        self.engine = engine

    def finished(self, identity, owner, kind):
        """Check the durable receipt for an already delivered result."""
        query = select(ACTIVITIES.c.id).where(
            ACTIVITIES.c.id == identity,
            ACTIVITIES.c.owner == owner,
            ACTIVITIES.c.kind == kind,
            ACTIVITIES.c.state.in_(("completed", "failed", "skipped")),
        )
        try:
            with self.engine.connect() as connection:
                return connection.scalar(query) is not None
        except SQLAlchemyError:
            raise OSError("Activity history could not be read") from None

    def write(self, row, now):
        """Atomically upsert an execution and expire old history."""
        values = {key: row[key] for key in ("id", "started_at", "owner", "kind", "state")}
        values.update(binary_payload_fields(json.dumps(row, allow_nan=False)))
        try:
            with lifecycle_transaction(self.engine) as connection:
                connection.execute(
                    delete(ACTIVITIES).where(
                        ACTIVITIES.c.started_at < (now - timedelta(days=7)).isoformat()
                    )
                )
                existing = connection.scalar(
                    select(ACTIVITIES.c.id).where(ACTIVITIES.c.id == row["id"])
                )
                if existing:
                    connection.execute(
                        ACTIVITIES.update().where(ACTIVITIES.c.id == row["id"]).values(**values)
                    )
                else:
                    connection.execute(ACTIVITIES.insert().values(**values))
        except SQLAlchemyError:
            raise OSError("Activity history could not be saved") from None

    def read(self, start, end, before=None, limit=100, kind=None):
        """Return newest-first detached rows within the half-open UTC date range.

        The optional before cursor is (started_at, id), both ISO/string values.
        Ordering is descending by start and identity, including equal starts once.
        OSError hides backend failures. Invalid stored JSON raises ValueError.
        """
        query = select(ACTIVITIES.c.payload, ACTIVITIES.c.encoding).where(
            ACTIVITIES.c.started_at >= start.isoformat(), ACTIVITIES.c.started_at < end.isoformat()
        )
        if kind:
            query = query.where(ACTIVITIES.c.kind == kind)
        if before:
            stamp, identity = before
            query = query.where(
                (ACTIVITIES.c.started_at < stamp)
                | ((ACTIVITIES.c.started_at == stamp) & (ACTIVITIES.c.id < identity))
            )
        query = query.order_by(ACTIVITIES.c.started_at.desc(), ACTIVITIES.c.id.desc()).limit(limit)
        try:
            with self.engine.connect() as connection:
                return [
                    json.loads(unpack_binary_payload(encoding, payload))
                    for payload, encoding in connection.execute(query)
                ]
        except SQLAlchemyError:
            raise OSError("Activity history could not be read") from None

    def prune(self, now):
        """Expire idle installations too, without requiring a new execution or a UI read."""
        try:
            with lifecycle_transaction(self.engine) as connection:
                connection.execute(
                    delete(ACTIVITIES).where(
                        ACTIVITIES.c.started_at < (now - timedelta(days=7)).isoformat()
                    )
                )
        except SQLAlchemyError:
            raise OSError("Activity retention could not be updated") from None

    def restart(self, now):
        """Prune expired rows and mark running executions interrupted at aware now.

        Returns:
            A tuple containing the (owner, kind) pairs whose latest completed or
            failed outcome is failed, and the highest retained finished sequence
            among those terminal outcomes (zero when absent).

        Raises:
            OSError: Backend recovery failed, without exposing backend details.
            ValueError: Retained JSON or sequence values are corrupt.
            KeyError: A retained payload lacks a required field.
            TypeError: Retained sequence values cannot be compared.
        """
        try:
            return self._restart(now)
        except SQLAlchemyError:
            raise OSError("Activity history could not be recovered") from None

    def _interrupt_running(self, connection, now):
        """Interrupt retained unfinished rows in bounded batches within the recovery transaction."""
        running = select(ACTIVITIES.c.payload, ACTIVITIES.c.encoding).where(
            ACTIVITIES.c.state == "running"
        )
        finished_at = now.isoformat()
        replacements = []
        for payload, encoding in connection.execute(running):
            row = json.loads(unpack_binary_payload(encoding, payload))
            row.update(
                state="interrupted",
                finished_at=finished_at,
                detail="Restarted before a definitive outcome was recorded.",
            )
            replacements.append((row["id"], binary_payload_fields(json.dumps(row))))
        for entries in batched(replacements, RESTART_UPDATE_BATCH_SIZE):
            payloads = {identity: fields["payload"] for identity, fields in entries}
            encodings = {identity: fields["encoding"] for identity, fields in entries}
            interrupt = (
                ACTIVITIES.update()
                .where(ACTIVITIES.c.id.in_(payloads))
                .values(
                    state="interrupted",
                    payload=case(payloads, value=ACTIVITIES.c.id),
                    encoding=case(encodings, value=ACTIVITIES.c.id),
                )
            )
            connection.execute(interrupt)

    def _restart(self, now):
        """A lost process cannot claim completion or failure for its unfinished work."""
        with lifecycle_transaction(self.engine) as connection:
            connection.execute(
                delete(ACTIVITIES).where(
                    ACTIVITIES.c.started_at < (now - timedelta(days=7)).isoformat()
                )
            )
            self._interrupt_running(connection, now)
            latest, sequence = {}, 0
            for payload, encoding in connection.execute(
                select(ACTIVITIES.c.payload, ACTIVITIES.c.encoding)
                .where(ACTIVITIES.c.state.in_(("completed", "failed")))
                .execution_options(yield_per=128)
            ):
                row = json.loads(unpack_binary_payload(encoding, payload))
                sequence = max(sequence, row.get("finished_sequence", 0))
                key = row["owner"], row["kind"]
                order = (
                    row.get("finished_at") or row["started_at"],
                    row.get("finished_sequence", 0),
                    row["id"],
                    row["state"],
                )
                if key not in latest or order > latest[key]:
                    latest[key] = order
            return {key for key, order in latest.items() if order[-1] == "failed"}, sequence
