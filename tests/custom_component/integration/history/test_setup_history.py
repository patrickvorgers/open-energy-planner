"""Setup history retains only real energy sums shared across all selected meters."""

import asyncio
from datetime import timedelta

import pytest

pytest.importorskip("homeassistant")

from homeassistant.util import dt as dt_util

from custom_components.open_energy_planner import setup_history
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
