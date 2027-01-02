"""Long-lived compact results and shared graph collection must stay bounded on every backend."""

from datetime import UTC, datetime, timedelta
from itertools import batched
from time import perf_counter

import pytest
from sqlalchemy import func, select

from open_energy_planner.savings.daily import DailySavings
from open_energy_planner.savings.model import CASH_COMPONENTS, CASH_POLICY_VERSION
from open_energy_planner.savings.storage.adapters.sqlalchemy import stamp
from open_energy_planner.storage.adapters.lifecycle.archive_ids import (
    intern_archive_ids,
    next_archive_id,
)
from open_energy_planner.storage.adapters.lifecycle.retention import collect_blocks
from open_energy_planner.storage.adapters.lifecycle.schema import (
    PART_FIELDS,
    PARTS,
    PLAN_IDENTITIES,
    PLANS,
    RECORDS,
    SAVINGS_DAYS,
    SAVINGS_UNCAPPED_DAYS,
    VALUES,
)
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import canonical, digest
from tests.database.support.query_evidence import executed_sql, query_count


def _daily_reports(first, end):
    """Generate the same retained cash evidence for every archived calendar day."""
    totals = {}
    for kind, cost, imported, exported in (
        ("actual", 0.6, 2, 0),
        ("without_battery", 0.8, 8 / 3, 0),
    ):
        totals[kind] = {
            "purchase": cost,
            "sale": 0,
            "bonus": 0,
            "grid_cash": cost,
            "import_kwh": imported,
            "export_kwh": exported,
        }
    # At .30 per imported kWh, measured discharge avoids buying another 2/3 kWh.
    cash = {
        "actual_cost": 0.6,
        "without_battery_cost": 0.8,
        "savings": 0.2,
        "coverage_seconds": 86400,
        "estimated_seconds": 0,
    }
    for index in range((end - first).days):
        start = first + timedelta(days=index)
        following = start + timedelta(days=1)
        yield {
            "day": start.date().isoformat(),
            "timezone": "UTC",
            "start": start.isoformat(),
            "end": following.isoformat(),
            "currency": "EUR",
            "market_area": "NL",
            "expected_seconds": 86400,
            "finalized_at": (following + timedelta(days=3)).isoformat(),
            "policy": CASH_POLICY_VERSION,
            "scenarios": {
                kind: {
                    "totals": values,
                    "coverage_seconds": 86400,
                    "estimated_seconds": 0,
                    "status": "complete",
                    "missing": [],
                }
                for kind, values in totals.items()
            },
            "cash": cash,
            "checkpoint": {},
        }


def _seed_daily_reports(engine, first, end):
    """Batch independent original report and compact cash rows outside the measured query."""
    with engine.begin() as connection:
        first_id = next_archive_id(connection, SAVINGS_DAYS)
        for reports in batched(_daily_reports(first, end), 128):
            details, summaries = zip(*(_daily_rows(report) for report in reports), strict=True)
            connection.execute(
                SAVINGS_DAYS.insert(),
                [{"id": key, **row} for key, row in enumerate(details, first_id)],
            )
            for row in summaries:
                row.pop("start")
            connection.execute(
                SAVINGS_UNCAPPED_DAYS.insert(),
                [{"day_id": key, **row} for key, row in enumerate(summaries, first_id)],
            )
            first_id += len(reports)


def _daily_rows(report):
    """Build matching archival and compact cash rows without the production write path."""
    totals = {kind: scenario["totals"] for kind, scenario in report["scenarios"].items()}
    common = {
        "start": stamp(datetime.fromisoformat(report["start"])),
        "end": stamp(datetime.fromisoformat(report["end"])),
        "day": report["day"],
        "currency": "EUR",
    }
    details = {
        **common,
        "timezone": "UTC",
        "market_area": "NL",
        "finalized_at": report["finalized_at"],
        "payload": canonical(report).encode("utf-8"),
        "payload_hash": digest(report),
        **{
            f"{kind}_{key}": value
            for kind, values in totals.items()
            for key, value in values.items()
        },
        **{f"{kind}_coverage_seconds": 86400 for kind in totals},
        "comparison_seconds": 0,
        "battery_comparison_seconds": 0,
        "self_consumption_comparison_seconds": 0,
    }
    compact = {
        **common,
        **report["cash"],
        **{
            f"{kind}_{component}": values[component]
            for kind, values in totals.items()
            for component in CASH_COMPONENTS
        },
    }
    return details, compact


def _assert_year_reports(year):
    """Verify exact daily evidence and independent measured amounts for 2023."""
    assert year["day_count"] == 365
    assert year["cash"]["actual_cost"] == pytest.approx(219)
    assert year["cash"]["without_battery_cost"] == pytest.approx(292)
    assert year["cash"]["savings"] == pytest.approx(73)
    assert year["cash"]["coverage_seconds"] == 365 * 86400
    assert year["cash"]["aggregation"] == "day"
    assert len(year["days"]) == 365


def _assert_full_reports(full):
    """Verify eight years of calendar bins without returning additional report details."""
    assert len(full["days"]) == 366
    assert len(full["cash"]["chart"]) == 96
    assert full["cash"]["aggregation"] == "month"
    assert full["cash"]["actual_cost"] == pytest.approx(1753.2)
    assert full["cash"]["without_battery_cost"] == pytest.approx(2337.6)
    assert full["cash"]["savings"] == pytest.approx(584.4)
    assert full["day_count"] == 2922
    assert full["details_truncated"] is True


def test_eight_year_daily_query_aggregates_without_loading_all_reports(settlement):
    """A year costs 219 with storage and 292 without, saving 73. Eight years retain 366 details and 96 monthly bins."""
    runtime, _store, documents, engine, _plans = settlement
    first, end = datetime(2018, 1, 1, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC)
    _seed_daily_reports(engine, first, end)
    january = datetime(2023, 1, 1, tzinfo=UTC)
    stock = {}
    for offset in range(31):
        day = january + timedelta(days=offset)
        stock[day.date().isoformat()] = {
            "start": day.isoformat(),
            "end": (day + timedelta(days=1)).isoformat(),
            "kwh": 2,
            "energy": {"in_kwh": 8, "out_kwh": 5, "estimated": False},
        }
    documents.write("battery-inventory-2023-01.json", stock)

    began = perf_counter()
    daily = DailySavings(runtime)
    with executed_sql(engine) as annual_sql:
        year = daily.overview(datetime(2023, 1, 1, tzinfo=UTC), datetime(2024, 1, 1, tzinfo=UTC))
    with executed_sql(engine) as full_sql:
        full = daily.overview(first, end)
    elapsed = perf_counter() - began

    _assert_year_reports(year)
    _assert_full_reports(full)
    assert year["cash"]["chart"][0]["battery_inventory"] == {"kwh": 2}
    assert full["cash"]["chart"][60]["battery_inventory"] == {"kwh": 62}
    assert "issue" in full["cash"]["chart"][61]["battery_inventory"]
    assert year["cash"]["chart"][0]["battery_energy"] == {
        "kwh": 3,
        "in_kwh": 8,
        "out_kwh": 5,
        "estimated": False,
    }
    assert full["cash"]["chart"][60]["battery_energy"]["kwh"] == 93
    assert "issue" in full["cash"]["chart"][61]["battery_energy"]
    # Totals, calendar bins and bounded daily details each need one SELECT.
    assert query_count(annual_sql) == query_count(full_sql) == 3
    assert elapsed < 30  # Detect an unbounded read regression, not a hardware benchmark.


def _large_referenced_graph():
    """Build a 50,000-leaf plan document and its 128 orphan values."""
    document = {f"synthetic_field_{index}": index for index in range(50000)}
    document.update(
        plan_id="large-retained-graph",
        generated_at="2026-10-01T00:00:00+00:00",
        strategy="minimize cost",
        solution_status="optimal",
    )
    root = digest(document)
    values = {digest(value): canonical(value) for value in document.values()}
    orphans = {
        digest(f"expired synthetic value {index}"): canonical(f"expired synthetic value {index}")
        for index in range(128)
    }
    return document, root, values, orphans


def _assert_graph_collection(connection, root_id, orphans):
    """Check collected graph counts and the retained value boundary."""
    assert collect_blocks(connection) == 128
    assert (
        connection.scalar(select(func.count()).select_from(PARTS).where(PARTS.c.owner == root_id))
        == 50004
    )
    assert (
        connection.scalar(
            select(func.count()).select_from(VALUES).where(VALUES.c.digest.in_(orphans))
        )
        == 0
    )
    assert (
        connection.scalar(select(VALUES.c.digest).where(VALUES.c.digest == digest(49999)))
        is not None
    )


def test_graph_collection_preserves_fifty_thousand_referenced_leaves(settlement):
    """A 50,000-leaf graph keeps every referenced value and removes only 128 orphan leaves without quadratic scans."""
    _runtime, _store, _docs, engine, _plans = settlement
    document, root, values, orphans = _large_referenced_graph()
    with engine.begin() as connection:
        ids, _ = intern_archive_ids(
            connection,
            VALUES,
            VALUES.c.digest,
            {**values, **orphans},
            new_fields=lambda key: {
                "payload": (values[key] if key in values else orphans[key]).encode("utf-8")
            },
        )
        root_id = next_archive_id(connection, RECORDS)
        connection.execute(RECORDS.insert().values(id=root_id, digest=root))
        plan_id = next_archive_id(connection, PLAN_IDENTITIES)
        connection.execute(PLAN_IDENTITIES.insert().values(id=plan_id, plan_id=document["plan_id"]))
        field_ids, _ = intern_archive_ids(connection, PART_FIELDS, PART_FIELDS.c.identity, document)
        parts = [
            {
                "owner": root_id,
                "field": field_ids[field],
                "value_ref": ids[digest(value)],
                "record_ref": None,
            }
            for field, value in document.items()
        ]
        for offset in range(0, len(parts), 256):
            connection.execute(PARTS.insert(), parts[offset : offset + 256])
        connection.execute(
            PLANS.insert().values(
                plan_id=plan_id,
                record_ref=root_id,
                generated_at="2026-10-01T00:00:00.000000+00:00",
                strategy="minimize cost",
                solution_status="optimal",
            )
        )
    began = perf_counter()
    with engine.begin() as connection:
        _assert_graph_collection(connection, root_id, orphans)
    assert perf_counter() - began < 30
