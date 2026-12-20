"""Verify custom solar providers through Energy selection and the forecast bridge."""

import asyncio
import json
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

pytest.importorskip("homeassistant", reason="HA adapter contracts run in the pinned HA container")

from homeassistant.config_entries import ConfigEntryState
from homeassistant.util import dt as dt_util

from custom_components.open_energy_planner.solar_adapters import solar_configuration_suggestion
from custom_components.open_energy_planner.solar_forecasts import SolarForecastBridge
from open_energy_planner.solar.ha_forecasts import parse_ha_predictions

NOW = datetime(2026, 6, 20, 10, tzinfo=UTC)
PRIVATE = "synthetic-private-value"


class Cache:
    """Provide the HA listener contract around a synthetic upstream cache."""

    def __init__(self, data=None, **provider_fields):
        """Start with a successful loaded cache and its provider-specific fields."""
        self.data = data
        self.listeners = []
        self.last_update_success = True
        self.__dict__.update(provider_fields)

    def async_add_listener(self, listener):
        """Retain the callback until the bridge removes its subscription."""
        self.listeners.append(listener)
        return lambda: self.listeners.remove(listener)

    def notify(self):
        """Tell observers about a cache event without implying a successful fetch."""
        for listener in self.listeners:
            listener()


def custom_entry(entry_id, domain, version, **fields):
    """Build the public HA entry attributes read by the two adapters."""
    return SimpleNamespace(
        entry_id=entry_id,
        domain=domain,
        version=version,
        state=ConfigEntryState.LOADED,
        modified_at=NOW - timedelta(days=1),
        data={"latitude": 51.123456, "longitude": 5.987654},
        **fields,
    )


def solcast_sites():
    """Create three rooftop sites, including a site excluded from the Energy total."""
    return [
        {
            "resource_id": "site-east",
            "name": PRIVATE,
            "api_key": PRIVATE,
            "capacity_dc": 3.2,
            "capacity": 2.4,
            "azimuth": -91.5,
            "tilt": 22.25,
        },
        {"resource_id": "site-west", "capacity_dc": 4.5, "azimuth": 95, "tilt": 15},
        {"resource_id": "site-excluded", "capacity": 9, "azimuth": None},
    ]


def solcast_entry():
    """Expose native half-hour kW for both included sites and a gap in one site."""
    half_hour = timedelta(minutes=30)
    forecast = {
        "site-east": [
            {"period_start": NOW - timedelta(days=10), "pv_estimate": 3},
            {"period_start": NOW, "pv_estimate": 2},
            {"period_start": NOW + half_hour, "pv_estimate": 4},
            {"period_start": NOW + half_hour * 2, "pv_estimate": 0},
        ],
        "site-west": [
            {"period_start": NOW, "pv_estimate": 1.5},
            {"period_start": NOW + half_hour * 2, "pv_estimate": 0},
        ],
    }
    api = SimpleNamespace(
        sites=solcast_sites(),
        options=SimpleNamespace(exclude_sites=["site-excluded"]),
        site_data_forecasts=forecast,
        data_forecasts=[
            {"period_start": NOW - timedelta(days=10), "pv_estimate": 3},
            {"period_start": NOW, "pv_estimate": 3.5},
            {"period_start": NOW + half_hour, "pv_estimate": 4},
            {"period_start": NOW + half_hour * 2, "pv_estimate": 0},
        ],
        use_forecast_confidence="pv_estimate",
        last_updated=NOW - half_hour,
    )
    return custom_entry(
        "solcast", "solcast_solar", 20, runtime_data=SimpleNamespace(coordinator=Cache(solcast=api))
    )


def open_meteo_entry(**overrides):
    """Use ordered fixed arrays, an entry-wide model limit and private options."""
    return custom_entry(
        "open-meteo",
        "open_meteo_solar_forecast",
        1,
        options={
            "modules_power": [3100, 1700],
            "azimuth": [87.5, 253.65],
            "declination": [23.75, 35],
            "inverter_power": 3500,
            "api_key": PRIVATE,
            "base_url": f"https://example.invalid/{PRIVATE}",
            "horizon_filepath": [f"/config/{PRIVATE}"],
            **overrides,
        },
    )


def open_meteo_cache():
    """Provide start-labelled quarter-hour Wh and unused hourly data."""
    provider_zone = timezone(timedelta(hours=5, minutes=45))
    return Cache(
        SimpleNamespace(
            wh_period_15m={
                NOW.astimezone(provider_zone): 175.5,
                (NOW + timedelta(minutes=15)).astimezone(provider_zone): 0,
            },
            wh_period={NOW: 8000},
        ),
        _last_successful_update=NOW - timedelta(minutes=28),
    )


def fixture_hass(*entries, meteo_cache=None):
    """Expose configured entries by ID and the Open-Meteo coordinator by its HA store key."""
    return SimpleNamespace(
        config_entries=SimpleNamespace(
            async_get_entry={entry.entry_id: entry for entry in entries}.get
        ),
        data={"open_meteo_solar_forecast": {"open-meteo": meteo_cache}},
    )


def selection(hass, *entry_ids, meter="sensor.solar"):
    """Read configuration via the explicit HA Energy production-meter link."""
    return solar_configuration_suggestion(
        hass, {"stat_energy_from": meter, "config_entry_solar_forecast": list(entry_ids)}
    )


def test_selected_mixed_metadata_keeps_declared_dc_and_private_data_local():
    """Two linked providers retain exact geometry and project only a shared AC model limit."""
    solcast, meteo = solcast_entry(), open_meteo_entry()
    hass = fixture_hass(solcast, meteo)
    result = selection(hass, solcast.entry_id, meteo.entry_id)
    assert result["issue"] is None
    solcast_projection, meteo_projection = result["providers"]
    assert [
        (panel["capacity_w"], panel["azimuth"], panel["tilt"])
        for panel in solcast_projection["panels"]
    ] == [(3200, 91.5, 22.25), (4500, 265, 15)]
    assert solcast_projection["inverter_limit_w"] is None
    assert [
        (panel["capacity_w"], panel["azimuth"], panel["tilt"])
        for panel in meteo_projection["panels"]
    ] == [(3100, 87.5, 23.75), (1700, 253.65, 35)]
    assert meteo_projection["inverter_limit_w"] == 3500
    encoded = json.dumps(result)
    for private_value in (PRIVATE, "site-east", "site-west", "51.123456", "5.987654"):
        assert private_value not in encoded
    assert selection(hass)["issue"] == "solar_configuration_not_available"
    solcast.runtime_data.coordinator.solcast.sites.reverse()
    assert selection(hass, solcast.entry_id, meteo.entry_id) == result


@pytest.mark.parametrize(
    ("overrides", "expected_limit", "expected_issue"),
    [
        ({"array_inverter_power": [2900, 1400]}, None, None),
        ({"array_inverter_power": [2000, 0]}, None, None),
        (
            {
                "modules_power": 4200,
                "azimuth": 193,
                "declination": 25,
                "array_inverter_power": 2500,
            },
            2500,
            None,
        ),
        ({"declination": [30, 40, 50]}, None, "solar_configuration_incomplete"),
        ({"tracking": ["none", "dual"]}, None, "solar_configuration_incomplete"),
        ({"modules_power": [2300, None]}, None, "solar_configuration_incomplete"),
        ({"modules_power": 2300}, None, "solar_configuration_incomplete"),
        ({"array_inverter_power": [-2000, 0]}, None, "solar_configuration_incomplete"),
    ],
)
def test_open_meteo_fixed_geometry_requires_complete_declared_array_values(
    overrides, expected_limit, expected_issue
):
    """Independent model limits never imply shared wiring and ambiguous geometry is unavailable."""
    meteo = open_meteo_entry(**overrides)
    result = selection(fixture_hass(meteo), meteo.entry_id)
    assert result["issue"] == expected_issue
    if expected_issue:
        assert result["providers"] == []
    else:
        assert result["providers"][0]["inverter_limit_w"] == expected_limit


@pytest.mark.parametrize("defect", ["missing_dc", "duplicate_id", "unloaded", "schema"])
def test_missing_solcast_evidence_does_not_import_partial_meter(defect):
    """An incomplete selected Solcast rooftop blocks only the production group using it."""
    solcast, meteo = solcast_entry(), open_meteo_entry()
    sites = solcast.runtime_data.coordinator.solcast.sites
    if defect == "missing_dc":
        sites[0].pop("capacity_dc")
    elif defect == "duplicate_id":
        sites[1]["resource_id"] = "site-east"
    elif defect == "unloaded":
        solcast.state = ConfigEntryState.NOT_LOADED
    else:
        solcast.version = 99
    hass = fixture_hass(solcast, meteo)
    result = selection(hass, solcast.entry_id, meteo.entry_id)
    assert result["issue"] == "solar_configuration_incomplete"
    assert result["providers"] == []
    assert selection(hass, meteo.entry_id, meter="sensor.other")["issue"] is None


def test_mixed_forecasts_preserve_native_energy_and_observe_real_refresh(monkeypatch):
    """A mixed meter preserves native labelled intervals, missing sites and honest refresh times."""
    monkeypatch.setattr(dt_util, "utcnow", lambda: NOW)
    solcast, meteo = solcast_entry(), open_meteo_entry()
    meteo_cache = open_meteo_cache()
    solcast_cache = solcast.runtime_data.coordinator
    hass = fixture_hass(solcast, meteo, meteo_cache=meteo_cache)
    selected = [selection(hass, solcast.entry_id, meteo.entry_id)]
    bridge = SolarForecastBridge(hass)

    async def scenario():
        """Read retained estimates, observe real refresh markers and verify unsubscribe."""
        first = await bridge.capture(selected, NOW)
        parsed = parse_ha_predictions(first, selected, NOW)["sensor.solar"]
        assert [forecast.configuration.adapter for forecast in parsed] == [
            "solcast_solar",
            "open_meteo_solar_forecast",
        ]
        solcast_forecast, meteo_forecast = first["groups"][0]["providers"]
        assert solcast_forecast["steps"] == [
            {"start": "2026-06-20T10:00:00+00:00", "duration_h": 0.5, "kwh": 1.75},
            {"start": "2026-06-20T11:00:00+00:00", "duration_h": 0.5, "kwh": 0},
        ]
        assert meteo_forecast["steps"] == [
            {"start": "2026-06-20T10:00:00+00:00", "duration_h": 0.25, "kwh": 0.1755},
            {"start": "2026-06-20T10:15:00+00:00", "duration_h": 0.25, "kwh": 0},
        ]
        assert solcast_forecast["provider_refreshed_at"] is None
        assert meteo_forecast["provider_refreshed_at"] is None
        meteo_cache.notify()
        solcast_cache.notify()
        assert await bridge.capture(selected, NOW) == first

        solcast_cache.solcast.last_updated = NOW - timedelta(minutes=6)
        meteo_cache._last_successful_update = NOW - timedelta(minutes=3)
        assert await bridge.capture(selected, NOW) == first
        solcast_cache.notify()
        meteo_cache.notify()
        refreshed = (await bridge.capture(selected, NOW))["groups"][0]["providers"]
        assert [forecast["provider_refreshed_at"] for forecast in refreshed] == [
            "2026-06-20T09:54:00+00:00",
            "2026-06-20T09:57:00+00:00",
        ]
        assert all(forecast["provider_issued_at"] is None for forecast in refreshed)
        assert PRIVATE not in json.dumps(refreshed)

        meteo_cache._last_successful_update = NOW + timedelta(minutes=3)
        meteo_cache.notify()
        observed = (await bridge.capture(selected, NOW))["groups"][0]["providers"]
        assert observed[1]["provider_refreshed_at"] is None
        bridge.close()
        assert not solcast_cache.listeners and not meteo_cache.listeners

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "defect", ["unlimited", "partial_ac", "naive_time", "missing_cache", "failed"]
)
def test_unusable_open_meteo_forecast_keeps_other_meter_available(defect):
    """Incomplete forecast evidence blocks the mixed meter without hiding an independent meter."""
    solcast, meteo = solcast_entry(), open_meteo_entry()
    cache = open_meteo_cache()
    if defect == "unlimited":
        meteo.options["inverter_power"] = 0
    elif defect == "partial_ac":
        meteo.options["array_inverter_power"] = [2500, 0]
    elif defect == "naive_time":
        cache.data.wh_period_15m = {NOW.replace(tzinfo=None): 100}
    elif defect == "missing_cache":
        cache = None
    else:
        cache.last_update_success = False
    # Keep one Energy association per entry. Use a second Solcast install for the independent meter.
    other = solcast_entry()
    other.entry_id = "independent-solcast"
    hass = fixture_hass(solcast, meteo, other, meteo_cache=cache)
    bridge = SolarForecastBridge(hass)
    mixed = selection(hass, solcast.entry_id, meteo.entry_id, meter="sensor.mixed")
    independent = selection(hass, other.entry_id, meter="sensor.independent")
    assert mixed["issue"] is None
    result = asyncio.run(bridge.capture([mixed, independent], NOW))
    assert [group["entity_id"] for group in result["groups"]] == ["sensor.independent"]
    bridge.close()
