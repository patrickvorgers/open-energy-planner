"""Repair price indexes safely and preserve small-data query correctness."""

from itertools import product

import pytest
from sqlalchemy import Column, Index, MetaData, String, Table, inspect, select

from open_energy_planner.prices.storage.adapters.selection_store import SqlAlchemySelectionStore
from open_energy_planner.storage.adapters.lifecycle.schema import (
    DECISIONS,
    PAIRS,
    PRICE_PAIR_TARGETS,
)
from tests.database.support.history_datasets import (
    price_fixture_ids,
    retained_decisions,
    retained_pairs,
)


def _sample_price_rows(targets, window_start, scope, versions):
    """Use oversized old forecasts and small recent errors for each independent lead bucket."""
    from datetime import timedelta

    pairs = []
    actuals = []
    for target in targets:
        actuals.append(
            {
                "area": scope["area"],
                "target": target.isoformat(),
                "price": 0.0,
                "version": versions[2],
            }
        )
        cohort_errors = (
            ((0.01, -0.005), (0.03, -0.015))
            if target >= window_start
            else ((999.0, 888.0), (999.0, 888.0))
        )
        for bucket, cohort in product(range(3), range(2)):
            primary_error, alternative_error = cohort_errors[cohort]
            pairs.append(
                {
                    **scope,
                    "bucket": bucket,
                    "cohort": (target - timedelta(hours=6 + 24 * bucket + cohort)).isoformat(),
                    "target": target.isoformat(),
                    "primary_price": primary_error,
                    "alternative_price": alternative_error,
                    "primary_version": versions[0],
                    "alternative_version": versions[1],
                }
            )
    return pairs, actuals


@pytest.mark.parametrize("identified", [False, True])
def test_compact_price_history_keeps_latest_buckets_and_excludes_old_errors(
    selection_store, identified
):
    """Sparse old extremes cannot affect recent MAEs or hide a bucket's independent latest day."""
    from datetime import timedelta

    from open_energy_planner.prices.selection import ForecastSelection
    from open_energy_planner.storage.adapters.lifecycle.schema import ACTUALS
    from tests.database.support.history_datasets import END, WINDOW_START

    adapter, area = selection_store
    if identified:
        adapter = SqlAlchemySelectionStore(adapter.engine, sources=("primary", "alternative"))
    adapter.load(area)
    targets = [WINDOW_START - timedelta(hours=1), END - timedelta(days=2), END - timedelta(days=1)]
    decisions = [
        {
            **next(retained_decisions(area)),
            "bucket": bucket,
            "day": (END - timedelta(days=bucket + 1)).date().isoformat(),
            **adapter.identities,
        }
        for bucket in range(3)
    ]
    with adapter.engine.begin() as connection:
        pairs, actuals = _sample_price_rows(
            targets,
            WINDOW_START,
            {"area": area, **adapter.identities},
            price_fixture_ids(connection),
        )
        connection.execute(adapter.pairs.insert(), pairs)
        connection.execute(ACTUALS.insert(), actuals)
        connection.execute(adapter.decisions.insert(), decisions)
    assert {bucket: row["assessed_on"] for bucket, row in adapter.load(area).items()} == {
        0: "2026-10-21",
        1: "2026-10-20",
        2: "2026-10-19",
    }
    selector = ForecastSelection(adapter, area, "primary", "alternative")
    scored = adapter.update(area, (), (), END, WINDOW_START, selector.decide)
    for bucket in range(3):
        assert scored[bucket]["primary_mae"] == pytest.approx(0.02)
        assert scored[bucket]["alternative_mae"] == pytest.approx(0.01)
        assert scored[bucket]["matched_hours"] == 2
        assert scored[bucket]["settled_days"] == 2
    assert (
        SqlAlchemySelectionStore(
            adapter.engine, sources=("primary", "alternative") if identified else ()
        ).load(area)
        == scored
    )


def test_price_read_leaves_existing_scoring_index_and_evidence_intact(selection_store):
    """Ordinary price reads preserve index definitions and exact scoring evidence."""
    adapter, area = selection_store
    adapter.load(area)
    with adapter.engine.begin() as connection:
        connection.execute(DECISIONS.insert(), next(retained_decisions(area)))
        original_pair = next(retained_pairs(area, price_fixture_ids(connection)[:2]))
        connection.execute(PAIRS.insert(), original_pair)
    PRICE_PAIR_TARGETS.drop(adapter.engine)
    legacy_table = Table(PAIRS.name, MetaData(), Column("area", String), Column("target", String))
    old_index = Index(PRICE_PAIR_TARGETS.name, legacy_table.c.area, legacy_table.c.target)
    old_index.create(adapter.engine)
    reopened = SqlAlchemySelectionStore(adapter.engine)
    assert reopened.load(area)[0]["assessed_on"] == "2021-10-22"
    indexes = inspect(adapter.engine).get_indexes(PAIRS.name)
    assert next(index for index in indexes if index["name"] == PRICE_PAIR_TARGETS.name)[
        "column_names"
    ] == [
        "area",
        "target",
    ]
    assert SqlAlchemySelectionStore(adapter.engine).load(area) == reopened.load(area)
    with adapter.engine.connect() as connection:
        assert (
            dict(connection.execute(select(PAIRS).where(PAIRS.c.area == area)).mappings().one())
            == original_pair
        )
