"""Retain indexed published wholesale facts for retrospective settlement, separate from forecasts."""

from sqlalchemy import func, select

from open_energy_planner.prices.model import PriceKind
from open_energy_planner.storage.adapters.lifecycle.schema import PUBLISHED_EVENTS, PUBLISHED_PRICES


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
        published = [
            (point.start.isoformat(timespec="microseconds"), point)
            for point in source.points
            if point.kind == PriceKind.PUBLISHED
        ]
        if not published:
            continue
        scope = (PUBLISHED_PRICES.c.area == source.market_area) & (
            PUBLISHED_PRICES.c.currency == source.currency
        )
        # A normalized source has unique starts. Read each source after applying
        # the preceding one so overlapping sources keep their original order.
        current = {
            row.start: row
            for row in connection.execute(
                select(PUBLISHED_PRICES).where(
                    scope, PUBLISHED_PRICES.c.start.in_([start for start, _ in published])
                )
            )
        }
        received = source.received_at.isoformat(timespec="microseconds")
        for start, point in published:
            old = current.get(start)
            if old and old.received_at > received:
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
            if _write_point(connection, scope, values, old):
                sequence += 1
                connection.execute(
                    PUBLISHED_EVENTS.insert().values(
                        sequence=sequence,
                        area=source.market_area,
                        currency=source.currency,
                        start=values["start"],
                        version=source.version,
                    )
                )


def _write_point(connection, scope, values, previous):
    """Write accepted quote or provenance changes and indicate whether settlement must replay."""
    changed_quote = (
        previous is None or previous.price != values["price"] or previous.end != values["end"]
    )
    if previous is None:
        connection.execute(PUBLISHED_PRICES.insert().values(**values))
    elif changed_quote or previous.version != values["version"]:
        connection.execute(
            PUBLISHED_PRICES.update()
            .where(scope, PUBLISHED_PRICES.c.start == values["start"])
            .values(**values)
        )
    return changed_quote
