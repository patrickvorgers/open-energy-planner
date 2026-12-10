"""Verify battery efficiency evidence from real Home Assistant Recorder statistics."""

import asyncio
from datetime import timedelta

import pytest

pytest.importorskip("homeassistant")

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import async_import_statistics
from homeassistant.util import dt as dt_util

from custom_components.open_energy_planner.battery_history import battery_setup_history
from open_energy_planner.installation.calculation.battery_efficiency import (
    battery_efficiency_estimates,
)
from tests.custom_component.support.chain import running_chain

BATTERY = {
    "energy_entity": "sensor.example_out",
    "charge_energy_entity": "sensor.example_in",
    "soc_entity": "sensor.example_soc",
    "capacity_kwh": 20,
}


def _import_statistics(hass, entity, unit, field, points, start):
    """Provide Recorder-native hourly state or mean statistics in explicit units."""
    is_energy = field == "state"
    async_import_statistics(
        hass,
        {
            "statistic_id": entity,
            "source": "recorder",
            "name": None,
            "has_sum": is_energy,
            "mean_type": StatisticMeanType.NONE if is_energy else StatisticMeanType.ARITHMETIC,
            "unit_of_measurement": unit,
            "unit_class": "energy" if is_energy else "unitless",
        },
        [
            {
                "start": start + timedelta(hours=index),
                **({"state": value, "sum": value} if is_energy else {"mean": value}),
            }
            for index, value in enumerate(points)
        ],
    )


def test_real_recorder_battery_counters_feed_dc_efficiency_estimate():
    """Align three real statistics channels and normalize Wh before estimating."""

    async def scenario():
        """Run the HA adapter and app calculation on the same recorded hours."""
        async with running_chain(recorder=True, fixture_devices=False) as (hass, _, _, _):
            now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
            start = now - timedelta(hours=12)
            _import_statistics(
                hass,
                BATTERY["charge_energy_entity"],
                "Wh",
                "state",
                [10000, 10000, 15000, 15000, 15000, 20000, 20000, 20000],
                start,
            )
            _import_statistics(
                hass,
                BATTERY["energy_entity"],
                "kWh",
                "state",
                [5, 5, 5, 9.8, 9.8, 9.8, 14.6, 14.6],
                start,
            )
            _import_statistics(
                hass,
                BATTERY["soc_entity"],
                "%",
                "mean",
                [20, 20, 50, 20, 20, 50, 20, 20],
                start,
            )
            await get_instance(hass).async_block_till_done()
            history = await battery_setup_history(hass, [BATTERY])
            assert history[BATTERY["energy_entity"]][0] == [
                int((start + timedelta(hours=1)).timestamp()),
                20,
                10,
                5,
            ]
            result = battery_efficiency_estimates(history, [BATTERY], now)[BATTERY["energy_entity"]]
            assert (result["cycle_count"], result["charged_kwh"], result["round_trip_percent"]) == (
                2,
                10,
                96,
            )

    asyncio.run(scenario())
