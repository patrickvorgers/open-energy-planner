"""Daily ranking persistence and calendar behavior on every supported database backend."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import event
from sqlalchemy.exc import SQLAlchemyError

from open_energy_planner.prices.daily import DailyPrices
from open_energy_planner.prices.model import PriceKind, PricePoint, PriceSeries
from open_energy_planner.prices.policy import ForecastRefreshClock
from open_energy_planner.prices.service import PriceService, PublicationSchedule
from open_energy_planner.prices.storage.adapters.store import PriceStore
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.schema import (
    PUBLISHED_EVENTS,
    PUBLISHED_PRICES,
    SCHEMA,
)
from tests.database.support.history_datasets import price_version_rows


def source(area, day, *, kind=PriceKind.PUBLISHED, flat=False):
    """Build independent ascending or tied quarter prices for a complete Amsterdam day."""
    start, end = PublicationSchedule().bounds(day)
    count = int((end - start).total_seconds() / 900)
    return PriceSeries(
        "synthetic",
        area,
        "EUR",
        start,
        start,
        end + timedelta(hours=6) if kind == PriceKind.FORECAST else None,
        tuple(
            PricePoint(
                start + timedelta(minutes=15 * index),
                start + timedelta(minutes=15 * (index + 1)),
                0.1 if flat else (index - 40) / 100,
                kind,
                15,
            )
            for index in range(count)
        ),
    )


def service_for(adapter, area, sources):
    """Use production snapshot selection and a real app-owned price document namespace."""
    SCHEMA.create_all(adapter.engine)
    documents = SqlDocuments(adapter.engine, "prices")
    service = PriceService(area, None, None, PriceStore(documents))
    service.series = sources
    return service, DailyPrices(documents)


@pytest.mark.parametrize(
    "day,count", [(date(2026, 3, 29), 92), (date(2026, 10, 25), 100), (date(2026, 11, 17), 96)]
)
def test_daily_extremes_include_elapsed_quarters_and_dst(selection_store, day, count):
    """At local noon, the twelve early negative-price quarters still win across the entire day."""
    adapter, area = selection_store
    evidence = source(area, day)
    service, daily = service_for(adapter, area, (evidence,))
    now = datetime.combine(day, datetime.min.time(), ZoneInfo("Europe/Amsterdam")) + timedelta(
        hours=12
    )
    daily.update(service.daily_timeline(now), area, "Europe/Amsterdam", now)
    result = daily.read(
        area, "Europe/Amsterdam", evidence.points[0].start, evidence.points[-1].end
    )[0]
    assert result["status"] == "final"
    assert len(result["quarters"]) == count
    assert result["cheapest"] == [point.start.isoformat() for point in evidence.points[:12]]
    assert set(result["most_expensive"]) == {
        point.start.isoformat() for point in evidence.points[-12:]
    }
    assert all(datetime.fromisoformat(value) < now for value in result["cheapest"])


def test_repeated_hour_ranges_keep_later_quarters_and_exclude_expired_gap_fills(selection_store):
    """An absent quarter does not hide later evidence on a 25-hour day."""
    adapter, area = selection_store
    published = source(area, date(2026, 10, 25))
    now, end = published.points[0].start, published.points[-1].end
    first_gap, last_gap = 8, 12
    sparse = replace(
        published,
        points=tuple(
            point
            for index, point in enumerate(published.points)
            if index not in {first_gap, last_gap}
        ),
    )
    alternative = replace(
        published,
        source_id="usable-forecast",
        expires_at=now + timedelta(hours=2),
        points=(replace(published.points[first_gap], kind=PriceKind.FORECAST),),
    )
    expired = replace(
        alternative,
        source_id="expired-forecast",
        expires_at=now,
        points=(replace(published.points[last_gap], kind=PriceKind.FORECAST),),
    )
    service, daily = service_for(adapter, area, (sparse, alternative, expired))

    daily.update(service.daily_timeline(now), area, "Europe/Amsterdam", now)

    (result,) = daily.read(area, "Europe/Amsterdam", now, end)
    quarters = result["quarters"]
    assert result["status"] == "incomplete"
    assert result["cheapest"] == result["most_expensive"] == []
    assert [row["start"] for row in quarters] == [
        point.start.isoformat() for index, point in enumerate(published.points) if index != last_gap
    ]
    assert quarters[first_gap]["price_kind"] == "forecast"
    assert quarters[last_gap]["price_kind"] == "published"
    source_step = service.daily_timeline(now)(published.points[first_gap].start, hours=0.25).entries
    assert len(source_step) == 1 and source_step[0].source_version == alternative.version


def test_flat_day_marks_every_quarter_at_both_ends_even_for_legacy_archive(selection_store):
    """A flat day expands both groups without rewriting the legacy final document."""
    adapter, area = selection_store
    evidence = source(area, date(2026, 11, 17), flat=True)
    service, daily = service_for(adapter, area, (evidence,))
    now = evidence.received_at
    daily.update(service.daily_timeline(now), area, "Europe/Amsterdam", now)
    result = daily.read(area, "Europe/Amsterdam", now, now + timedelta(days=1))[0]
    all_starts = [point.start.isoformat() for point in evidence.points]
    assert result["cheapest"] == result["most_expensive"] == all_starts

    # Simulate the archived selections written by the old ranking rule.
    key = daily._name(area, "Europe/Amsterdam", now.astimezone(ZoneInfo("Europe/Amsterdam")).date())
    legacy = {**result, "cheapest": all_starts[:12], "most_expensive": all_starts[12:24]}
    daily.documents.write(key, legacy)
    assert daily.read(area, "Europe/Amsterdam", now, now + timedelta(days=1)) == [result]
    assert daily.documents.read(key) == legacy


def test_both_price_cutoffs_include_all_ties(selection_store):
    """Two tied plateaus extend the groups to 16 low and 14 high quarters."""
    adapter, area = selection_store
    evidence = source(area, date(2026, 11, 17))
    points = tuple(
        replace(point, value=-0.5)
        if index < 16
        else replace(point, value=0.9)
        if index >= 82
        else point
        for index, point in enumerate(evidence.points)
    )
    service, daily = service_for(adapter, area, (replace(evidence, points=points),))
    start, end = points[0].start, points[-1].end
    daily.update(service.daily_timeline(start), area, "Europe/Amsterdam", start)

    (result,) = daily.read(area, "Europe/Amsterdam", start, end)
    assert result["cheapest"] == [point.start.isoformat() for point in points[:16]]
    assert result["most_expensive"] == [point.start.isoformat() for point in points[-14:]]


def test_forecasts_change_until_final_day_then_survive_restart_and_correction(selection_store):
    """A forecast reversal changes rankings, published prices finalize them, and later corrections cannot move them."""
    adapter, area = selection_store
    evidence = source(area, date(2026, 11, 17), kind=PriceKind.FORECAST)
    service, daily = service_for(adapter, area, (evidence,))
    now = evidence.received_at
    end = evidence.points[-1].end
    daily.update(service.daily_timeline(now), area, "Europe/Amsterdam", now)
    original = daily.read(area, "Europe/Amsterdam", now, end)[0]
    assert original["status"] == "provisional"
    reversed_source = replace(
        evidence, points=tuple(replace(point, value=-point.value) for point in evidence.points)
    )
    service.series = (reversed_source,)
    daily.update(service.daily_timeline(now), area, "Europe/Amsterdam", now)
    revised = daily.read(area, "Europe/Amsterdam", now, end)[0]
    assert set(revised["cheapest"]) == {point.start.isoformat() for point in evidence.points[-12:]}
    assert revised["cheapest"] != original["cheapest"]
    service.series = (source(area, date(2026, 11, 17)), reversed_source)
    daily.update(service.daily_timeline(now), area, "Europe/Amsterdam", now)
    final = daily.read(area, "Europe/Amsterdam", now, end)[0]
    assert final["status"] == "final" and final["cheapest"] == original["cheapest"]
    restarted, reloaded = service_for(
        adapter,
        area,
        (
            replace(
                reversed_source,
                expires_at=None,
                points=tuple(
                    replace(point, kind=PriceKind.PUBLISHED) for point in reversed_source.points
                ),
            ),
        ),
    )
    timeline = restarted.daily_timeline(now)
    consulted = []

    def record_quarter(start, *, hours):
        """Record which intervals are rebuilt after reopening the retained day."""
        consulted.append(start)
        return timeline(start, hours=hours)

    reloaded.update(record_quarter, area, "Europe/Amsterdam", now)
    assert consulted and all(start >= end for start in consulted)
    assert reloaded.read(area, "Europe/Amsterdam", now, end)[0] == final
    assert reloaded.read(area + "other", "Europe/Amsterdam", now, end)[0]["status"] == "incomplete"


def test_rolling_forecasts_retain_elapsed_prices_but_never_rank_a_partial_day(selection_store):
    """Rolling noon coverage retains saved morning quarters. A new installation cannot guess missing morning prices."""
    adapter, area = selection_store
    evidence = source(area, date(2026, 11, 17), kind=PriceKind.FORECAST)
    service, daily = service_for(adapter, area, (evidence,))
    start, end = evidence.points[0].start, evidence.points[-1].end
    daily.update(service.daily_timeline(start), area, "Europe/Amsterdam", start)
    noon = start + timedelta(hours=12)
    service.series = (replace(evidence, points=evidence.points[48:]),)
    daily.update(service.daily_timeline(noon), area, "Europe/Amsterdam", noon)
    result = daily.read(area, "Europe/Amsterdam", start, end)[0]
    assert result["status"] == "provisional" and len(result["quarters"]) == 96
    assert result["cheapest"] == [point.start.isoformat() for point in evidence.points[:12]]
    other_service, other_daily = service_for(
        adapter, area + "new", (replace(service.series[0], market_area=area + "new"),)
    )
    other_daily.update(other_service.daily_timeline(noon), area + "new", "Europe/Amsterdam", noon)
    partial = other_daily.read(area + "new", "Europe/Amsterdam", start, end)[0]
    assert partial["status"] == "incomplete"
    assert partial["cheapest"] == partial["most_expensive"] == []
    assert len(partial["quarters"]) == 48


def test_expired_forecast_is_not_resurrected_by_midnight_projection(selection_store):
    """A six-hour forecast already expired at noon cannot provide future quarters through a midnight clock."""
    adapter, area = selection_store
    evidence = source(area, date(2026, 11, 17), kind=PriceKind.FORECAST)
    start = evidence.points[0].start
    evidence = replace(evidence, expires_at=start + timedelta(hours=6))
    service, daily = service_for(adapter, area, (evidence,))
    noon = start + timedelta(hours=12)
    daily.update(service.daily_timeline(noon), area, "Europe/Amsterdam", noon)
    result = daily.read(area, "Europe/Amsterdam", start, evidence.points[-1].end)[0]
    assert result["status"] == "incomplete" and result["quarters"] == []


def test_daily_reads_bound_calendar_range_and_do_not_write(selection_store):
    """Absent-day reads and rejected ranges preserve existing records in shared backend storage."""
    adapter, area = selection_store
    _, daily = service_for(adapter, area, ())
    now = datetime(2026, 11, 17, tzinfo=UTC)
    retained_area = area + "retained"
    service, _ = service_for(adapter, retained_area, (source(retained_area, now.date()),))
    daily.update(service.daily_timeline(now), retained_area, "Europe/Amsterdam", now)
    before = {
        (document["market_area"], document["timezone"], document["day"]): document
        for document in daily.documents.iter_prefix("daily-")
    }
    assert daily.read(area, "UTC", now, now + timedelta(days=1)) == [
        {"day": "2026-11-17", "status": "incomplete", "quarters": []}
    ]
    with pytest.raises(ValueError, match="four calendar days"):
        daily.read(area, "UTC", now, now + timedelta(days=5))
    assert {
        (document["market_area"], document["timezone"], document["day"]): document
        for document in daily.documents.iter_prefix("daily-")
    } == before


def test_published_corrections_are_accepted_until_the_whole_installation_day_is_final(
    selection_store,
):
    """A London day spanning two Amsterdam publications accepts a correction before its final hour arrives."""
    adapter, area = selection_store
    published_day = source(area, date(2026, 11, 17))
    forecast_day = source(area, date(2026, 11, 17), kind=PriceKind.FORECAST)
    forecast_day = replace(
        forecast_day,
        source_id="forecast",
        points=tuple(
            replace(
                point, start=point.start + timedelta(hours=1), end=point.end + timedelta(hours=1)
            )
            for point in forecast_day.points
        ),
    )
    now = datetime(2026, 11, 17, tzinfo=UTC)
    end = now + timedelta(days=1)
    service, daily = service_for(adapter, area, (published_day, forecast_day))
    daily.update(service.daily_timeline(now), area, "Europe/London", now)
    original = daily.read(area, "Europe/London", now, end)[0]
    assert original["status"] == "provisional"
    assert original["cheapest"] == [point.start.isoformat() for point in published_day.points[4:16]]
    corrected = replace(
        published_day,
        points=tuple(
            replace(point, value=10.0) if 4 <= index < 16 else point
            for index, point in enumerate(published_day.points)
        ),
    )
    service.series = (corrected, forecast_day)
    daily.update(service.daily_timeline(now), area, "Europe/London", now)
    revised = daily.read(area, "Europe/London", now, end)[0]
    assert revised["status"] == "provisional"
    assert revised["cheapest"] == [point.start.isoformat() for point in published_day.points[16:28]]
    assert revised["quarters"][0]["market_price"] == 10.0
    final_hour = replace(
        published_day,
        source_id="next-day",
        points=tuple(
            replace(point, kind=PriceKind.PUBLISHED) for point in forecast_day.points[-4:]
        ),
    )
    service.series = (corrected, final_hour)
    daily.update(service.daily_timeline(now), area, "Europe/London", now)
    final = daily.read(area, "Europe/London", now, end)[0]
    assert final["status"] == "final" and final["cheapest"] == revised["cheapest"]


def test_published_projection_preserves_source_order_and_rolls_back_failed_correction(
    selection_store,
):
    """Later receipts win, tied receipts follow source order, and a failed event rolls back the whole save."""
    adapter, area = selection_store
    engine = adapter.engine
    SCHEMA.create_all(engine)
    documents = SqlDocuments(engine, "prices")
    prices = PriceStore(documents)
    original = source(area, date(2026, 11, 17), flat=True)
    first = original.points[0]
    prices.save((original,))
    count = len(original.points)
    newer = replace(
        original,
        received_at=original.received_at + timedelta(hours=1),
        points=(replace(first, value=0.21), *original.points[1:]),
    )
    older = replace(original, source_id="late-old", points=(replace(first, value=0.99),))
    tied = replace(newer, source_id="same-time", points=(replace(first, value=0.31),))
    prices.save((newer, older, tied))

    def projection():
        """Read exact settled provenance and monotone replay events from the committed database."""
        with engine.connect() as connection:
            rows = connection.execute(
                price_version_rows(PUBLISHED_PRICES)
                .where(PUBLISHED_PRICES.c.area == area)
                .order_by(PUBLISHED_PRICES.c.start)
            ).all()
            updates = connection.execute(
                price_version_rows(PUBLISHED_EVENTS)
                .where(PUBLISHED_EVENTS.c.area == area)
                .order_by(PUBLISHED_EVENTS.c.sequence)
            ).all()
            return rows, updates

    rows, updates = projection()
    assert len(rows) == count
    assert (rows[0].price, rows[0].version) == (0.31, tied.version)
    assert all(row.version == newer.version for row in rows[1:])
    assert [row.sequence for row in updates] == list(
        range(updates[0].sequence, updates[0].sequence + count + 2)
    )
    assert [row.version for row in updates] == [original.version] * count + [
        newer.version,
        tied.version,
    ]
    assert documents.read(f"{original.version}.json")["points"][0]["value"] == 0.1

    failed = replace(
        tied,
        received_at=tied.received_at + timedelta(hours=1),
        points=(replace(first, value=0.44),),
    )

    def refuse_event(_connection, _cursor, statement, _parameters, _context, _many):
        """Interrupt the correction after its projection update but before the event can commit."""
        sql = statement.lower().lstrip()
        if sql.startswith("insert") and "oep_published_price_events" in sql:
            raise SQLAlchemyError("Synthetic publication event write failure")

    event.listen(engine, "before_cursor_execute", refuse_event)
    try:
        with pytest.raises(OSError, match="Document archive transaction failed"):
            prices.save((failed,))
    finally:
        event.remove(engine, "before_cursor_execute", refuse_event)
    assert projection() == (rows, updates)
    assert not documents.exists(f"{failed.version}.json")
    assert documents.read("current.json") == [newer.version, older.version, tied.version]
    prices.save((failed,))
    recovered_rows, recovered_updates = projection()
    assert (recovered_rows[0].price, recovered_rows[0].version) == (0.44, failed.version)
    assert recovered_updates[:-1] == updates
    assert recovered_updates[-1].sequence == updates[-1].sequence + 1


def test_price_refresh_anchor_commits_and_rolls_back_with_price_pointer(
    selection_store, monkeypatch
):
    """Restore a legacy price pointer and roll back the added schedule after a write fault."""
    adapter, area = selection_store
    original = source(area, date(2026, 11, 17), kind=PriceKind.FORECAST)
    service, _daily = service_for(adapter, area, (original,))
    store = service.store
    store.save((original,))
    assert store.load_refresh_clocks(area) == {}
    replacement = replace(original, received_at=original.received_at + timedelta(minutes=10))
    anchors = {
        original.source_id: ForecastRefreshClock(
            original.received_at, replacement.received_at, replacement.version
        )
    }
    write = store.documents.write

    def fail_pointer(name, data):
        """Fail after the new anchor has been written in the active transaction."""
        if name == "current.json":
            raise OSError("synthetic pointer write fault")
        write(name, data)

    with monkeypatch.context() as patch:
        patch.setattr(store.documents, "write", fail_pointer)
        with pytest.raises(OSError, match="synthetic pointer write fault"):
            store.save((replacement,), refresh_clocks=(area, anchors))

    reopened = PriceStore(SqlDocuments(adapter.engine, "prices"))
    assert reopened.load() == (original,)
    assert reopened.load_refresh_clocks(area) == {}
    reopened.save((replacement,), refresh_clocks=(area, anchors))
    # Receipt-only changes keep immutable price identity and stay in the shared schedule document.
    assert store.load() == (original,)
    assert store.load_refresh_clocks(area) == anchors
