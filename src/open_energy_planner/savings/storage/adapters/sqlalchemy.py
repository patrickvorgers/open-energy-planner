"""Portable indexed settlement reads and atomic evidence/state commits on the app engine."""

import json
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta
from itertools import batched

from sqlalchemy import String, func, literal, null, select
from sqlalchemy.exc import SQLAlchemyError

from open_energy_planner.savings.inventory import INVENTORY_DOCUMENT_PREFIX, chart_battery_activity
from open_energy_planner.savings.model import (
    CASH_COMPONENTS,
    CASH_POLICY_VERSION,
    DAILY_PROGRESS_DOCUMENT,
    MAX_BATCH_INTERVALS,
)
from open_energy_planner.storage.adapters.lifecycle.archive_ids import (
    archive_id_seed,
    next_archive_id,
)
from open_energy_planner.storage.adapters.lifecycle.compact_types import UtcCalendarDay
from open_energy_planner.storage.adapters.lifecycle.evidence import activation_history
from open_energy_planner.storage.adapters.lifecycle.schema import (
    DOCUMENTS,
    PRICE_VERSIONS,
    PUBLISHED_PRICES,
    SAVINGS_DAYS,
    SAVINGS_UNCAPPED_DAYS,
    SETTLEMENT_EVALUATIONS,
    SETTLEMENT_FRAMES,
)
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import canonical, digest
from open_energy_planner.storage.adapters.lifecycle.transactions import (
    archive_snapshot,
    lifecycle_transaction,
)
from open_energy_planner.storage.adapters.payloads import (
    binary_payload_fields,
    unpack_binary_payload,
)

MAX_DETAIL_INTERVALS = 96
DAILY_CHART_WINDOW_DAYS = 366
DAILY_SCENARIOS = ("actual", "reference", "without_battery")
CASH_SCENARIOS = ("actual", "without_battery")
TOTAL_KEYS = (
    "purchase",
    "sale",
    "bonus",
    "grid_cash",
    "wear",
    "inventory_change",
    "economic_cost",
    "import_kwh",
    "export_kwh",
)


def stamp(instant):
    """Use fixed-width UTC keys so chronology is portable across all four backends."""
    from datetime import datetime

    from open_energy_planner.prices.model import aware

    if isinstance(instant, str):
        instant = datetime.fromisoformat(instant)
    return aware(instant).isoformat(timespec="microseconds")


def _daily_report_values(report):
    """Project the complete archive and optional indexed values for one day."""
    values = {
        "end": stamp(report["end"]),
        "day": report["day"],
        "timezone": report["timezone"],
        "currency": report["currency"],
        "market_area": report["market_area"],
        "finalized_at": report["finalized_at"],
        **binary_payload_fields(canonical(report)),
        "payload_hash": digest(report),
        "savings": report.get("savings"),
        "avoided_import_kwh": report.get("avoided_import_kwh"),
        "comparison_seconds": report.get("comparison_seconds", 0.0),
        "battery_savings": report.get("battery_savings"),
        "battery_comparison_seconds": report.get("battery_comparison_seconds", 0.0),
        "self_consumption_savings": report.get("self_consumption_savings"),
        "self_consumption_comparison_seconds": report.get(
            "self_consumption_comparison_seconds", 0.0
        ),
    }
    scenarios = report["scenarios"]
    for scenario in DAILY_SCENARIOS:
        evidence = scenarios.get(scenario, {})
        totals = evidence.get("totals")
        values.update(
            {
                f"{scenario}_{total_key}": totals.get(total_key) if totals is not None else None
                for total_key in TOTAL_KEYS
            }
        )
        values[f"{scenario}_coverage_seconds"] = evidence.get("coverage_seconds", 0.0)
    return values


def _replace_daily_cash(connection, day_id, report, values):
    """Rebuild the matching cash index under the caller's report transaction."""
    connection.execute(
        SAVINGS_UNCAPPED_DAYS.delete().where(SAVINGS_UNCAPPED_DAYS.c.day_id == day_id)
    )
    if report["policy"] != CASH_POLICY_VERSION:
        return
    connection.execute(
        SAVINGS_UNCAPPED_DAYS.insert().values(
            day_id=day_id,
            end=values["end"],
            day=values["day"],
            currency=values["currency"],
            **report["cash"],
            **{
                f"{kind}_{component}": value
                for kind, amounts in (report["matched_components"] or {}).items()
                for component, value in amounts.items()
            },
        )
    )


def _advance_daily_progress(documents, report, next_day):
    """Advance retry progress and the finalized capture boundary in the same transaction."""
    documents.write(DAILY_PROGRESS_DOCUMENT, {"next": next_day, "timezone": report["timezone"]})
    if report["finalized_at"] is None:
        return
    capture = documents.read("capture.json") if documents.exists("capture.json") else None
    if capture is None or datetime.fromisoformat(capture["end"]) < datetime.fromisoformat(
        report["end"]
    ):
        documents.write("capture.json", {"end": report["end"]})


def _add_cash_breakdown(totals):
    """Expose matched components only when the aggregate has shared evidence."""
    breakdown = {}
    for scenario in CASH_SCENARIOS:
        components = {
            component: totals.pop(f"{scenario}_{component}") for component in CASH_COMPONENTS
        }
        breakdown[scenario] = components if totals["coverage_seconds"] else None
    totals["breakdown"] = breakdown


def _optional_inventory_month(encoding, payload):
    """Decode a standalone inventory document without making cash depend on its health."""
    if payload is None:
        return {}
    try:
        return json.loads(unpack_binary_payload(encoding, payload))
    except (ValueError, TypeError):
        return {}


def _cash_chart(connection, bins):
    """Read each calendar bin and its optional inventory with the existing chart SELECT."""
    month = func.substr(bins.c.period, 1, 7).cast(String)
    name = literal(INVENTORY_DOCUMENT_PREFIX) + month + literal(".json")
    inventory = DOCUMENTS.alias("inventory_month")
    joined = bins.outerjoin(
        inventory, (inventory.c.namespace == "savings") & (inventory.c.name == name)
    )
    query = (
        select(
            bins,
            inventory.c.encoding.label("inventory_encoding"),
            inventory.c.payload.label("inventory_payload"),
        )
        .select_from(joined)
        .order_by(bins.c.period)
    )
    chart = []
    months = {}
    for result in connection.execute(query).mappings():
        row = dict(result)
        month_key = row["period"][:7]
        encoding, payload = row.pop("inventory_encoding"), row.pop("inventory_payload")
        if month_key not in months:
            months[month_key] = _optional_inventory_month(encoding, payload)
        row["battery_inventory"], row["battery_energy"] = chart_battery_activity(
            row, months[month_key]
        )
        row.pop("period")
        chart.append(row)
    return chart


def _prepare_frame_batch(stamped, retained, context):
    """Compare retained evidence and stage only unrecorded immutable interval rows."""
    inserts = []
    for start, frame in stamped:
        document = canonical({"frame": frame.record(), "context": context})
        previous = retained.get(start)
        if previous is None:
            inserts.append(
                {"start": start, "end": stamp(frame.end), **binary_payload_fields(document)}
            )
            retained[start] = document
        elif previous != document:
            raise ValueError("Settlement evidence is immutable")
    return inserts


class SettlementStore:
    """Borrow the active engine and its writer guard. Never hide a storage failure.

    Borrowed connections remain inside their caller's complete transaction.
    Independent read snapshots do not acquire the writer guard.
    """

    def __init__(self, engine):
        """Keep native connections inside the storage boundary."""
        self.engine = engine

    @contextmanager
    def _capture_connection(self, connection=None):
        """Keep failed settlement evidence reads inside the storage error contract."""
        try:
            with (
                nullcontext(connection)
                if connection is not None
                else self.engine.connect() as active
            ):
                yield active
        except SQLAlchemyError:
            raise OSError("Settlement evidence archive unavailable") from None

    def day(self, *, after=None, before=None, finalized=None, latest=False):
        """Read one calendar checkpoint, with its independently verified report and continuation."""
        query = select(SAVINGS_DAYS)
        if after is not None:
            query = query.where(SAVINGS_DAYS.c.start >= stamp(after))
        if before is not None:
            query = query.where(SAVINGS_DAYS.c.start < stamp(before))
        if finalized is not None:
            query = query.where(
                SAVINGS_DAYS.c.finalized_at.is_not(None)
                if finalized
                else SAVINGS_DAYS.c.finalized_at.is_(None)
            )
        query = query.order_by(
            SAVINGS_DAYS.c.start.desc() if latest else SAVINGS_DAYS.c.start
        ).limit(1)
        with self._capture_connection() as connection:
            row = connection.execute(query).mappings().first()
        return self._day_report(row) if row else None

    @staticmethod
    def _day_report(row):
        """Fail closed on corrupt compact evidence instead of reconstructing a different historical day."""
        try:
            report = json.loads(unpack_binary_payload(row["encoding"], row["payload"]))
            if (
                digest(report) != row["payload_hash"]
                or any(
                    report[key] != row[key]
                    for key in ("day", "timezone", "currency", "market_area")
                )
                or (None if report["finalized_at"] is None else stamp(report["finalized_at"]))
                != row["finalized_at"]
                or stamp(report["start"]) != row["start"]
                or stamp(report["end"]) != row["end"]
            ):
                raise ValueError
            return report
        except (ValueError, KeyError, TypeError):
            raise OSError("Daily savings archive failed integrity checks") from None

    def put_day(self, report, documents, next_day):
        """Publish one complete daily report and its retry cursor atomically. Final days are immutable."""
        day_key = stamp(report["start"])
        with documents.transaction():
            connection = documents.pending.connection
            old = (
                connection.execute(select(SAVINGS_DAYS).where(SAVINGS_DAYS.c.start == day_key))
                .mappings()
                .first()
            )
            if old and old["finalized_at"] is not None:
                if self._day_report(old) != report:
                    raise ValueError("Final daily savings are immutable")
                return
            values = _daily_report_values(report)
            if old:
                day_id = old["id"]
                connection.execute(
                    SAVINGS_DAYS.update().where(SAVINGS_DAYS.c.id == day_id).values(**values)
                )
            else:
                day_id = next_archive_id(connection, SAVINGS_DAYS)
                connection.execute(SAVINGS_DAYS.insert().values(id=day_id, start=day_key, **values))
            _replace_daily_cash(connection, day_id, report, values)
            _advance_daily_progress(documents, report, next_day)

    def activations(self, start, end, *, planned_only=False):
        """Read the last advice state and subsequent changes for one metering interval."""
        history = activation_history()
        query = select(
            history.c.activated_at, history.c.plan_id, history.c.enabled, history.c.context_hash
        )
        if planned_only:
            query = query.where(history.c.plan_id.is_not(None))
        with self._capture_connection() as connection:
            initial = (
                connection.execute(
                    query.where(history.c.activated_at <= stamp(start))
                    .order_by(history.c.activated_at.desc())
                    .limit(1)
                )
                .mappings()
                .first()
            )
            later = (
                connection.execute(
                    query.where(
                        history.c.activated_at > stamp(start),
                        history.c.activated_at < stamp(end),
                    ).order_by(history.c.activated_at)
                )
                .mappings()
                .all()
            )
        return [dict(row) for row in ([initial] if initial else []) + list(later)]

    def daily_overview(self, start, end):
        """Read mutable provisional details, SQL totals and chart bins from one repeatable database snapshot."""
        try:
            with archive_snapshot(self.engine) as connection:
                cash = self.cash_overview(start, end, connection)
                return cash, self.days(start, end, _connection=connection), cash["days"]
        except SQLAlchemyError:
            raise OSError("Daily savings archive unavailable") from None

    def cash_overview(self, start, end, connection):
        """Sum matched estimates and their components from the same indexed rows."""
        table = SAVINGS_UNCAPPED_DAYS
        columns = (
            "actual_cost",
            "without_battery_cost",
            "savings",
            "coverage_seconds",
            "estimated_seconds",
            *(f"{kind}_{component}" for kind in CASH_SCENARIOS for component in CASH_COMPONENTS),
        )
        joined = SAVINGS_DAYS.join(table)
        bounds = (SAVINGS_DAYS.c.start >= stamp(start), table.c.end <= stamp(end))
        amounts = [func.sum(table.c[key]).label(key) for key in columns]
        summary = dict(
            connection.execute(
                select(
                    func.count().label("days"),
                    func.count(func.distinct(table.c.currency)).label("currencies"),
                    func.min(table.c.currency).label("currency"),
                    *amounts,
                )
                .select_from(joined)
                .where(*bounds)
            )
            .mappings()
            .one()
        )
        if summary.pop("currencies") > 1:
            raise ValueError("Choose a period with one historical currency")
        month = end - start > timedelta(days=DAILY_CHART_WINDOW_DAYS)
        summary["aggregation"] = "month" if month else "day"
        calendar_bin = func.substr(table.c.day, 1, 7 if month else 10)
        bins = (
            select(
                calendar_bin.label("period"),
                func.min(SAVINGS_DAYS.c.start).label("start"),
                func.max(table.c.end).label("end"),
                *amounts,
            )
            .select_from(joined)
            .where(*bounds)
            .group_by(calendar_bin)
            .subquery()
        )
        summary["chart"] = _cash_chart(connection, bins)
        summary["expected_seconds"] = (end - start).total_seconds()
        summary["coverage_seconds"] = summary["coverage_seconds"] or 0.0
        summary["estimated_seconds"] = summary["estimated_seconds"] or 0.0
        summary["policy"] = CASH_POLICY_VERSION
        for values in (summary, *summary["chart"]):
            _add_cash_breakdown(values)
        return summary

    def days(self, start, end, *, _connection=None):
        """Read bounded daily details without retaining or loading quarter measurement payloads."""
        with (
            nullcontext(_connection) if _connection is not None else self.engine.connect()
        ) as connection:
            rows = (
                connection.execute(
                    select(SAVINGS_DAYS)
                    .join(SAVINGS_UNCAPPED_DAYS)
                    .where(SAVINGS_DAYS.c.start >= stamp(start), SAVINGS_DAYS.c.end <= stamp(end))
                    .order_by(SAVINGS_DAYS.c.start)
                    .limit(DAILY_CHART_WINDOW_DAYS)
                )
                .mappings()
                .all()
            )
        return [self._day_report(row) for row in rows]

    def put_frames(self, frames, context=None, active_connection=None):
        """Retain original metering in bounded batches inside one writer transaction.

        Read existing rows once per batch and allocate the new key range once.
        Bounded batches keep memory and SQL parameters independent of stream size.
        Compare retained evidence and duplicates in the same batch using their
        original JSON. Only unrecorded intervals may be inserted.
        """
        with (
            nullcontext(active_connection)
            if active_connection is not None
            else lifecycle_transaction(self.engine) as connection
        ):
            first_id = None
            for batch in batched(frames, MAX_BATCH_INTERVALS):
                stamped = [(stamp(frame.start), frame) for frame in batch]
                stored = select(
                    SETTLEMENT_FRAMES.c.start,
                    SETTLEMENT_FRAMES.c.payload,
                    SETTLEMENT_FRAMES.c.encoding,
                ).where(SETTLEMENT_FRAMES.c.start.in_({start for start, _ in stamped}))
                if first_id is None:
                    # Include the next private key in the first batch's one indexed read.
                    seeded = stored.add_columns(null()).union_all(
                        select(null(), null(), null(), archive_id_seed(SETTLEMENT_FRAMES))
                    )
                    rows = connection.execute(seeded).all()
                    first_id = next(seed for start, _, _, seed in rows if start is None)
                    retained = {
                        start: unpack_binary_payload(encoding, payload).decode("utf-8")
                        for start, payload, encoding, _ in rows
                        if start is not None
                    }
                else:
                    retained = {
                        start: unpack_binary_payload(encoding, payload).decode("utf-8")
                        for start, payload, encoding in connection.execute(stored)
                    }
                inserts = _prepare_frame_batch(stamped, retained, context)
                if inserts:
                    for frame_id, row in enumerate(inserts, first_id):
                        row["id"] = frame_id
                    connection.execute(SETTLEMENT_FRAMES.insert(), inserts)
                    first_id += len(inserts)

    def frames(self, after=None, *, end=None, limit=MAX_BATCH_INTERVALS):
        """Read bounded chronological batches using the interval primary key."""
        query = select(SETTLEMENT_FRAMES).order_by(SETTLEMENT_FRAMES.c.start).limit(limit)
        if after is not None:
            query = query.where(SETTLEMENT_FRAMES.c.start >= stamp(after))
        if end is not None:
            query = query.where(SETTLEMENT_FRAMES.c.start < stamp(end))
        with self._capture_connection() as connection:
            return [
                json.loads(unpack_binary_payload(row.encoding, row.payload))
                for row in connection.execute(query)
            ]

    def first_activation(self):
        """Start comparisons only after an actual plan publication, never from a historical forecast."""
        history = activation_history()
        with self._capture_connection() as connection:
            return connection.scalar(
                select(history.c.activated_at)
                .where(history.c.plan_id.is_not(None))
                .order_by(history.c.activated_at)
                .limit(1)
            )

    def context_plan(self, instant, *, _connection=None):
        """Resolve recorded activation chronology independently of solver generation time."""
        history = activation_history()
        with self._capture_connection(_connection) as connection:
            return connection.scalar(
                select(history.c.plan_id)
                .where(history.c.activated_at <= stamp(instant), history.c.plan_id.is_not(None))
                .order_by(history.c.activated_at.desc())
                .limit(1)
            )

    def next_configuration(self, start, end, bindings):
        """Split only at actual physical/binding changes, using indexed activation chronology."""
        history = activation_history()
        with self._capture_connection() as connection:
            return connection.scalar(
                select(history.c.activated_at)
                .where(
                    history.c.activated_at > stamp(start),
                    history.c.activated_at < stamp(end),
                    history.c.context_hash != digest(bindings),
                    history.c.plan_id.is_not(None),
                )
                .order_by(history.c.activated_at)
                .limit(1)
            )

    def results(self, revision, start, end):
        """Read only one bounded requested period, preserving date-selection independence."""
        try:
            with self.engine.connect() as connection:
                return [
                    json.loads(unpack_binary_payload(encoding, payload))
                    for payload, encoding in connection.execute(
                        select(SETTLEMENT_EVALUATIONS.c.payload, SETTLEMENT_EVALUATIONS.c.encoding)
                        .select_from(SETTLEMENT_FRAMES.join(SETTLEMENT_EVALUATIONS))
                        .where(
                            SETTLEMENT_EVALUATIONS.c.revision == revision,
                            SETTLEMENT_FRAMES.c.start >= stamp(start),
                            SETTLEMENT_FRAMES.c.start < stamp(end),
                        )
                        .order_by(SETTLEMENT_FRAMES.c.start)
                        .limit(MAX_DETAIL_INTERVALS)
                    )
                ]
        except SQLAlchemyError:
            raise OSError("Settlement archive unavailable") from None

    def published(self, start, end, area, currency="EUR", *, _connection=None):
        """Read settled wholesale prices, never forecast prices, over a bounded historical interval."""
        with (
            nullcontext(_connection)
            if _connection is not None
            else self.engine.connect() as connection
        ):
            return [
                dict(row)
                for row in connection.execute(
                    select(
                        *(column for column in PUBLISHED_PRICES.c if column.name != "version"),
                        PRICE_VERSIONS.c.identity.label("version"),
                    )
                    .select_from(PUBLISHED_PRICES.join(PRICE_VERSIONS))
                    .where(
                        PUBLISHED_PRICES.c.area == area,
                        PUBLISHED_PRICES.c.currency == currency,
                        PUBLISHED_PRICES.c.start < stamp(end),
                        PUBLISHED_PRICES.c.end > stamp(start),
                    )
                    .order_by(PUBLISHED_PRICES.c.start)
                ).mappings()
            ]

    def summary(self, revision, start, end):
        """Aggregate full periods in SQL without loading years of interval JSON into RAM or a browser."""
        table = SETTLEMENT_EVALUATIONS
        joined = SETTLEMENT_FRAMES.join(table)
        keys = [
            f"{scenario}_{key}" for scenario in ("actual", "reference") for key in TOTAL_KEYS
        ] + ["savings", "avoided_import_kwh", "estimated", "duration_h"]
        where = (
            (table.c.revision == revision)
            & (SETTLEMENT_FRAMES.c.start >= stamp(start))
            & (SETTLEMENT_FRAMES.c.start < stamp(end))
        )
        monthly = end - start > timedelta(days=DAILY_CHART_WINDOW_DAYS)
        day = func.substr(UtcCalendarDay(SETTLEMENT_FRAMES.c.start), 1, 7 if monthly else 10)
        with self.engine.connect() as connection:
            totals = (
                connection.execute(
                    select(
                        func.count().label("count"),
                        *(func.coalesce(func.sum(table.c[key]), 0).label(key) for key in keys),
                    )
                    .select_from(joined)
                    .where(where)
                )
                .mappings()
                .one()
            )
            daily = (
                connection.execute(
                    select(day.label("day"), func.sum(table.c.savings).label("savings"))
                    .select_from(joined)
                    .where(where)
                    .group_by(day)
                    .order_by(day)
                )
                .mappings()
                .all()
            )
        normalized = {key: float(value) for key, value in totals.items()}
        normalized["count"] = int(totals["count"])
        normalized["estimated"] = int(totals["estimated"])
        bins = []
        for row in daily:
            start = row["day"] + ("-01" if monthly else "")
            first = datetime.fromisoformat(start)
            following = (
                first.replace(year=first.year + (first.month == 12), month=first.month % 12 + 1)
                if monthly
                else first + timedelta(days=1)
            )
            bins.append(
                {
                    "start": start,
                    "end": following.date().isoformat(),
                    "savings": float(row["savings"]),
                }
            )
        return normalized, bins
