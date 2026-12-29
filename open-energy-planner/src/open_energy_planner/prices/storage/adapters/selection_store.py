"""SQLAlchemy storage adapter for matched forecasts and atomic daily assessments."""

from itertools import batched
from pathlib import Path

from sqlalchemy import case, create_engine, func, null, select, tuple_, union_all
from sqlalchemy.engine import URL, Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

from open_energy_planner.prices.model import aware
from open_energy_planner.prices.policy import LEAD_BUCKET_COUNT
from open_energy_planner.prices.selection import ForecastScore
from open_energy_planner.prices.storage.adapters.queries.selection import load_states
from open_energy_planner.storage.adapters.lifecycle.archive_ids import intern_archive_ids
from open_energy_planner.storage.adapters.lifecycle.schema import (
    ACTUALS,
    COMPARISON_DECISIONS,
    COMPARISON_PAIRS,
    DECISIONS,
    PAIRS,
    PRICE_VERSIONS,
    SCHEMA,
    SELECTION_TABLES,
)
from open_energy_planner.storage.adapters.lifecycle.transactions import lifecycle_transaction

SQLITE_BUSY_TIMEOUT_SECONDS = 5
# A source-identified pair binds ten values. Keep each statement below 999 parameters.
EVIDENCE_BATCH_ROWS = 96


class SqlAlchemySelectionStore:
    """Own connections/SQL, keeping native database objects out of source-selection policy.

    A supplied SQLAlchemy Engine selects the backend. There is no silent local
    fallback on server failures. Writes share the app engine's complete writer guard.
    Schema creation is idempotent and uses only OEP-prefixed tables. Runtime updates use a single transaction across all tables.
    """

    def __init__(self, engine: Engine, *, sources=None):
        """Borrow a composition-owned engine. Defer schema work to guarded storage calls."""
        self.engine = engine
        self.pairs = COMPARISON_PAIRS if sources else PAIRS
        self.decisions = COMPARISON_DECISIONS if sources else DECISIONS
        self.identities = (
            dict(zip(("primary_source", "alternative_source"), sources)) if sources else {}
        )
        self.initialized = False
        self.path = (
            Path(engine.url.database)
            if engine.dialect.name == "sqlite" and engine.url.database
            else None
        )

    @classmethod
    def local(cls, directory):
        """Open unpooled SQLite storage for adapter tests. App runtime borrows its active engine."""
        path = Path(directory) / "prices" / "selection.sqlite3"
        path.parent.mkdir(parents=True, exist_ok=True)
        return cls(
            create_engine(
                URL.create("sqlite", database=str(path)),
                connect_args={"timeout": SQLITE_BUSY_TIMEOUT_SECONDS},
                poolclass=NullPool,
            )
        )

    def _initialize(self):
        """Initialize standalone price tables under the shared writer guard.

        The app-owned database already has these tables when the adapter opens.
        Existing index definitions are owned by the database schema version.
        """
        if not self.initialized:
            with lifecycle_transaction(self.engine) as connection:
                SCHEMA.create_all(connection, tables=SELECTION_TABLES)
            self.initialized = True

    def _scope(self, table):
        """Keep every comparison isolated by its explicit provider identities."""
        return tuple(table.c[name] == value for name, value in self.identities.items())

    def load(self, area):
        """Restore persisted decisions or raise a sanitized fault without exposing connection credentials."""
        try:
            self._initialize()
            with self.engine.connect() as connection:
                return load_states(connection, area, self.decisions, self.identities)
        except SQLAlchemyError:
            raise OSError("forecast_selection_storage_unavailable") from None

    def update(self, area, pairs, actuals, day, window_start, decide):
        """Commit paired evidence, truth and daily policy decisions atomically on any supported dialect."""
        try:
            self._initialize()
            with lifecycle_transaction(self.engine) as connection:
                self._store_actuals(connection, area, actuals)
                self._append_pairs(connection, area, pairs)
                return self._assess_pending_buckets(connection, area, day, window_start, decide)
        except SQLAlchemyError:
            raise OSError("forecast_selection_storage_unavailable") from None

    def _store_actuals(self, connection, area, actuals):
        """Upsert published prices in bounded groups, keeping the final observation per target."""
        latest = {aware(actual.target).isoformat(): actual for actual in actuals}
        versions, _ = intern_archive_ids(
            connection,
            PRICE_VERSIONS,
            PRICE_VERSIONS.c.identity,
            dict.fromkeys(actual.version for actual in latest.values()),
        )
        scope = ACTUALS.c.area == area
        target = ACTUALS.c.target
        for keys in batched(latest, EVIDENCE_BATCH_ROWS):
            existing = {
                row.target: (row.price, row.version)
                for row in connection.execute(
                    select(target, ACTUALS.c.price, ACTUALS.c.version).where(
                        scope, target.in_(keys)
                    )
                )
            }
            inserts = [
                {
                    "area": area,
                    "target": key,
                    "price": latest[key].price,
                    "version": versions[latest[key].version],
                }
                for key in keys
                if key not in existing
            ]
            if inserts:
                connection.execute(ACTUALS.insert().values(inserts))
            if replacements := {
                key: latest[key]
                for key, evidence in existing.items()
                if evidence != (latest[key].price, versions[latest[key].version])
            }:
                self._replace_actuals(connection, scope, replacements, versions)

    @staticmethod
    def _replace_actuals(connection, scope, replacements, versions):
        """Apply different corrections to one bounded group in a single statement."""
        target = ACTUALS.c.target
        connection.execute(
            ACTUALS.update()
            .where(scope, target.in_(list(replacements)))
            .values(
                price=case(
                    *((target == key, actual.price) for key, actual in replacements.items())
                ),
                version=case(
                    *(
                        (target == key, versions[actual.version])
                        for key, actual in replacements.items()
                    )
                ),
            )
        )

    def _append_pairs(self, connection, area, pairs):
        """Retain the first receipt for each pair and reject targets with published truth."""
        first = {}
        for pair in pairs:
            key = pair.bucket, aware(pair.cohort).isoformat(), aware(pair.target).isoformat()
            first.setdefault(key, pair)
        accepted = [
            key
            for keys in batched(first, EVIDENCE_BATCH_ROWS)
            for key in self._unseen_pair_keys(connection, area, keys)
        ]
        versions, _ = intern_archive_ids(
            connection,
            PRICE_VERSIONS,
            PRICE_VERSIONS.c.identity,
            dict.fromkeys(
                version
                for key in accepted
                for version in (first[key].primary_version, first[key].alternative_version)
            ),
        )
        for keys in batched(accepted, EVIDENCE_BATCH_ROWS):
            inserts = [
                {
                    **self.identities,
                    "area": area,
                    "bucket": key[0],
                    "cohort": key[1],
                    "target": key[2],
                    "primary_price": first[key].primary_price,
                    "alternative_price": first[key].alternative_price,
                    "primary_version": versions[first[key].primary_version],
                    "alternative_version": versions[first[key].alternative_version],
                }
                for key in keys
            ]
            connection.execute(self.pairs.insert().values(inserts))

    def _unseen_pair_keys(self, connection, area, keys):
        """Read truth and existing receipts in one bounded preflight."""
        target = ACTUALS.c.target
        table = self.pairs
        identity = table.c.bucket, table.c.cohort, table.c.target
        receipts = select(*identity).where(
            table.c.area == area, tuple_(*identity).in_(keys), *self._scope(table)
        )
        truth = select(null(), null(), target).where(
            ACTUALS.c.area == area, target.in_({key[2] for key in keys})
        )
        published, retained = set(), set()
        for bucket, cohort, start in connection.execute(union_all(receipts, truth)):
            if bucket is None:
                published.add(start)
            else:
                retained.add((bucket, cohort, start))
        return tuple(key for key in keys if key[2] not in published and key not in retained)

    def _assess_pending_buckets(self, connection, area, day, window_start, decide):
        """Append pending assessments and return the latest persisted decisions."""
        states = load_states(connection, area, self.decisions, self.identities)
        assessed_on = day.date().isoformat()
        pending = {
            bucket: states.get(bucket, {})
            for bucket in range(LEAD_BUCKET_COUNT)
            if states.get(bucket, {}).get("assessed_on") != assessed_on
        }
        if not pending:
            return states

        scored = self._matched_hours(connection, area, pending, (window_start, day))
        decisions = [
            self._decision_row(area, bucket, decide(old, _score(scored[bucket]), day))
            for bucket, old in pending.items()
        ]
        connection.execute(self.decisions.insert().values(decisions))
        return load_states(connection, area, self.decisions, self.identities)

    def _matched_hours(self, connection, area, buckets, window):
        """Group each pending bucket's recent published matches by the original target hour."""
        start, end = window
        pair = self.pairs
        result = {bucket: [] for bucket in buckets}
        rows = connection.execute(
            select(
                pair.c.bucket,
                pair.c.target,
                func.avg(func.abs(pair.c.primary_price - ACTUALS.c.price)),
                func.avg(func.abs(pair.c.alternative_price - ACTUALS.c.price)),
            )
            .join(ACTUALS, (pair.c.area == ACTUALS.c.area) & (pair.c.target == ACTUALS.c.target))
            .where(
                *self._scope(pair),
                pair.c.area == area,
                pair.c.bucket.in_(tuple(buckets)),
                pair.c.target >= start.isoformat(),
                pair.c.target < end.isoformat(),
            )
            .group_by(pair.c.bucket, pair.c.target)
            .order_by(pair.c.bucket, pair.c.target)
        )
        for bucket, target, primary, alternative in rows:
            result[bucket].append((target, primary, alternative))
        return result

    def _decision_row(self, area, bucket, decision):
        """Persist the policy result under its original market and provider identities."""
        return {
            **self.identities,
            "area": area,
            "bucket": bucket,
            "day": decision["assessed_on"],
            "preferred": decision["preferred_source"],
            "challenger": decision["challenger"],
            "streak": decision["streak"],
            "primary_mae": decision["primary_mae"],
            "alternative_mae": decision["alternative_mae"],
            "hours": decision["matched_hours"],
            "days": decision["settled_days"],
            "reason": decision["reason"],
        }


def _score(rows):
    """Weight each matched hour equally after averaging its original receipts."""
    count = len(rows)
    return ForecastScore(
        sum(primary for _, primary, _ in rows) / count if count else None,
        sum(alternative for _, _, alternative in rows) / count if count else None,
        count,
        len({target[:10] for target, _, _ in rows}),
    )
