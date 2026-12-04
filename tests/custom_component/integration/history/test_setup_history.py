"""Setup history retains only real energy sums shared across all selected meters."""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("homeassistant")

from aiohttp import ClientSession
from homeassistant.auth import auth_manager_from_config
from homeassistant.components.energy.data import async_get_manager
from homeassistant.util import dt as dt_util

from custom_components.open_energy_planner import setup_history
from custom_components.open_energy_planner.catalogue import setup_catalogue
from custom_components.open_energy_planner.catalogue_transfer import catalogue_pages
from open_energy_planner.installation.calculation.annual_estimate import annual_estimate
from script.supervisor import provision_supervisor
from tests.custom_component.support.chain import TOKEN, running_chain, setup_energy

IMPORT_ENERGY = "sensor.setup_import"
EXPORT_ENERGY = "sensor.setup_export"
GRID_POWER = "sensor.setup_grid_power"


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


def _recorder_setup_period(monkeypatch, bad_sum):
    """Offer an unusable year boundary followed by an independently shared seven-day period."""
    end = dt_util.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=365)
    shared = end - timedelta(days=7)
    rows = {
        IMPORT_ENERGY: {start: bad_sum, shared: -2, shared + timedelta(days=1): -4, end: 5},
        EXPORT_ENERGY: {start: -5, shared: -2, end: 0},
    }
    queries = []

    def metadata(_hass, *, statistic_ids):
        """Expose only the configured signed meters with native energy sums."""
        assert statistic_ids == {IMPORT_ENERGY, EXPORT_ENERGY}
        return {
            entity: (index, {"has_sum": True, "unit_of_measurement": "kWh"})
            for index, entity in enumerate(sorted(statistic_ids))
        }

    def statistics(_hass, left, right, ids, *filters):
        """Return every range result including the bad year boundary."""
        assert ids == {IMPORT_ENERGY, EXPORT_ENERGY}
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
    return rows, queries, (start, shared, end)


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
            rows, queries, (start, shared, end) = _recorder_setup_period(monkeypatch, bad_sum)
            terms = [
                {"entity_id": IMPORT_ENERGY, "sign": 1},
                {"entity_id": EXPORT_ENERGY, "sign": -1},
            ]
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

            del rows[EXPORT_ENERGY][shared]
            assert await setup_history.setup_history(hass, terms) == []

    asyncio.run(scenario())


async def _configure_signed_grid(hass):
    """Register signed Energy channels with a real Home Assistant Energy manager."""
    hass.auth = await auth_manager_from_config(hass, [], [])
    assert await setup_energy(hass)
    for entity, unit, device_class, state_class in (
        (IMPORT_ENERGY, "kWh", "energy", "total_increasing"),
        (EXPORT_ENERGY, "kWh", "energy", "total_increasing"),
        (GRID_POWER, "W", "power", "measurement"),
    ):
        hass.states.async_set(
            entity,
            "100",
            {
                "unit_of_measurement": unit,
                "device_class": device_class,
                "state_class": state_class,
            },
        )
    manager = await async_get_manager(hass)
    await manager.async_update(
        {
            "energy_sources": [
                {
                    "type": "grid",
                    "stat_energy_from": IMPORT_ENERGY,
                    "stat_energy_to": EXPORT_ENERGY,
                    "stat_rate": GRID_POWER,
                }
            ],
            "device_consumption": [],
        }
    )


async def _publish_setup(hass, url):
    """Publish genuine catalogue pages and read the accepted setup through authenticated HTTP."""
    body = await setup_catalogue(hass)
    async with ClientSession(headers={"Authorization": f"Bearer {TOKEN}"}) as client:
        for page in catalogue_pages(body):
            async with client.post(url + "/v1/ha/catalogue", json=page) as response:
                assert response.status == 200
        async with client.get(url + "/v1/setup") as response:
            assert response.status == 200
            return body["history"], (await response.json())["annual_estimate"]


def _bind_supervisor_to_fixture(monkeypatch, url):
    """Mock platform commands and reuse Supervisor's real app read on the fixture loopback URL."""
    read_app = provision_supervisor.read_app
    monkeypatch.setattr(provision_supervisor.os, "environ", dict(provision_supervisor.os.environ))
    monkeypatch.setattr(provision_supervisor, "ha", lambda *args: {"ip_address": "fixture.invalid"})
    monkeypatch.setattr(provision_supervisor, "run", lambda *args: TOKEN)
    monkeypatch.setattr(provision_supervisor, "read_app", lambda _url, token: read_app(url, token))
    monkeypatch.setattr(provision_supervisor.provision_sample_settings, "provision", AsyncMock())
    monkeypatch.setattr(provision_supervisor.provision_device_examples, "provision", AsyncMock())
    monkeypatch.setattr(provision_supervisor.provision_ha, "provision", AsyncMock())

    @asynccontextmanager
    async def product_requests(**_arguments):
        """Allow the already established fixture pairing to remain independent of example mutations."""
        yield AsyncMock()

    monkeypatch.setattr(
        provision_supervisor.provision_device_examples, "product_requests", product_requests
    )


def test_accepted_annual_history_controls_supervisor_readiness(monkeypatch, capsys):
    """Exercise Recorder capture, app catalogue admission and Supervisor's real readiness gate."""

    async def scenario():
        """Check both an admitted alternative period and a subsequent genuinely incomplete result."""
        async with running_chain(live=True, recorder=True, fixture_devices=False) as (
            hass,
            _,
            url,
            _,
        ):
            await _configure_signed_grid(hass)
            rows, _, (_, shared, _) = _recorder_setup_period(monkeypatch, float("inf"))
            _bind_supervisor_to_fixture(monkeypatch, url)

            history, estimate = await _publish_setup(hass, url)
            assert history and all(row["points"][0][0] == shared.timestamp() for row in history)
            assert (estimate["days"], estimate["annual_kwh"]) == (7, 260.7)
            await asyncio.to_thread(asyncio.run, provision_supervisor.finish_setup())
            assert "Simulated training history: 7 complete days." in capsys.readouterr().out

            del rows[EXPORT_ENERGY][shared]
            assert await _publish_setup(hass, url) == ([], None)
            with pytest.raises(RuntimeError, match="Historical training inputs are not ready"):
                await asyncio.to_thread(asyncio.run, provision_supervisor.finish_setup())
            assert "Simulated training history" not in capsys.readouterr().out

    asyncio.run(scenario())
