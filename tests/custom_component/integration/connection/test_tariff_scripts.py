"""Exercise the documented tariffs through Home Assistant's real script engine."""

import asyncio
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

pytest.importorskip("homeassistant")

from homeassistant import bootstrap, loader
from homeassistant.config_entries import ConfigEntries
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.open_energy_planner.tariff_scripts import TariffScriptBridge


def test_documented_script_rates_cross_the_night_boundary(tmp_path):
    """Call the installed HA script with two UTC quarters and read the actual response."""

    async def scenario():
        """Use a temporary Home Assistant test instance and the documented script."""
        hass = HomeAssistant(str(tmp_path))
        loader.async_setup(hass)
        hass.config_entries = ConfigEntries(hass, {})
        await bootstrap.async_load_base_functionality(hass)
        script = yaml.safe_load(
            Path("docs/assets/oep-night-and-day-tariffs.yaml").read_text(encoding="utf-8")
        )
        timezone = dt_util.DEFAULT_TIME_ZONE
        dt_util.set_default_time_zone(ZoneInfo("Europe/Amsterdam"))
        try:
            assert await async_setup_component(
                hass, "script", {"script": {"oep_tariff_test": script}}
            )
            await hass.async_block_till_done()
            slots = [
                {"start": "2027-01-08T04:45:00+00:00", "end": "2027-01-08T05:00:00+00:00"},
                {"start": "2027-01-08T05:00:00+00:00", "end": "2027-01-08T05:15:00+00:00"},
            ]
            reply = await TariffScriptBridge(hass).call(
                {"entity_id": "script.oep_tariff_test", "slots": slots, "currency": "EUR"}
            )
            assert reply == {
                # The fixed-rate template uses the Home Assistant currency.
                "prices": [
                    {**slots[0], "import": 0.18, "export": 0.08},
                    {**slots[1], "import": 0.27, "export": 0.08},
                ],
            }
        finally:
            dt_util.set_default_time_zone(timezone)
            await hass.async_stop(force=True)

    asyncio.run(scenario())


def test_octopus_example_uses_half_hour_rates_and_leaves_unpublished_quarters_out(tmp_path):
    """Run the downloadable script against synthetic Octopus event attributes."""

    async def scenario():
        hass = HomeAssistant(str(tmp_path))
        hass.config.currency = "GBP"
        loader.async_setup(hass)
        hass.config_entries = ConfigEntries(hass, {})
        await bootstrap.async_load_base_functionality(hass)
        script = yaml.safe_load(
            Path("docs/assets/oep-octopus-uk-tariffs.yaml").read_text(encoding="utf-8")
        )
        start, midpoint, end, beyond = (
            "2027-01-08T05:30:00+00:00",
            "2027-01-08T05:45:00+00:00",
            "2027-01-08T06:00:00+00:00",
            "2027-01-08T06:15:00+00:00",
        )
        slots = [
            {"start": lower, "end": upper}
            for lower, upper in [(start, midpoint), (midpoint, end), (end, beyond)]
        ]
        for key, price in (("import_today", -0.02), ("export_today", 0.08)):
            hass.states.async_set(
                script["variables"][key],
                start,
                {"rates": [{"start": start, "end": end, "value_inc_vat": price}]},
            )
        try:
            assert await async_setup_component(
                hass, "script", {"script": {"oep_octopus_test": script}}
            )
            await hass.async_block_till_done()
            bridge = TariffScriptBridge(hass)
            job = {"entity_id": "script.oep_octopus_test", "slots": slots, "currency": "GBP"}
            assert await bridge.call(job) == {
                "available_until": end,
                "prices": [{**slot, "import": -0.02, "export": 0.08} for slot in slots[:2]],
            }
            assert await bridge.call({**job, "slots": slots[:2]}) == {
                "prices": [{**slot, "import": -0.02, "export": 0.08} for slot in slots[:2]],
            }
            assert await bridge.call({**job, "currency": "EUR"}) is None
        finally:
            await hass.async_stop(force=True)

    asyncio.run(scenario())
