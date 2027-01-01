"""Retain indexed published wholesale facts for retrospective settlement, separate from forecasts."""

from itertools import batched, groupby

from sqlalchemy import case, func, select, type_coerce

from open_energy_planner.prices.model import MAX_PRICE_POINTS, PriceBasis, PriceKind
from open_energy_planner.storage.adapters.lifecycle.archive_ids import intern_archive_ids
from open_energy_planner.storage.adapters.lifecycle.schema import (
    PRICE_VERSIONS,
    PUBLISHED_EVENTS,
    PUBLISHED_PRICES,
)

# Insert binds seven values per row. An update adds at most two values per source plus scope.
# Grouping receipt/version values keeps both shapes below 999 bound parameters.
PUBLISHED_WRITE_BATCH_ROWS = 128


def retain(connection, series):
    """Apply published corrections and ordered replay events in the caller's transaction.

    Ignore strictly older receipts. At equal receipt times, later sources in
    the supplied order take precedence. A newer receipt updates the projection
    even when its source version and quote match. Emit a replay event for a new
    point or a change in price or end time.

    Original versions remain in the price archive. Historical settlement reads
    the current projection and retains its exact source version.
    """
    events = []
    # Keep scope transitions ordered, including database collation aliases.
    for (area, currency), sources in groupby(series, _market_currency):
        scope = (PUBLISHED_PRICES.c.area == area) & (PUBLISHED_PRICES.c.currency == currency)
        publications = tuple(values for source in sources for values in _published_values(source))
        current = _stored_prices(
            connection, scope, dict.fromkeys(row["start"] for row in publications)
        )
        final = current.copy()
        pending_events = []
        _apply_publications(publications, final, pending_events)
        pending = [row for start, row in final.items() if row is not current.get(start)]
        versions, _ = intern_archive_ids(
            connection,
            PRICE_VERSIONS,
            PRICE_VERSIONS.c.identity,
            dict.fromkeys(row["version"] for row in (*pending, *pending_events)),
        )
        for row in (*pending, *pending_events):
            row["version"] = versions[row["version"]]
        events.extend(pending_events)
        _write_projection(connection, scope, current, final)
    _write_events(connection, events)


def _market_currency(source):
    """Group adjacent series by their exact market and currency."""
    return source.market_area, source.currency


def _published_values(source):
    """Prepare portable rows in the source's original interval order."""
    if source.basis is not PriceBasis.MARKET:
        return
    received = source.received_at.isoformat(timespec="microseconds")
    for point in source.points:
        if point.kind == PriceKind.PUBLISHED:
            yield {
                "area": source.market_area,
                "currency": source.currency,
                "start": point.start.isoformat(timespec="microseconds"),
                "end": point.end.isoformat(timespec="microseconds"),
                "received_at": received,
                "version": source.version,
                "price": point.value,
            }


def _stored_prices(connection, scope, starts):
    """Read each referenced native interval once per adjacent scope."""
    return {
        row["start"]: row
        for keys in batched(starts, MAX_PRICE_POINTS)
        for row in connection.execute(
            select(PUBLISHED_PRICES).where(scope, PUBLISHED_PRICES.c.start.in_(keys))
        ).mappings()
    }


def _apply_publications(publications, final, events):
    """Replay all accepted corrections before publishing their final projection."""
    for values in publications:
        start = values["start"]
        previous = final.get(start)
        if previous is not None and previous["received_at"] > values["received_at"]:
            continue
        changed_quote = not _same_quote(previous, values)
        final[start] = values
        if changed_quote:
            events.append({key: values[key] for key in ("area", "currency", "start", "version")})


def _same_quote(previous, values):
    """Compare settlement values separately from receipt and source-version changes."""
    return (
        previous is not None
        and previous["price"] == values["price"]
        and previous["end"] == values["end"]
    )


def _write_projection(connection, scope, current, final):
    """Persist only the final inserted or changed row per referenced interval."""
    inserts = (values for start, values in final.items() if start not in current)
    for rows in batched(inserts, PUBLISHED_WRITE_BATCH_ROWS):
        connection.execute(PUBLISHED_PRICES.insert().values(list(rows)))
    updates = (
        values for start, values in final.items() if start in current and current[start] != values
    )
    for rows in batched(updates, PUBLISHED_WRITE_BATCH_ROWS):
        _update_prices(connection, scope, rows)


def _update_prices(connection, scope, rows):
    """Replace a bounded interval group with one SQL statement on every backend."""
    start = PUBLISHED_PRICES.c.start
    connection.execute(
        PUBLISHED_PRICES.update()
        .where(scope, start.in_([row["start"] for row in rows]))
        .values(
            end=case(
                *(
                    (start == row["start"], type_coerce(row["end"], PUBLISHED_PRICES.c.end.type))
                    for row in rows
                )
            ),
            price=case(*((start == row["start"], row["price"]) for row in rows)),
            received_at=_source_value(start, rows, PUBLISHED_PRICES.c.received_at),
            version=_source_value(start, rows, PUBLISHED_PRICES.c.version),
        )
    )


def _source_value(start, rows, column):
    """Bind each distinct source value once, even across many interval starts."""
    keys_by_value = {}
    for row in rows:
        keys_by_value.setdefault(row[column.name], []).append(row["start"])
    if len(keys_by_value) == 1:
        return next(iter(keys_by_value))
    return case(
        *(
            (start.in_(keys), type_coerce(value, column.type))
            for value, keys in keys_by_value.items()
        )
    )


def _write_events(connection, events):
    """Keep the original event sequence even when several events share one projection row."""
    if not events:
        return
    sequence = connection.scalar(select(func.max(PUBLISHED_EVENTS.c.sequence))) or 0
    ordered = (dict(event, sequence=index) for index, event in enumerate(events, sequence + 1))
    for rows in batched(ordered, PUBLISHED_WRITE_BATCH_ROWS):
        connection.execute(PUBLISHED_EVENTS.insert().values(list(rows)))
