"""Setup history retains only real energy sums shared across all selected meters."""

import asyncio
from datetime import timedelta

import pytest

pytest.importorskip("homeassistant")

from homeassistant.util import dt as dt_util

from custom_components.open_energy_planner import setup_history
from open_energy_planner.installation.calculation.annual_estimate import annual_estimate
from tests.custom_component.support.chain import running_chain


def test_setup_complete_boundaries_use_only_two_recorder_queries(monkeypatch):
    """Use both common year boundaries without scanning the historical range."""

    async def scenario():
        """Run the production reader in HA's actual Recorder executor."""
        async with running_chain(recorder=True, fixture_devices=False) as (hass, _, _, _):
            first, second = "sensor.setup_first", "sensor.setup_second"
            terms = [{"entity_id": entity} for entity in (first, second)]
            end = dt_util.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
            start = end - timedelta(days=365)
            hour = timedelta(hours=1)
            sums = {start: {first: 5, second: 0}, end: {first: 25, second: 62}}
            queries = []

            def metadata_for(_hass, *, statistic_ids):
                """Give each selected meter a cumulative energy statistic."""
                assert statistic_ids == {first, second}
                return {
                    first: (1, {"has_sum": True, "unit_of_measurement": "Wh"}),
                    second: (2, {"has_sum": True, "unit_of_measurement": "kWh"}),
                }

            def statistics(_hass, left, right, ids, period, units, fields):
                """Return distinct genuine readings in each one-hour boundary window."""
                queries.append((left, right, ids, period, units, fields))
                if right - left != hour:
                    return {}
                return {
                    entity: [{"end": right.timestamp(), "sum": value}]
                    for entity, value in sums[right].items()
                }

            monkeypatch.setattr(setup_history, "get_metadata", metadata_for)
            monkeypatch.setattr(setup_history, "statistics_during_period", statistics)
            assert await setup_history.setup_history(hass, terms) == [
                {"entity_id": first, "points": [[start.timestamp(), 5], [end.timestamp(), 25]]},
                {"entity_id": second, "points": [[start.timestamp(), 0], [end.timestamp(), 62]]},
            ]
            assert queries == [
                (boundary - hour, boundary, {first, second}, "hour", {"energy": "kWh"}, {"sum"})
                for boundary in (start, end)
            ]

    asyncio.run(scenario())


def test_setup_endpoints_require_convertible_metadata_and_two_common_midnights(monkeypatch):
    """Reject unsupported metadata before a query and never turn disjoint histories into coverage."""

    async def scenario():
        """Run the production reader in HA's actual Recorder executor."""
        async with running_chain(recorder=True, fixture_devices=False) as (hass, _, _, _):
            first, second = "sensor.setup_first", "sensor.setup_second"
            terms = [{"entity_id": entity} for entity in (first, second)]
            end = dt_util.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
            start = end - timedelta(days=365)
            hour = timedelta(hours=1)
            shared = end - timedelta(days=10)
            second_start = {"end": start.timestamp(), "sum": None}
            queries = []
            metadata = {
                first: (1, {"has_sum": True, "unit_of_measurement": "Wh"}),
                second: (2, {"has_sum": False, "unit_of_measurement": "kWh"}),
            }

            def metadata_for(_hass, *, statistic_ids):
                """Expose both selected meters using Recorder's metadata envelope."""
                assert statistic_ids == {first, second}
                return metadata

            def statistics(_hass, left, right, ids, period, units, fields):
                """Offer one shared midnight, one shared nonmidnight and one unknown endpoint."""
                queries.append((left, right, ids, period, units, fields))
                if right - left > hour:
                    return {
                        first: [
                            {"end": row.timestamp(), "sum": 5}
                            for row in (start, shared - hour, shared)
                        ],
                        second: [
                            {"end": (shared - hour).timestamp(), "sum": 60},
                            {"end": shared.timestamp(), "sum": 61},
                            second_start,
                            {"end": end.timestamp(), "sum": 62},
                        ],
                    }
                return {}

            monkeypatch.setattr(setup_history, "get_metadata", metadata_for)
            monkeypatch.setattr(setup_history, "statistics_during_period", statistics)
            assert await setup_history.setup_history(hass, terms) == []
            assert queries == []

            metadata[second][1]["has_sum"] = True
            assert await setup_history.setup_history(hass, terms) == []
            assert queries == [
                (left, right, {first, second}, "hour", {"energy": "kWh"}, {"sum"})
                for left, right in ((start - hour, start), (end - hour, end), (start - hour, end))
            ]
            second_start["sum"] = 0
            assert await setup_history.setup_history(hass, terms) == [
                {"entity_id": first, "points": [[start.timestamp(), 5], [shared.timestamp(), 5]]},
                {"entity_id": second, "points": [[start.timestamp(), 0], [shared.timestamp(), 61]]},
            ]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "bad_sum",
    [None, float("nan"), float("inf"), float("-inf")],
    ids=["ordinary-gap", "nan", "positive-infinity", "negative-infinity"],
)
def test_setup_uses_shared_finite_history_after_an_invalid_year_boundary(monkeypatch, bad_sum):
    """Retry the common period and keep usable signed cumulative sums through estimation."""

    async def scenario():
        """Run the actual Recorder reader before feeding its compact rows to the app estimate."""
        async with running_chain(recorder=True, fixture_devices=False) as (hass, _, _, _):
            imported, exported = "sensor.setup_import", "sensor.setup_export"
            terms = [{"entity_id": imported, "sign": 1}, {"entity_id": exported, "sign": -1}]
            end = dt_util.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
            start = end - timedelta(days=365)
            shared = end - timedelta(days=7)
            rows = {
                imported: {start: bad_sum, shared: -2, shared + timedelta(days=1): -4, end: 5},
                exported: {start: -5, shared: -2, end: 0},
            }
            queries = []

            def metadata(_hass, *, statistic_ids):
                """Expose only the configured signed meters with native energy sums."""
                assert statistic_ids == {imported, exported}
                return {
                    entity: (index, {"has_sum": True, "unit_of_measurement": "kWh"})
                    for index, entity in enumerate(statistic_ids)
                }

            def statistics(_hass, left, right, ids, *filters):
                """Return every range result including the bad year boundary."""
                assert ids == {imported, exported}
                assert filters == ("hour", {"energy": "kWh"}, {"sum"})
                queries.append((left, right))
                return {
                    entity: [
                        {"end": instant.timestamp(), "sum": value}
                        for instant, value in rows[entity].items()
                        if left < instant <= right
                    ]
                    for entity in ids
                }

            monkeypatch.setattr(setup_history, "get_metadata", metadata)
            monkeypatch.setattr(setup_history, "statistics_during_period", statistics)
            history = await setup_history.setup_history(hass, terms)
            assert annual_estimate(terms, history, now=end) == {
                "annual_kwh": 260.7,
                "days": 7,
                "start": shared.timestamp(),
                "end": end.timestamp(),
                "extrapolated": True,
            }
            hour = timedelta(hours=1)
            assert queries == [(start - hour, start), (end - hour, end), (start - hour, end)]

            del rows[exported][shared]
            assert await setup_history.setup_history(hass, terms) == []

    asyncio.run(scenario())
