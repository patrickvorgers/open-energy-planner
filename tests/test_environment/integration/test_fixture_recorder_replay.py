"""Follow real simulator seeds through native Recorder repair and replay."""

import asyncio
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest

pytest.importorskip(
    "homeassistant", reason="Run the real simulator and Recorder in the HA test image"
)

from homeassistant.components.energy.data import async_get_manager
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.db_schema import StatisticsShortTerm
from homeassistant.components.recorder.statistics import get_metadata, statistics_during_period
from homeassistant.components.recorder.util import session_scope
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from test_environment import oep_test_fixture
from test_environment.oep_test_fixture import balance
from test_environment.oep_test_fixture.existing import async_setup_existing
from tests.custom_component.support.chain import running_chain
from tests.test_environment.integration.test_simulator import wait_for_simulator_history


async def _start_fixture(hass, entry, mode):
    """Seed the fresh or preconfigured laboratory using its actual setup path."""
    manager = await async_get_manager(hass)
    if mode == "fresh":
        await manager.async_update({"energy_sources": [], "device_consumption": []})
        assert await oep_test_fixture.async_setup_entry(hass, entry)
    else:
        await manager.async_update(
            {
                "energy_sources": [
                    {
                        "type": "grid",
                        "stat_energy_from": "sensor.fixture_import",
                        "stat_energy_to": "sensor.fixture_export",
                    },
                    {"type": "solar", "stat_energy_from": "sensor.fixture_solar"},
                ],
                "device_consumption": [],
            }
        )
        for name in ("fixture_import", "fixture_export", "fixture_solar"):
            hass.states.async_set(
                "sensor." + name,
                "100",
                {
                    "unit_of_measurement": "kWh",
                    "device_class": "energy",
                    "state_class": "total_increasing",
                },
            )
        assert await async_setup_existing(hass, entry)
    await wait_for_simulator_history(hass)
    await get_instance(hass).async_block_till_done()
    return manager


async def _solar_statistics(hass, recorder, source, start):
    """Read one complete seeded hour and its native counter origin."""
    rows = await recorder.async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        start + timedelta(hours=1),
        {source},
        "5minute",
        {"energy": "kWh"},
        {"sum", "state"},
    )
    assert len(rows[source]) == 12
    return rows[source]


async def _inject_sum_spike(hass, recorder, source, original):
    """Corrupt one stored sum in the disposable test database, preserving its state."""

    def corrupt():
        """Insert a discontinuity into the exact generated short-term point."""
        metadata_id, _ = get_metadata(hass, statistic_ids={source})[source]
        with session_scope(session=recorder.get_session()) as session:
            row = (
                session.query(StatisticsShortTerm)
                .filter_by(metadata_id=metadata_id, start_ts=original["start"])
                .one()
            )
            row.sum += 5.0

    await recorder.async_add_executor_job(corrupt)


async def _repair(hass, data):
    """Invoke the registered fixture service through Home Assistant."""
    return await hass.services.async_call(
        "oep_test_fixture", "repair_energy_balance", data, blocking=True, return_response=True
    )


@pytest.mark.parametrize("mode", ["fresh", "existing"])
def test_seeded_fixture_repairs_native_recorder_origin_once(mode, monkeypatch):
    """Repair a seeded series and prove the prior preferences and derived readings survive replay."""

    async def scenario():
        """Exercise actual seed, preview, apply and idempotent native replay."""
        async with running_chain(live=True, recorder=True) as (hass, entry, _url, _root):
            manager = await _start_fixture(hass, entry, mode)
            preferences = deepcopy(manager.data)
            source = next(
                row["stat_energy_from"]
                for row in preferences["energy_sources"]
                if row["type"] == "solar"
            )
            recorder = get_instance(hass)
            now = dt_util.utcnow()
            start = (now - timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
            original = (await _solar_statistics(hass, recorder, source, start))[5]
            await _inject_sum_spike(hass, recorder, source, original)
            spike = (await _solar_statistics(hass, recorder, source, start))[5]
            assert spike["sum"] == pytest.approx(original["sum"] + 5.0)
            assert spike["state"] == pytest.approx(original["state"])

            safe_now = now.replace(minute=now.minute // 5 * 5 + 2, second=30)
            monkeypatch.setattr(balance, "dt_util", SimpleNamespace(utcnow=lambda: safe_now))
            preview = await _repair(hass, {})
            assert not preview["applied"]
            assert any(
                row.get("entity_id") == source
                and row.get("reason") == "simulated_source_origin_discontinuity"
                for row in preview["repairs"]
            )
            action = {"apply": True, "expected_revision": preview["revision"]}
            applied = await _repair(hass, action)
            assert applied["applied"] and applied["journal_status"] == "completed"

            repaired_hour = await _solar_statistics(hass, recorder, source, start)
            repaired = repaired_hour[5]
            assert repaired["state"] == pytest.approx(original["state"])
            assert repaired["sum"] == pytest.approx(original["sum"])
            replay = await _repair(hass, action)
            assert not replay["applied"] and replay["repairs"] == []
            assert await _solar_statistics(hass, recorder, source, start) == repaired_hour
            journal = await Store(
                hass, 1, "oep_test_balance_repairs." + entry.entry_id
            ).async_load()
            assert journal["status"] == "completed"
            assert manager.data == preferences

    asyncio.run(scenario())
