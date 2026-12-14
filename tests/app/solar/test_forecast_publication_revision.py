"""Track accepted Home Assistant panel geometry through live Solar forecast publication."""

import asyncio

from open_energy_planner.live_inputs import LiveInputs
from open_energy_planner.solar import api as solar_api
from open_energy_planner.solar.forecast_build import ForecastInputs
from open_energy_planner.solar.runtime import SolarRuntime
from open_energy_planner.solar.wire import configuration_document
from tests.app.forecast.support.http import configure_forecasts, running_forecasts
from tests.app.solar.support import fixture_weather, plant


async def _follow_provider(session, url, tilt):
    """Update genuine Energy catalogue geometry and read the accepted wire configuration."""
    async with session.get(url + "/v1/setup") as response:
        assert response.status == 200
        metadata = (await response.json())["catalogue"]["data"]
    panel = {
        "panel_id": "roof",
        "name": "Roof plane",
        "capacity_w": 1000,
        "azimuth": 160,
        "tilt": tilt,
    }
    provider = {"adapter": "forecast_solar", "entry_id": "test-provider", "panels": [panel]}
    metadata["suggestions"]["solar_configurations"] = [
        {"entity_id": "sensor.pv0", "providers": [provider], "issue": None}
    ]
    async with session.post(url + "/v1/ha/catalogue", json=metadata) as response:
        assert response.status == 200, await response.text()
    async with session.get(url + "/v1/solar") as response:
        assert response.status == 200
        configuration = (await response.json())["configuration"]
    source = configuration["sources"][0]
    assert source["panels"] == [panel]
    assert source["ha_imports"][0]["panels"] == [panel]
    assert source["ha_imports"][0]["entry_id"] == "test-provider"
    return configuration["version"]


async def _wait_for_forecast(session, url, accepted_version):
    """Read the real endpoint until it publishes a forecast for the replacement geometry."""
    async with asyncio.timeout(15):
        while True:
            async with session.get(url + "/v1/solar?series=1") as response:
                assert response.status == 200
                data = await response.json()
            forecast = data["forecast"]
            if forecast is not None:
                assert forecast["configuration_version"] == accepted_version
                assert data["configuration"]["version"] == accepted_version
                return forecast
            await asyncio.sleep(0.01)


def test_provider_geometry_replacement_retires_captured_forecast_revision(tmp_path, monkeypatch):
    """A captured worker may finish, but only the accepted replacement revision reaches the live API."""
    original_worker = solar_api.worker
    original_install = SolarRuntime.install
    original_refresh = LiveInputs.refresh_async
    publications = []
    worker_tasks = set()
    background_refreshes = []

    async def scenario():
        captured, release = asyncio.Event(), asyncio.Event()
        captured_versions = []

        async def hold_original_geometry(runtime, job):
            """Pause the first linked configuration and run the actual captured worker afterwards."""
            assert isinstance(job, ForecastInputs)
            worker_tasks.add(asyncio.current_task())
            configuration = job.configuration
            source = configuration.sources[0]
            if source.ha_imports and source.panels[0].tilt == 25:
                captured_versions.append(configuration.version)
                captured.set()
                await release.wait()
                assert job[1] is configuration
                return await original_worker(runtime, tuple(job))
            return await original_worker(runtime, job)

        def observe_install(runtime, result, now):
            """Record the real installation outcome for every computed forecast."""
            installed = original_install(runtime, result, now)
            if result[1] is not None:
                publications.append((result[1].configuration_version, installed))
            return installed

        async def observe_refresh(live, **kwargs):
            """Record the cancellation policy for the real Solar background task."""
            if asyncio.current_task() in worker_tasks:
                background_refreshes.append(kwargs.get("commit_on_cancel", True))
            await original_refresh(live, **kwargs)

        monkeypatch.setattr(LiveInputs, "refresh_async", observe_refresh)
        monkeypatch.setattr(solar_api, "worker", hold_original_geometry)
        monkeypatch.setattr(SolarRuntime, "install", observe_install)
        monkeypatch.setattr(solar_api, "SOLAR_WORKER_POLL_SECONDS", 0.01)
        async with running_forecasts(tmp_path, weather_factory=fixture_weather) as (session, url):
            initial = configuration_document(plant())
            initial.pop("version")
            await configure_forecasts(session, url, solar_definition=initial)
            try:
                original = await _follow_provider(session, url, 25)
                await asyncio.wait_for(captured.wait(), 15)
                assert captured_versions == [original]
                replacement = await _follow_provider(session, url, 65)
                assert replacement != original
                release.set()
                forecast = await _wait_for_forecast(session, url, replacement)
                assert background_refreshes and not any(background_refreshes)
                assert forecast["model"] == "pvwatts-v2"
                assert len(forecast["energies"]) == 192
                assert [
                    (version, installed)
                    for version, installed in publications
                    if version in (original, replacement)
                ] == [
                    (original, False),
                    (replacement, True),
                ]
            finally:
                release.set()

    asyncio.run(scenario())
