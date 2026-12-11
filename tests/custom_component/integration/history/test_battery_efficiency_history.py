"""Verify battery efficiency evidence from real Home Assistant Recorder statistics."""

import asyncio
import logging
from datetime import timedelta
from types import SimpleNamespace

import pytest

pytest.importorskip("homeassistant")

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import async_import_statistics
from homeassistant.util import dt as dt_util
from sqlalchemy.exc import SQLAlchemyError

from custom_components.open_energy_planner import battery_history as recorder_history
from custom_components.open_energy_planner.battery_history import battery_setup_history
from open_energy_planner.installation.calculation.battery_efficiency import (
    BatteryEvidenceBinding,
    battery_efficiency_estimates,
)
from tests.custom_component.support.chain import running_chain

BATTERY = {
    "energy_entity": "sensor.example_out",
    "charge_energy_entity": "sensor.example_in",
    "soc_entity": "sensor.example_soc",
    "capacity_kwh": 20,
}


def _import_statistics(hass, entity, unit, points, start):
    """Provide Recorder-native hourly state or mean statistics in explicit units."""
    is_energy = unit != "%"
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
                **(
                    {"state": value, "sum": value}
                    if is_energy
                    else {"mean": value, "min": value - 0.1, "max": value + 0.1}
                ),
            }
            for index, value in enumerate(points)
        ],
    )


@pytest.mark.parametrize("age_days", [90, 366])
def test_real_recorder_battery_counters_feed_dc_efficiency_estimate(age_days):
    """Align three real statistics channels and normalize Wh before estimating."""

    async def scenario():
        """Run the HA adapter and app calculation on the same recorded hours."""
        async with running_chain(recorder=True, fixture_devices=False) as (hass, _, _, _):
            now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
            start = now - timedelta(days=age_days)
            _import_statistics(
                hass,
                BATTERY["charge_energy_entity"],
                "Wh",
                [10000, 10000, 15000, 15000, 15000, 20000, 20000, 20000],
                start,
            )
            _import_statistics(
                hass,
                BATTERY["energy_entity"],
                "kWh",
                [5, 5, 5, 9.8, 9.8, 9.8, 14.6, 14.6],
                start,
            )
            _import_statistics(
                hass,
                BATTERY["soc_entity"],
                "%",
                [20, 20, 50, 20, 20, 50, 20, 20],
                start,
            )
            recent = now - timedelta(hours=12)
            _import_statistics(hass, BATTERY["charge_energy_entity"], "Wh", [20000] * 8, recent)
            _import_statistics(hass, BATTERY["energy_entity"], "kWh", [14.6] * 8, recent)
            _import_statistics(hass, BATTERY["soc_entity"], "%", [20] * 8, recent)
            await get_instance(hass).async_block_till_done()
            history = await battery_setup_history(hass, [BATTERY])
            binding = BatteryEvidenceBinding(
                BATTERY["energy_entity"],
                BATTERY["charge_energy_entity"],
                BATTERY["soc_entity"],
                BATTERY["capacity_kwh"],
            )
            estimates = battery_efficiency_estimates(history, [binding], now)
            if age_days == 366:
                assert len(history[0]["rows"]) == 8
                assert estimates == {}
                return
            assert history[0]["meter"] == BATTERY["energy_entity"]
            assert history[0]["rows"][0] == [
                int((start + timedelta(hours=1)).timestamp()),
                [19.9, 20.1],
                10,
                5,
            ]
            result = estimates[BATTERY["energy_entity"]]
            assert result["start"] == (start + timedelta(hours=2)).isoformat()
            assert result["end"] == (start + timedelta(hours=8)).isoformat()
            assert (result["cycle_count"], result["charged_kwh"], result["round_trip_percent"]) == (
                2,
                10,
                96,
            )

    asyncio.run(scenario())


def test_battery_history_is_optional_when_recorder_fails(monkeypatch, caplog):
    """Keep setup usable and omit private read details from diagnostics."""
    hass = SimpleNamespace(data={}, config=SimpleNamespace(components={"recorder"}))
    failure = SQLAlchemyError("Private synthetic meter details")

    def failed_read(*_args, **_kwargs):
        """Raise from the native Recorder API."""
        raise failure

    async def execute(reader, *args):
        """Run the synchronous Recorder job in this fixture."""
        return reader(*args)

    recorder = SimpleNamespace(async_add_executor_job=execute)
    monkeypatch.setattr(recorder_history, "get_instance", lambda _hass: recorder)
    monkeypatch.setattr(recorder_history, "get_metadata", failed_read)
    with caplog.at_level(logging.DEBUG, logger=recorder_history.__name__):
        assert asyncio.run(battery_setup_history(hass, [BATTERY])) == []
    assert "Optional battery efficiency history unavailable." in caplog.text
    assert "Private synthetic meter details" not in caplog.text


def test_unexpected_battery_history_processing_failure_stays_visible(monkeypatch):
    """Catch the optional platform read without masking an app processing error."""
    hass = SimpleNamespace(data={}, config=SimpleNamespace(components={"recorder"}))

    async def execute(reader, *args):
        """Run the synchronous Recorder job in this fixture."""
        return reader(*args)

    def failed_processing(*_args):
        """Model a mistake in processing observations outside the native read."""
        raise TypeError("Synthetic processing failure")

    recorder = SimpleNamespace(async_add_executor_job=execute)
    monkeypatch.setattr(recorder_history, "get_instance", lambda _hass: recorder)
    monkeypatch.setattr(recorder_history, "_battery_rows", failed_processing)
    with pytest.raises(TypeError, match="Synthetic processing failure"):
        asyncio.run(battery_setup_history(hass, [BATTERY]))


@pytest.mark.parametrize("shared_role", ["charge_energy_entity", "energy_entity", "cross_role"])
def test_shared_energy_meter_does_not_schedule_ambiguous_evidence(monkeypatch, shared_role):
    """Keep ambiguous metadata from interfering with the uniquely paired battery."""
    second = {
        **BATTERY,
        "soc_entity": "sensor.other_soc",
        "charge_energy_entity": "sensor.other_in",
        "energy_entity": "sensor.other_out",
    }
    if shared_role == "cross_role":
        second["energy_entity"] = BATTERY["charge_energy_entity"]
    else:
        second[shared_role] = BATTERY[shared_role]
    unique = {
        **BATTERY,
        "charge_energy_entity": "sensor.unique_in",
        "energy_entity": "sensor.unique_out",
    }
    queried = []

    def read(_hass, meters, _start, _end):
        """Record the devices admitted for physical history reads."""
        queried.append(meters[1])
        return [[1, [20, 20], 100, 80]]

    monkeypatch.setattr(recorder_history, "_battery_rows", read)
    history = recorder_history._read_history(None, [BATTERY, second, unique], dt_util.utcnow())
    assert queried == ["sensor.unique_out"]
    assert history[0]["meter"] == "sensor.unique_out"


def test_battery_query_slot_survives_timeout(monkeypatch):
    """A subsequent refresh cannot duplicate the admitted worker after timeout."""
    hass = SimpleNamespace(data={}, config=SimpleNamespace(components={"recorder"}))
    calls = []

    async def scenario():
        """Control the real admission and timeout with executor-shaped futures."""
        loop = asyncio.get_running_loop()

        def schedule(*_args):
            """Model an admitted worker that cannot be interrupted by its observer."""
            future = loop.create_future()
            calls.append(future)
            if len(calls) == 2:
                future.set_result([])
            return future

        monkeypatch.setattr(
            recorder_history,
            "get_instance",
            lambda _hass: SimpleNamespace(async_add_executor_job=schedule),
        )
        monkeypatch.setattr(recorder_history, "_QUERY_TIMEOUT_SECONDS", 0)
        assert await battery_setup_history(hass, [BATTERY]) == []
        assert len(calls) == 1
        assert not calls[0].done()
        assert await battery_setup_history(hass, [BATTERY]) == []
        assert len(calls) == 1
        calls[0].set_result([])
        assert await battery_setup_history(hass, [BATTERY]) == []
        assert len(calls) == 2

    asyncio.run(scenario())


def test_incomplete_dashboard_cannot_request_battery_observations(monkeypatch):
    """An omitted invalid battery can hide a shared meter from the eligible battery list."""
    from custom_components.open_energy_planner import setup_history

    async def unexpected_read(*_args):
        """Detect any battery Recorder work for incomplete Energy authority."""
        pytest.fail("Incomplete Energy dashboard scheduled a battery history query")

    monkeypatch.setattr(setup_history, "battery_setup_history", unexpected_read)
    hints = {"energy_status": "incomplete", "terms": [], "batteries": [BATTERY]}
    assert asyncio.run(setup_history.setup_histories(None, hints, enabled=True)) == {"history": []}
