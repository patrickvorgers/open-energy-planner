"""Generate bounded raw history rows independently of application schema and serializers."""

from datetime import UTC, datetime, timedelta
from itertools import product
from json import JSONEncoder

from sqlalchemy import select

from open_energy_planner.storage.adapters.lifecycle.archive_ids import (
    intern_archive_ids,
    next_archive_id,
)
from open_energy_planner.storage.adapters.lifecycle.schema import (
    PRICE_VERSIONS,
    SETTLEMENT_EVALUATIONS,
    SETTLEMENT_FRAMES,
)

START = datetime(2021, 10, 22, tzinfo=UTC)
END = datetime(2026, 10, 22, tzinfo=UTC)
WINDOW_START = END - timedelta(days=30)
DATASET_BATCH_ROWS = 1000
QUARTER = timedelta(minutes=15)


def retained_decisions(area):
    """Stagger the last saved day by bucket, so a global newest-day query would lose older valid preferences."""
    for day in range((END - START).days):
        for bucket in range(3):
            if day >= (END - START).days - bucket:
                continue
            yield {
                "area": area,
                "bucket": bucket,
                "day": (START + timedelta(days=day)).date().isoformat(),
                "preferred": "primary",
                "challenger": None,
                "streak": 0,
                "primary_mae": None,
                "alternative_mae": None,
                "hours": 0,
                "days": 0,
                "reason": "retained-test-evidence",
            }


def price_version_rows(table):
    """Select published test rows with the original logical version behind the foreign key."""
    return select(
        *(column for column in table.c if column is not table.c.version),
        PRICE_VERSIONS.c.identity.label("version"),
    ).select_from(table.join(PRICE_VERSIONS))


def price_fixture_ids(connection):
    """Allocate the three original fixture versions behind their physical foreign keys."""
    ids, _ = intern_archive_ids(
        connection,
        PRICE_VERSIONS,
        PRICE_VERSIONS.c.identity,
        [letter * 64 for letter in "abc"],
    )
    return tuple(ids[letter * 64] for letter in "abc")


def retained_pairs(area, versions=("a" * 64, "b" * 64)):
    """Two cohorts give recent hourly MAEs 0.02 and 0.01. Older extreme errors must never enter the window."""
    recent = ((0.01, -0.005), (0.03, -0.015))
    older = ((999.0, 888.0), (999.0, 888.0))
    for hour in range(int((END - START).total_seconds() / 3600)):
        target = START + timedelta(hours=hour)
        prices = recent if target >= WINDOW_START else older
        for bucket, (cohort, (primary, alternative)) in product(range(3), enumerate(prices)):
            yield {
                "area": area,
                "bucket": bucket,
                "cohort": (target - timedelta(hours=6 + 24 * bucket + cohort)).isoformat(),
                "target": target.isoformat(),
                "primary_price": primary,
                "alternative_price": alternative,
                "primary_version": versions[0],
                "alternative_version": versions[1],
            }


def retained_actuals(area, version="c" * 64):
    """Supply a zero-price actual for every retained hour without consulting forecast scoring."""
    for hour in range(int((END - START).total_seconds() / 3600)):
        yield {
            "area": area,
            "target": (START + timedelta(hours=hour)).isoformat(),
            "price": 0.0,
            "version": version,
        }


def settlement_batches(sample, revision, first, last):
    """Repeat retained input evidence in bounded batches, preserving every timestamp and JSON value."""
    fields = {
        f"{scenario}_{key}": sample[scenario][key]
        for scenario in ("actual", "reference")
        for key in (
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
    }
    shared = {
        "revision": revision,
        **fields,
        "savings": -0.1,
        "avoided_import_kwh": -1,
        "estimated": 0,
        "duration_h": 0.25,
    }
    encoder = JSONEncoder(sort_keys=True, separators=(",", ":"), allow_nan=False)
    count = int((last - first) / QUARTER)
    for offset in range(0, count, DATASET_BATCH_ROWS):
        frames, evaluations = [], []
        for index in range(offset, min(count, offset + DATASET_BATCH_ROWS)):
            start = first + QUARTER * index
            end = start + QUARTER
            start_key = start.isoformat(timespec="microseconds")
            record = {**sample, "start": start.isoformat(), "end": end.isoformat()}
            frames.append(
                {
                    "start": start_key,
                    "end": end.isoformat(timespec="microseconds"),
                    "payload": b"{}",
                }
            )
            evaluations.append(
                {**shared, "start": start_key, "payload": encoder.encode(record).encode("utf-8")}
            )
        yield frames, evaluations


def settlement_sample():
    """Specify raw evidence independently, including a nested value that serialization must preserve."""
    return {
        "actual": {
            "purchase": 1.0,
            "sale": 0.2,
            "bonus": 0,
            "grid_cash": 0.8,
            "wear": 0,
            "inventory_change": 0,
            "economic_cost": 0.8,
            "import_kwh": 2,
            "export_kwh": 1,
        },
        "reference": {
            "purchase": 0.9,
            "sale": 0.2,
            "bonus": 0,
            "grid_cash": 0.7,
            "wear": 0,
            "inventory_change": 0,
            "economic_cost": 0.7,
            "import_kwh": 1,
            "export_kwh": 1,
        },
        "context": {"quality": "observed", "unknown": None},
        "start": "overridden-start",
        "end": "overridden-end",
    }


def retained_evaluation(documents):
    """Seed a frozen historical descriptor to verify legacy archive readers without running old simulations."""
    head = {"revision": "a" * 64, "contract_version": "frozen-contract", "previous_revision": None}
    documents.write("head.json", head)
    documents.write("evaluation-" + head["revision"] + ".json", head)
    return head, settlement_sample()


def seed_settlement_rows(connection, frames, evaluations):
    """Bind the fixture's original chronological rows to their own numeric frame keys."""
    first = next_archive_id(connection, SETTLEMENT_FRAMES)
    ids = {frame["start"]: frame_id for frame_id, frame in enumerate(frames, first)}
    connection.execute(
        SETTLEMENT_FRAMES.insert(), [{"id": ids[frame["start"]], **frame} for frame in frames]
    )
    connection.execute(
        SETTLEMENT_EVALUATIONS.insert(),
        [{"frame_id": ids[row.pop("start")], **row} for row in evaluations],
    )
