"""Native Recorder data and acceptance stages for Energy Setup and bonus counters."""

import asyncio
from datetime import timedelta
from unittest.mock import patch

import pytest
from aiohttp import ClientSession
from homeassistant.auth import auth_manager_from_config
from homeassistant.components import persistent_notification
from homeassistant.components.energy.data import async_get_manager
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import async_import_statistics
from homeassistant.util import dt as dt_util

from custom_components.open_energy_planner import setup_history as setup_reader
from custom_components.open_energy_planner.catalogue import setup_catalogue
from open_energy_planner.storage.counters import CounterStore
from tests.custom_component.support.chain import TOKEN, setup_energy
from tests.database.support.archive import make_store


def bonus_statistics_rows(start, count, factor, mode, end):
    """Generate hourly accumulator and physical meter evidence for one mode."""
    rows = [
        {
            "start": start + timedelta(hours=index - 1),
            "sum": (100 + 2 * index) * factor,
            "state": None
            if mode == "sum_only"
            else (1 if mode == "physical_reset" and index == count else 500 + 2 * index) * factor,
        }
        for index in range(3 if mode == "late" else 0, count + 1)
    ]
    if mode == "gap":
        rows.pop(1)
    if mode == "empty":
        # Metadata exists, but the sole row is outside the requested range.
        rows = [{"start": end, "sum": 100, "state": 500}]
    if mode == "negative_difference":
        rows[-1]["sum"] = 99
    return rows


async def seed_bonus_statistics(hass, unit, factor, mode, start, end, count):
    """Import eligible Recorder statistics and expose present sensor states."""
    rows = bonus_statistics_rows(start, count, factor, mode, end)
    if mode not in ("missing_recorder", "missing_metadata"):
        async_import_statistics(
            hass,
            {
                "statistic_id": "sensor.input_export",
                "source": "recorder",
                "name": None,
                "has_sum": True,
                "mean_type": StatisticMeanType.NONE,
                "unit_of_measurement": unit,
                "unit_class": "energy",
            },
            rows,
        )
        if mode == "multiple":
            async_import_statistics(
                hass,
                {
                    "statistic_id": "sensor.second_export",
                    "source": "recorder",
                    "name": None,
                    "has_sum": True,
                    "mean_type": StatisticMeanType.NONE,
                    "unit_of_measurement": "Wh",
                    "unit_class": "energy",
                },
                [{**row, "sum": row["sum"] * 1000, "state": row["state"] * 1000} for row in rows],
            )
        await get_instance(hass).async_block_till_done()
    for entity, value, sensor_unit in (
        ("sensor.grid", 0, "W"),
        ("sensor.soc", 50, "%"),
        ("sensor.battery", 0, "W"),
        ("sensor.input_export", (500 + 2 * count + 0.5) * factor, unit),
    ):
        hass.states.async_set(entity, str(value), {"unit_of_measurement": sensor_unit})


async def configure_bonus_sources(hass, session, url, unit, mode, count):
    """Bind the fixture export and grid sources through the app."""
    body = {
        "bindings": [
            {"key": "grid.power", "quantity": "power", "entity_id": "sensor.grid"},
            {
                "key": "grid.export_energy",
                "quantity": "energy",
                "entity_id": "sensor.input_export",
            },
        ]
    }
    if mode == "multiple":
        hass.states.async_set(
            "sensor.second_export",
            (500 + 2 * count + 0.5) * 1000,
            {"unit_of_measurement": "Wh"},
        )
        body["bindings"].append(
            {
                "key": "grid.export_energy.1",
                "quantity": "energy",
                "entity_id": "sensor.second_export",
            }
        )
    async with session.put(url + "/v1/sources", json=body) as response:
        assert response.status == 200


async def configure_bonus_contract(session, url, start):
    """Install a contract whose bonus starts with the Recorder evidence."""
    body = {
        "contract_id": "history-test",
        "market_area": "NL",
        "currency": "EUR",
        "periods": [
            {
                "effective_from": start.isoformat(),
                "effective_until": None,
                "import_formula": "market",
                "export_formula": "market",
            }
        ],
    }
    body["bonuses"] = [
        {
            "rule_id": "solar",
            "effective_from": start.isoformat(),
            "rate_formula": "0.04",
            "cap_kwh": 10000,
            "timezone": "UTC",
            "reset_month": start.month,
            "reset_day": start.day,
        }
    ]
    async with session.put(url + "/v1/contracts", json=body) as response:
        assert response.status == 200


async def wait_for_reported_grid_fault(reports, fault):
    """Wait for the exact required source fault to be reported."""
    async with asyncio.timeout(5):
        while True:
            observations = await reports.get()
            if any(
                issue["reason"] == fault and issue["entity_id"] == "sensor.grid"
                for issue in observations["issues"]
            ):
                break


async def wait_for_grid_fault_clearance(reports):
    """Wait for the required grid source to report without any issues."""
    async with asyncio.timeout(5):
        while any(issue["entity_id"] == "sensor.grid" for issue in (await reports.get())["issues"]):
            pass


async def assert_bonus_retry_keeps_source_fault_visible(hass, coordinator):
    """Verify current source failures appear before Recorder retry."""
    original_upload = coordinator.client.observations
    reports = asyncio.Queue()

    async def observe_upload(report):
        """Observe accepted current evidence independently of Recorder status."""
        receipt = await original_upload(report)
        reports.put_nowait(receipt["observations"])
        return receipt

    with (
        patch.object(coordinator.client, "observations", observe_upload),
        patch.object(coordinator, "measurement_grace_until", 0.0),
    ):
        for fault in ("missing_entity", "unsupported_unit"):
            with patch.object(
                persistent_notification,
                "async_create",
                wraps=persistent_notification.async_create,
            ) as notify:
                if fault == "missing_entity":
                    hass.states.async_remove("sensor.grid")
                else:
                    hass.states.async_set("sensor.grid", "0", {"unit_of_measurement": "C"})
                await wait_for_reported_grid_fault(reports, fault)
                assert coordinator.issue == "measurement_sources_unusable"
                assert "sensor.grid" in notify.call_args.args[1]
            hass.states.async_set("sensor.grid", "0", {"unit_of_measurement": "W"})
            await wait_for_grid_fault_clearance(reports)
            assert coordinator.issue == "bonus_history_unavailable"


async def assert_unavailable_bonus_evidence(hass, coordinator, session, url, root, mode, saved):
    """Verify missing Recorder evidence makes the bonus unusable."""
    assert saved["status"] == "not_configured"
    assert coordinator.issue == "bonus_history_unavailable"
    if mode == "empty":
        async with session.get(url + "/v1/snapshot") as response:
            assert (await response.json())["bonus_history"]["issue"] == "history_missing"
    retry = coordinator.history_bridge.retry_after
    await coordinator.sync()
    assert coordinator.history_bridge.retry_after == retry
    await assert_bonus_retry_keeps_source_fault_visible(hass, coordinator)
    async with session.get(url + "/v1/contracts/budgets") as response:
        budget = (await response.json())["budgets"][0]
        assert budget["used_kwh"] is None
        assert budget["confirmation"] is None
    assert make_store(root / "app", CounterStore).current is None


async def assert_accepted_bonus_evidence(
    coordinator, session, url, root, mode, saved, start, end, count
):
    """Verify imported meter evidence and its persisted bonus counter."""
    assert saved["status"] == "configured", coordinator.issue
    seed = saved["seeds"][0]
    assert seed["statistics"]["series"][0]["metadata_id"] > 0
    assert seed["statistics"]["series"][0]["source"] == "recorder"
    if mode == "late":
        assert seed["used_kwh"] is None
        assert seed["statistics"]["prefix_kwh"] is None
        assert seed["statistics"]["reference_at"] == (start + timedelta(hours=3)).isoformat()
        return
    multiplier = 2 if mode == "multiple" else 1
    assert seed["used_kwh"] == pytest.approx(
        0 if mode == "negative_difference" else count * 2 * multiplier
    )
    physical = {"sum_only": None, "physical_reset": 1}.get(mode, (500 + count * 2) * multiplier)
    if physical is None:
        assert seed["meter_kwh"] is None
    else:
        assert seed["meter_kwh"] == pytest.approx(physical)
    if mode == "multiple":
        assert len(seed["component_meters"]) == 2
    assert seed["observed_at"] == end.isoformat()
    await coordinator.sync()
    assert coordinator.issue is None
    if mode == "negative_difference":
        async with session.get(url + "/v1/notifications") as response:
            notices = (await response.json())["notifications"]
        assert any(notice["code"] == "bonus_statistics_negative_difference" for notice in notices)
    assert make_store(root / "app", CounterStore).current.version == saved["version"]


async def configure_setup_meters(hass, history_days, second_history_days):
    """Expose the fixture grid meters to the native Energy integration."""
    hass.auth = await auth_manager_from_config(hass, [], [])
    assert await setup_energy(hass)
    manager = await async_get_manager(hass)
    channels = {"sensor.setup_import": (history_days, 10)}
    if second_history_days:
        channels["sensor.setup_second_import"] = (second_history_days, 3)
    sources = [
        {
            "type": "grid",
            "flow_from": [{"stat_energy_from": entity} for entity in channels],
            "flow_to": [],
        }
    ]
    await manager.async_update({"energy_sources": sources, "device_consumption": []})
    end = dt_util.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=history_days)
    return manager, channels, sources, start, end


async def seed_setup_meter_statistics(hass, channels, end):
    """Import the boundary samples and complete hourly meter history."""
    for entity, (available_days, daily_kwh) in channels.items():
        hass.states.async_set(
            entity,
            "100",
            {
                "unit_of_measurement": "kWh",
                "device_class": "energy",
                "state_class": "total_increasing",
            },
        )
        async_import_statistics(
            hass,
            {
                "statistic_id": entity,
                "source": "recorder",
                "name": None,
                "has_sum": True,
                "mean_type": StatisticMeanType.NONE,
                "unit_of_measurement": "kWh",
                "unit_class": "energy",
            },
            [
                {
                    "start": end
                    - timedelta(days=available_days)
                    + timedelta(hours=hour_offset - 1),
                    "sum": 100 + hour_offset * daily_kwh / 24,
                    "state": 100 + hour_offset * daily_kwh / 24,
                }
                for hour_offset in range(available_days * 24 + 1)
            ]
            + [
                {
                    "start": end,
                    "sum": 100 + available_days * daily_kwh + 9,
                    "state": 100 + available_days * daily_kwh + 9,
                }
            ],
        )
    await get_instance(hass).async_block_till_done()


async def assert_setup_recorder_windows(
    monkeypatch, hass, channels, start, end, history_days, expected_days
):
    """Observe and validate the native Recorder queries and their output."""
    queries = []
    original_read = setup_reader.statistics_during_period

    def observe_read(source_hass, first, last, *arguments):
        """Observe real Recorder query windows without replacing its returned measurements."""
        queries.append((first, last))
        return original_read(source_hass, first, last, *arguments)

    with monkeypatch.context() as patch:
        patch.setattr(setup_reader, "statistics_during_period", observe_read)
        body = await setup_catalogue(hass)
    assert body["suggestions"]["energy_status"] == "ready"
    reference = end - timedelta(days=expected_days)
    assert len(body["history"]) == len(channels)
    for channel in body["history"]:
        assert len(channel["points"]) == 2
        assert channel["points"][0][0] == reference.timestamp()
        assert channel["points"][-1][0] == end.timestamp()
        available_days, daily_kwh = channels[channel["entity_id"]]
        assert channel["points"][0][1] == 100 + (available_days - expected_days) * daily_kwh
        assert channel["points"][-1][1] == 100 + available_days * daily_kwh
    if history_days == 365:
        assert set(queries) == {
            (start - timedelta(hours=1), start),
            (end - timedelta(hours=1), end),
        }
    else:
        assert any(last - first > timedelta(days=364) for first, last in queries)
    return body


async def assert_setup_annual_estimate(url, body, history_days, second_history_days, expected_days):
    """Upload the native catalogue and verify the app estimate."""
    async with ClientSession(headers={"Authorization": f"Bearer {TOKEN}"}) as session:
        async with session.post(url + "/v1/ha/catalogue", json=body) as response:
            assert response.status == 200
        async with session.get(url + "/v1/setup") as response:
            setup = await response.json()
    assert setup["annual_estimate"]["annual_kwh"] == (4745 if second_history_days else 3650)
    assert setup["annual_estimate"]["days"] == expected_days
    assert setup["annual_estimate"]["extrapolated"] is (history_days < 365)
