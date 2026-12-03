"""Retain indexed published wholesale facts for retrospective settlement, separate from forecasts."""

from itertools import batched

from sqlalchemy import case, func, select

from open_energy_planner.prices.model import PriceKind
from open_energy_planner.storage.adapters.lifecycle.schema import PUBLISHED_EVENTS, PUBLISHED_PRICES

# Seven bound values per inserted price row keep each batch below 999 parameters.
PUBLISHED_WRITE_BATCH_ROWS = 128


def retain(connection, series):
    """Apply published corrections in the caller's transaction.

    Ignore strictly older receipts. At equal receipt times, later sources in
    the supplied order take precedence. Emit a replay event for a new point or
    a change in price or end time. A provenance-only change updates the projection.

    Original versions remain in the price archive. Historical settlement reads
    the current projection and retains its exact source version.
    """
    sequence = connection.scalar(select(func.max(PUBLISHED_EVENTS.c.sequence))) or 0
    for source in series:
        sequence = _retain_source(connection, source, sequence)


def _retain_source(connection, source, sequence):
    """Read one source after the preceding writes so equal-receipt overlaps retain their order."""
    published = {
        point.start.isoformat(timespec="microseconds"): point
        for point in source.points
        if point.kind == PriceKind.PUBLISHED
    }
    if not published:
        return sequence
    scope = (PUBLISHED_PRICES.c.area == source.market_area) & (
        PUBLISHED_PRICES.c.currency == source.currency
    )
    current = {
        row.start: row
        for row in connection.execute(
            select(PUBLISHED_PRICES).where(scope, PUBLISHED_PRICES.c.start.in_(list(published)))
        )
    }
    inserts, updates, events = _publication_changes(source, published, current, sequence)
    for rows in batched(inserts, PUBLISHED_WRITE_BATCH_ROWS):
        connection.execute(PUBLISHED_PRICES.insert().values(list(rows)))
    for rows in batched(updates, PUBLISHED_WRITE_BATCH_ROWS):
        _update_prices(connection, scope, rows)
    for rows in batched(events, PUBLISHED_WRITE_BATCH_ROWS):
        connection.execute(PUBLISHED_EVENTS.insert().values(list(rows)))
    return sequence + len(events)


def _publication_changes(source, published, current, sequence):
    """Preserve ordered settlement events while separating price and provenance-only writes."""
    inserts, updates, events = [], [], []
    received = source.received_at.isoformat(timespec="microseconds")
    for start, point in published.items():
        previous = current.get(start)
        if previous and previous.received_at > received:
            continue
        values = {
            "area": source.market_area,
            "currency": source.currency,
            "start": start,
            "end": point.end.isoformat(timespec="microseconds"),
            "received_at": received,
            "version": source.version,
            "price": point.value,
        }
        changed_quote = not _same_quote(previous, values)
        if previous is None:
            inserts.append(values)
        elif changed_quote or previous.version != values["version"]:
            updates.append(values)
        if changed_quote:
            events.append(
                {
                    "sequence": sequence + len(events) + 1,
                    "area": values["area"],
                    "currency": values["currency"],
                    "start": start,
                    "version": values["version"],
                }
            )
    return inserts, updates, events


def _same_quote(previous, values):
    """Compare settlement values separately from receipt and source-version changes."""
    return (
        previous is not None and previous.price == values["price"] and previous.end == values["end"]
    )


def _update_prices(connection, scope, rows):
    """Replace a bounded same-source group with one SQL statement on every backend."""
    start = PUBLISHED_PRICES.c.start
    connection.execute(
        PUBLISHED_PRICES.update()
        .where(scope, start.in_([row["start"] for row in rows]))
        .values(
            end=case({row["start"]: row["end"] for row in rows}, value=start),
            price=case({row["start"]: row["price"] for row in rows}, value=start),
            received_at=rows[0]["received_at"],
            version=rows[0]["version"],
        )
    )
