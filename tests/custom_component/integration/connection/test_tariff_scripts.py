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
        section = (
            Path("docs/users/contract.md")
            .read_text(encoding="utf-8")
            .split("### Example: fixed night and day tariffs", 1)[1]
        )
        script = yaml.safe_load(section.split("```yaml", 1)[1].split("```", 1)[0])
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
                {"entity_id": "script.oep_tariff_test", "slots": slots}
            )
            assert reply == {
                "currency": "EUR",
                "prices": [
                    {**slots[0], "import": 0.18, "export": 0.08},
                    {**slots[1], "import": 0.27, "export": 0.08},
                ],
            }
        finally:
            dt_util.set_default_time_zone(timezone)
            await hass.async_stop(force=True)

    asyncio.run(scenario())
