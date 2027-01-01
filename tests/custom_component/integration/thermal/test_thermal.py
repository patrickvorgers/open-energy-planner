"""Independent HA thermal evidence, permission and helper-free intent contracts."""

import asyncio
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

import pytest

pytest.importorskip("homeassistant", reason="Thermal HA tests run in the pinned HA container")

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from custom_components.open_energy_planner.ev_controls import EVTarget
from custom_components.open_energy_planner.protocol import validate_thermal_context
from custom_components.open_energy_planner.thermal import (
    buffer_command,
    capture,
    command,
    next_thermal_boundary,
    reading,
    receive,
)
from custom_components.open_energy_planner.thermal_controls import (
    RoomHeatRequested,
    RoomPreheatTarget,
    ThermalEnabled,
    ThermalHeating,
    ThermalMinimum,
    ThermalOperatingMode,
    ThermalSensor,
)
from tests.custom_component.support.ev import available_ev


def device(now):
    """Specify one independently configured thermal device and current interval."""
    return {
        "id": "tank",
        "energy_entity": "sensor.boiler_energy",
        "temperature_entity": "sensor.boiler_temperature",
        "power_entity": "sensor.boiler_power",
        "minimum_c": 50,
        "maximum_c": 65,
        "heater_w": 2000,
        "enabled": True,
        "name": "Boiler",
        "actual": None,
        "issue": None,
        "planned": [
            {
                "start": now.isoformat(),
                "end": (now + timedelta(minutes=15)).isoformat(),
                "power_w": 2000,
                "end_c": 55,
                "shortfall_kwh": 0.2,
            }
        ],
    }


def coordinator(hass, row):
    """Provide only the accepted schedule interface consumed by the thin HA projection."""
    target = SimpleNamespace(device_id="tank", kind="thermal", power_w=2000)
    schedule = SimpleNamespace(
        document={"thermal_context": {"revision": "a" * 64, "devices": [deepcopy(row)]}},
        project=lambda _now: SimpleNamespace(command=SimpleNamespace(devices=[target])),
        plan=None,
    )
    return SimpleNamespace(
        hass=hass,
        entry=SimpleNamespace(entry_id="entry", data={"url": "http://app"}),
        thermal={"configuration_version": "b" * 64, "revision": "a" * 64, "devices": [row]},
        consumer_forecasts={"options": [{"entity_id": row["energy_entity"]}]},
        schedule=schedule,
        closed=False,
        client=SimpleNamespace(request=AsyncMock()),
        sync=AsyncMock(),
    )


def report(hass, temperature=40, unit="°C", power=2, power_unit="kW"):
    """Publish actual HA states with current report timestamps and explicit physical metadata."""
    hass.states.async_set(
        "sensor.boiler_temperature",
        temperature,
        {"device_class": "temperature", "unit_of_measurement": unit},
    )
    hass.states.async_set(
        "sensor.boiler_power", power, {"device_class": "power", "unit_of_measurement": power_unit}
    )


def test_climate_and_mode_share_normal_ha_virtual_control(tmp_path):
    """Use HA climate state and a native select to report context without executing heating."""

    async def scenario():
        """Capture a live target and send only a documented observed mode to the application."""
        hass = HomeAssistant(str(tmp_path))
        try:
            hass.states.async_set(
                "climate.hall", "heat", {"current_temperature": 19, "temperature": 21}
            )
            now = dt_util.utcnow()
            data = coordinator(hass, device(now))
            meter = "sensor.heat_pump"
            projection = receive(
                {
                    **data.thermal,
                    "applications": [
                        {"id": "room", "kind": "space_heating", "climate_entity": "climate.hall"}
                    ],
                    "shared_sources": {
                        meter: {
                            "meter": meter,
                            "name": "Heat pump",
                            "options": [
                                {"id": "room", "name": "Living room"},
                                {"id": "tank", "name": "Hot water"},
                            ],
                        }
                    },
                }
            )
            data.thermal = projection
            readings = capture(data, projection, now)["climate"]
            assert [(row["temperature_c"], row["target_c"]) for row in readings] == [(19, 21)]
            mode = ThermalOperatingMode(data, projection["shared_sources"][0], "operating_mode")
            assert mode.options == ["Unknown", "Living room", "Hot water"]
            assert mode.current_option == "Unknown"
            projection["shared_sources"][0]["mode"] = {
                "application_id": "tank",
                "observed_at": (now - timedelta(minutes=6)).isoformat(),
            }
            assert mode.current_option == "Unknown"
            await mode.async_select_option("Hot water")
            projection["shared_sources"][0]["mode"]["observed_at"] = now.isoformat()
            assert mode.current_option == "Hot water"
            await mode.async_select_option("Hot water")
            mode_report = call(
                "POST", "/v1/thermal/mode", {"meter": meter, "application_id": "tank"}
            )
            assert data.client.request.await_args_list == [mode_report, mode_report]
            assert data.sync.await_count == 2

            projection["shared_sources"][0]["options"] = {
                "room": "Unknown",
                "tank": "Unknown (room)",
                "pool": "Unknown (room) 2",
            }
            assert mode.options == [
                "Unknown",
                "Unknown (room) 3",
                "Unknown (room)",
                "Unknown (room) 2",
            ]
            await mode.async_select_option("Unknown (room) 3")
            data.client.request.assert_awaited_with(
                "POST", "/v1/thermal/mode", {"meter": meter, "application_id": "room"}
            )
        finally:
            await hass.async_stop()

    asyncio.run(scenario())


def test_room_virtual_targets_stop_on_thermostat_override_or_shared_source(tmp_path):
    """A valid room plan issues bounded virtual intent and releases it on changed physical evidence."""

    def verify_execution_boundary(thermal_context, power):
        """Check valid dispatch, early and partial execution, and oversized physical quantities."""
        step = SimpleNamespace(start=dt_util.utcnow(), command=SimpleNamespace(devices=[power]))
        validate_thermal_context(thermal_context, [step])
        step.start -= timedelta(minutes=1)
        with pytest.raises(ValueError, match="precedes its dispatch boundary"):
            validate_thermal_context(thermal_context, [step])
        step.start += timedelta(minutes=1)
        power.power_w = 500
        with pytest.raises(ValueError, match="differs from fixed heater power"):
            validate_thermal_context(thermal_context, [step])
        power.power_w = 1000
        thermal_context["devices"][0]["heater_w"] = 10**400
        with pytest.raises(ValueError, match="Invalid space heating execution quantity"):
            validate_thermal_context(thermal_context, [step])
        thermal_context["devices"][0]["heater_w"] = 1000

    async def scenario():
        """Distinguish valid off intervals from missing or revoked authority."""
        hass = HomeAssistant(str(tmp_path))
        try:
            identity = "00000000-0000-4000-8000-000000000500"
            meter = "sensor.room_airco"
            app = {
                "id": identity,
                "climate_entity": "climate.hall",
                "name": "Living room",
                "energy_entity": meter,
                "maximum_preheat_c": 0.6,
            }
            data = coordinator(hass, device(dt_util.utcnow()))
            data.thermal["climate_bindings"] = [app]
            data.consumer_forecasts["options"] = [{"entity_id": meter}]
            context = {
                **{key: value for key, value in app.items() if key != "name"},
                "kind": "space_heating",
                "target_c": 20,
                "heater_w": 1000,
                "ready_at": dt_util.utcnow().isoformat(),
            }
            data.schedule.document["thermal_context"]["devices"] = [context]
            power = SimpleNamespace(kind="thermal", device_id=identity, power_w=1000)
            verify_execution_boundary(data.schedule.document["thermal_context"], power)
            data.schedule.project = lambda _now: SimpleNamespace(
                command=SimpleNamespace(devices=[power])
            )
            target = RoomPreheatTarget(data, app, "preheat_target")
            enabled = RoomHeatRequested(data, app, "room_heat_requested")
            assert target.icon == "mdi:home-thermometer-outline"
            assert enabled.icon == "mdi:help-circle-outline"

            def verify_room_withdrawal():
                """Separate a valid off interval from missing thermostat and meter authority."""
                power.power_w = 0
                assert target.native_value is None
                assert enabled.available and enabled.is_on is False
                assert enabled.icon == "mdi:radiator-off"
                hass.states.async_set(
                    "climate.hall", "heat", {"current_temperature": 19.9, "temperature": 20}
                )
                assert target.native_value is None
                assert not enabled.available
                hass.states.async_set(
                    "climate.hall", "heat", {"current_temperature": 20.1, "temperature": 20}
                )
                power.power_w = 1000
                data.consumer_forecasts["options"].append({})
                assert not enabled.available
                data.consumer_forecasts["options"].pop()
                assert enabled.available and enabled.is_on
                data.thermal["shared_sources"] = [{"meter": meter}]
                assert target.native_value is None
                assert not enabled.available
                data.thermal["shared_sources"] = []
                hass.states.async_set(
                    "climate.hall", "heat", {"current_temperature": 20.1, "temperature": 21}
                )
                assert target.native_value is None
                assert not enabled.available
                assert enabled.is_on is None
                assert enabled.icon == "mdi:help-circle-outline"

            hass.states.async_set(
                "climate.hall", "heat", {"current_temperature": 20.1, "temperature": 20}
            )
            assert target.native_value == 20.6
            assert enabled.available and enabled.is_on
            assert enabled.icon == "mdi:radiator"
            for invalid_power in (500, True):
                power.power_w = invalid_power
                assert target.native_value is None
                assert not enabled.available
            power.power_w = 1000
            later = dt_util.utcnow() + timedelta(minutes=6)
            current_project = data.schedule.project
            with patch(
                "custom_components.open_energy_planner.thermal.dt_util.utcnow", return_value=later
            ):
                assert target.native_value == 20.6
                data.schedule.project = lambda _now: SimpleNamespace(command=None)
                assert target.native_value is None
            data.schedule.project = current_project
            verify_room_withdrawal()
        finally:
            await hass.async_stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("temperature,unit", [(40, "°C"), (104, "°F")])
def test_temperature_units_and_freshness_use_ha_report_time(tmp_path, temperature, unit):
    """Convert valid reports and reject future, unavailable or misclassified sensors."""

    async def scenario():
        """Exercise real HA State objects without replacing their timestamps with model time."""
        hass = HomeAssistant(str(tmp_path))
        try:
            report(hass, temperature, unit)
            now = dt_util.utcnow()
            older_power_report = now.replace(microsecond=0) - timedelta(minutes=5)
            hass.states.async_set(
                "sensor.boiler_power",
                2,
                {"device_class": "power", "unit_of_measurement": "kW"},
                timestamp=older_power_report.timestamp(),
            )
            row = device(now)
            measured = reading(hass, row, now)
            assert measured["temperature_c"] == pytest.approx(40)
            assert measured["power_w"] == 2000
            assert measured["observed_at"] == older_power_report.isoformat()
            assert reading(hass, row, now + timedelta(hours=8))["temperature_c"] == pytest.approx(
                40
            )
            assert reading(hass, row, now - timedelta(seconds=1)) is None
            hass.states.async_set(
                "sensor.boiler_temperature",
                temperature,
                {"device_class": "energy", "unit_of_measurement": unit},
            )
            assert reading(hass, row, dt_util.utcnow()) is None
            report(hass, temperature, unit)
            hass.states.async_set(
                "sensor.boiler_power", 2, {"device_class": "current", "unit_of_measurement": "kW"}
            )
            assert reading(hass, row, dt_util.utcnow()) is None
            hass.states.async_set("sensor.boiler_power", "unavailable")
            capture_time = dt_util.utcnow()
            assert (
                capture(coordinator(hass, row), {"devices": [row]}, capture_time)["readings"] == []
            )
        finally:
            await hass.async_stop()

    asyncio.run(scenario())


def test_water_heater_current_temperature_uses_installation_units(tmp_path):
    """Water heaters report their attribute, not the textual operating state or target temperature."""

    async def scenario():
        """Use a real HA source state with an explicit installation Fahrenheit unit system."""
        hass = HomeAssistant(str(tmp_path))
        try:
            report(hass)
            hass.states.async_set(
                "water_heater.tank", "electric", {"current_temperature": 104, "temperature": 140}
            )
            row = device(dt_util.utcnow())
            row["temperature_entity"] = "water_heater.tank"
            source = SimpleNamespace(
                states=hass.states,
                config=SimpleNamespace(units=SimpleNamespace(temperature_unit="°F")),
            )
            assert reading(source, row, dt_util.utcnow())["temperature_c"] == pytest.approx(40)
            hass.states.async_set("water_heater.tank", "electric", {"current_temperature": True})
            assert reading(source, row, dt_util.utcnow()) is None
            hass.states.async_set("water_heater.tank", "electric", {"temperature": 140})
            assert reading(source, row, dt_util.utcnow()) is None
        finally:
            await hass.async_stop()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("unit", "mode", "attributes", "valid"),
    [
        ("°F", "heat", {"current_temperature": 68, "temperature": 77}, True),
        ("°F", "cool", {"current_temperature": 68, "temperature": 77}, True),
        ("°F", "off", {"current_temperature": 68, "temperature": 77}, False),
        ("K", "heat", {"current_temperature": 20, "temperature": 25}, False),
        ("°C", "heat", {"current_temperature": 20}, False),
        ("°C", "heat", {"current_temperature": True, "temperature": 25}, False),
        ("°C", "heat", {"current_temperature": 20, "temperature": 51}, False),
    ],
)
def test_capture_keeps_complete_climate_measurements_and_original_report(
    tmp_path, unit, mode, attributes, valid
):
    """Convert both setpoints at the source and omit inactive, incomplete or invalid reports."""

    async def scenario():
        """Use actual HA states and vary the source values without requiring a thermostat."""
        hass = HomeAssistant(str(tmp_path))
        try:
            observed = dt_util.utcnow().replace(microsecond=0)
            hass.states.async_set("climate.hall", mode, attributes, timestamp=observed.timestamp())
            source = SimpleNamespace(
                hass=SimpleNamespace(
                    states=hass.states,
                    config=SimpleNamespace(units=SimpleNamespace(temperature_unit=unit)),
                )
            )
            projection = {"climate_bindings": [{"id": "room", "climate_entity": "climate.hall"}]}
            assert capture(source, projection, observed - timedelta(seconds=1))["climate"] == []
            expected = (
                [
                    {
                        "id": "room",
                        "entity_id": "climate.hall",
                        "observed_at": observed.isoformat(),
                        "heat_mode": mode == "heat",
                        "temperature_c": 20,
                        "target_c": 25,
                    }
                ]
                if valid
                else []
            )
            assert (
                capture(source, projection, observed + timedelta(seconds=1))["climate"] == expected
            )
        finally:
            await hass.async_stop()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "failure",
    [
        "revision",
        "binding",
        "ownership",
        "malformed_ownership",
        "missing_plan",
        "temperature",
        "power",
        "paused",
        "disabled",
        "closed",
        "target",
    ],
)
def test_permission_withdrawal_is_local_and_independent(tmp_path, failure):
    """Each missing authority or physical safety input independently withdraws a previously valid request."""

    async def scenario():
        """Prove the positive permission before changing exactly one prerequisite."""
        hass = HomeAssistant(str(tmp_path))
        try:
            report(hass)
            now = dt_util.utcnow()
            row = device(now)
            peer = coordinator(hass, row)
            assert command(peer, "tank") is True
            if failure == "revision":
                peer.schedule.document["thermal_context"]["revision"] = "c" * 64
            elif failure == "binding":
                peer.schedule.document["thermal_context"]["devices"][0]["temperature_entity"] = (
                    "sensor.other"
                )
            elif failure == "ownership":
                peer.consumer_forecasts["options"] = []
            elif failure == "malformed_ownership":
                peer.consumer_forecasts["options"].append({})
            elif failure == "missing_plan":
                peer.schedule.document = None
            elif failure == "temperature":
                report(hass, 65)
            elif failure == "power":
                hass.states.async_remove("sensor.boiler_power")
            elif failure == "paused":
                peer.schedule.project = lambda _now: SimpleNamespace(command=None)
            elif failure == "disabled":
                row["enabled"] = False
            elif failure == "closed":
                peer.closed = True
            else:
                peer.schedule.project = lambda _now: SimpleNamespace(
                    command=SimpleNamespace(
                        devices=[SimpleNamespace(device_id="tank", kind="thermal", power_w=1000)]
                    )
                )
            assert command(peer, "tank") is None
            assert ThermalHeating(peer, row, "requested_heating").is_on is False
            assert ThermalSensor(peer, row, "planned_power").native_value is None
        finally:
            await hass.async_stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("duration_hours", [0.5, 0.75])
def test_clipped_consumer_forecast_retains_heater_ownership(tmp_path, duration_hours):
    """Clipped coarse horizon blocks retain Energy membership and a guarded heating request."""
    from custom_components.open_energy_planner.consumer_sensors import validate

    async def scenario():
        """Accept the actual consumer projection before evaluating the independent local heater guard."""
        hass = HomeAssistant(str(tmp_path))
        try:
            report(hass, power=0)
            now = dt_util.utcnow()
            row = device(now)
            peer = coordinator(hass, row)
            peer.consumer_forecasts = validate(
                {
                    "selected": [{"entity_id": row["energy_entity"], "weather_sensitive": False}],
                    "options": [{"entity_id": row["energy_entity"], "name": "Boiler"}],
                    "result": {
                        "status": "history_or_weather_not_ready",
                        "devices": [
                            {
                                "entity_id": row["energy_entity"],
                                "status": "shadow_waiting_for_decision_evidence",
                                "forecast": {
                                    "model": "weekday_baseline",
                                    "unit": "kWh",
                                    "issued_at": now.isoformat(),
                                    "steps": [
                                        {
                                            "start": now.isoformat(),
                                            "duration_h": duration_hours,
                                            "kwh": 0.125,
                                        }
                                    ],
                                },
                            }
                        ],
                    },
                }
            )
            assert command(peer, "tank") is True
            assert ThermalHeating(peer, row, "requested_heating").is_on is True
            assert ThermalSensor(peer, row, "planned_power").native_value == 2000
        finally:
            await hass.async_stop()

    asyncio.run(scenario())


def test_native_controls_forward_intent_without_optimistic_or_physical_writes(tmp_path):
    """Native controls retain committed app values and separate measured heat from requested heat."""

    async def scenario():
        """Record authenticated app requests and verify that source states never change."""
        hass = HomeAssistant(str(tmp_path))
        try:
            report(hass, power=0.01)
            now = dt_util.utcnow()
            row = device(now)
            peer = coordinator(hass, row)
            minimum = ThermalMinimum(peer, row, "minimum_c")
            enabled = ThermalEnabled(peer, row, "enabled")
            requested = ThermalHeating(peer, row, "requested_heating")
            measured = ThermalHeating(peer, row, "measured_heating")
            assert requested.is_on is True
            assert measured.is_on is False
            assert minimum.icon == "mdi:water-thermometer"
            assert enabled.icon == "mdi:heat-pump-outline"
            assert requested.icon == "mdi:radiator"
            assert measured.icon == "mdi:radiator-off"
            temperature = ThermalSensor(peer, row, "temperature")
            assert temperature.icon == "mdi:water-thermometer"
            assert temperature.native_value == 40
            predicted = ThermalSensor(peer, row, "predicted_temperature")
            assert predicted.native_value == 55
            assert predicted.icon == "mdi:chart-timeline-variant"
            assert ThermalSensor(peer, row, "planned_power").icon == "mdi:heat-pump"
            assert ThermalSensor(peer, row, "comfort_shortfall").icon == "mdi:alert-circle-outline"
            hass.states.async_remove("sensor.boiler_power")
            assert ThermalHeating(peer, row, "measured_heating").is_on is None
            assert ThermalHeating(peer, row, "measured_heating").icon == "mdi:help-circle-outline"
            report(hass, power=2)
            assert ThermalHeating(peer, row, "measured_heating").icon == "mdi:fire"
            report(hass, power=0.01)
            await minimum.async_set_native_value(52.5)
            peer.client.request.assert_awaited_with(
                "POST",
                "/v1/thermal/intent",
                {"device_id": "tank", "field": "minimum_c", "value": 52.5},
            )
            assert minimum.native_value == 50
            await enabled.async_turn_off()
            peer.client.request.assert_awaited_with(
                "POST",
                "/v1/thermal/intent",
                {"device_id": "tank", "field": "enabled", "value": False},
            )
            assert enabled.is_on is True
            assert hass.states.get("sensor.boiler_power").state == "0.01"
            peer.client.request.side_effect = ValueError("rejected")
            with pytest.raises(HomeAssistantError):
                await enabled.async_turn_on()
            assert enabled.is_on is True
            with patch(
                "custom_components.open_energy_planner.thermal.dt_util.utcnow",
                return_value=now + timedelta(seconds=301),
            ):
                assert ThermalHeating(peer, row, "requested_heating").is_on is True
        finally:
            await hass.async_stop()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "field,value",
    [
        ("heater_w", float("nan")),
        ("enabled", 1),
        ("power_entity", "switch.heater"),
        ("maximum_c", 30),
    ],
)
def test_projection_rejects_invalid_physical_configuration(field, value):
    """Invalid peer metadata cannot create controllable virtual devices."""
    now = dt_util.utcnow()
    document = coordinator(None, device(now)).thermal
    assert receive(document) == document
    document["devices"][0][field] = value
    with pytest.raises(ValueError):
        receive(document)


@pytest.mark.parametrize("source", [None, "sensor.room_heat", 42])
def test_room_projection_rejects_malformed_source(source):
    """A malformed source cannot escape projection validation or publish a room command."""
    document = coordinator(None, device(dt_util.utcnow())).thermal
    document["applications"] = [
        {
            "id": "room",
            "kind": "space_heating",
            "climate_entity": "climate.hall",
            "sources": [source],
        }
    ]
    with pytest.raises(TypeError, match="Invalid room heat sources"):
        receive(document)


def _sql_thermal_document(engine):
    """Build the real retained Thermal configuration and its matching measured projection."""
    from open_energy_planner.appliances.cycles.service import ApplianceService
    from open_energy_planner.appliances.ev.service import EVService
    from open_energy_planner.appliances.forecasting import ConsumerForecasts
    from open_energy_planner.appliances.thermal.service import ThermalService
    from open_energy_planner.storage.adapters.documents import SqlDocuments
    from open_energy_planner.storage.adapters.lifecycle.schema import SCHEMA

    SCHEMA.create_all(engine)
    now = dt_util.utcnow()
    identity = "00000000-0000-4000-8000-000000000010"
    metadata = {
        "entities": [
            {
                "entity_id": "sensor.boiler_energy",
                "device_class": "energy",
                "unit": "kWh",
                "device_name": "Boiler",
            },
            {
                "entity_id": "sensor.boiler_temperature",
                "device_class": "temperature",
                "unit": "°C",
            },
            {"entity_id": "sensor.boiler_power", "device_class": "power", "unit": "W"},
        ],
        "suggestions": {"consumers": [{"entity_id": "sensor.boiler_energy", "upstream": None}]},
    }
    configured = {
        key: value
        for key, value in device(now).items()
        if key not in {"name", "actual", "issue", "planned"}
    }
    configured.update(
        id=identity,
        volume_litres=200,
        ambient_c=20,
        loss_w_per_c=1,
        draw_profile_kwh=[0.2] * 24,
    )
    documents = SqlDocuments(engine, "planning")
    consumers = ConsumerForecasts(SqlDocuments(engine, "demand"))
    consumers.sync(metadata)
    appliances = ApplianceService(documents, consumers)
    vehicles = EVService(documents, consumers, appliances)
    app = ThermalService(documents, consumers, appliances, vehicles)
    app.configure({"stores": [configured]}, metadata)
    app.receive(
        {
            "configuration_version": app.configuration_version,
            "at": now.isoformat(),
            "readings": [
                {
                    "id": identity,
                    "temperature_c": 55,
                    "power_w": 0,
                    "observed_at": now.isoformat(),
                }
            ],
        },
        now,
    )
    document = app.document(now, metadata)
    return document


def _verify_projection_rejects_invalid_fields(document):
    """Keep foreign identity, missing fields and invalid physical quantities fail-closed."""
    for mutation in ("unknown", "actual_id", "profile", "summary", "ambient", "incomplete"):
        corrupted = deepcopy(document)
        target = corrupted["devices"][0]
        if mutation == "unknown":
            target["unexpected"] = True
        elif mutation == "actual_id":
            target["actual"]["id"] = "other"
        elif mutation == "profile":
            target["draw_profile_kwh"][0] = float("nan")
        elif mutation == "summary":
            target["ending_stock_shortfall_kwh"] = float("inf")
        elif mutation == "ambient":
            target.update(ambient_c=55, maximum_c=50)
        else:
            del target["volume_litres"]
        with pytest.raises(ValueError):
            receive(corrupted)


def test_real_service_projection_normalizes_full_settings_and_actual_identity():
    """The actual SQL-backed app document crosses the HA boundary without weakening field validation."""
    from sqlalchemy import create_engine

    engine = create_engine("sqlite://")
    try:
        document = _sql_thermal_document(engine)
        row = document["devices"][0]
        row.update(ending_target_c=55, ending_stock_shortfall_kwh=0.1, comfort_shortfall_kwh=None)
        assert row["actual"]["id"] == row["id"]
        accepted = receive(document)["devices"][0]
        assert accepted["actual"]["temperature_c"] == 55
        assert "id" not in accepted["actual"]
        assert "draw_profile_kwh" not in accepted
        assert "ending_target_c" not in accepted
        _verify_projection_rejects_invalid_fields(document)
    finally:
        engine.dispose()


def test_coordinator_outage_and_local_unavailability_emit_guarded_stop_without_revoking_other_targets(
    tmp_path,
):
    """Unchanged valid states preserve permission during HTTP loss. Unavailable local input stops only the heater."""
    from aiohttp import ClientError
    from homeassistant.core import callback

    from custom_components.open_energy_planner.coordinator import PlanCoordinator
    from custom_components.open_energy_planner.protocol import Command, DeviceCommand, Projection

    def install_mixed_schedule(hass, peer, now):
        """Admit one heater, battery and vehicle into the same active projection."""
        row = device(now)
        thermal_target = DeviceCommand("tank", "thermal", power_w=2000)
        battery_target = DeviceCommand("battery", "battery", power_w=-500)
        vehicle_target = DeviceCommand(
            "wallbox", "ev", power_w=7000, vehicle_id="car", session_id="connected-session"
        )
        accepted = Projection(
            "active", Command("inactive", (thermal_target, battery_target, vehicle_target))
        )
        peer.schedule = SimpleNamespace(
            document={"thermal_context": {"revision": "a" * 64, "devices": [deepcopy(row)]}},
            resume_after=now,
            project=lambda _now: accepted,
            next_boundary=lambda _now: None,
            next_refresh_boundary=lambda _now: None,
            plan=SimpleNamespace(plan_id="accepted-plan"),
        )
        available_ev(peer, now)
        peer.schedule.document["ev_context"] = {"revision": "ev-revision"}
        peer.thermal = coordinator(hass, row).thermal
        peer.consumer_forecasts = {"options": [{"entity_id": row["energy_entity"]}]}
        return accepted, battery_target, vehicle_target

    async def scenario():
        """Exercise the real coordinator synchronization failure and local refresh/event path."""
        hass = HomeAssistant(str(tmp_path))
        entry = SimpleNamespace(entry_id="thermal-outage", data={"url": "http://app"})
        peer = PlanCoordinator(
            hass,
            entry,
            SimpleNamespace(
                plan_status=AsyncMock(side_effect=ClientError("offline")),
                service_requests=AsyncMock(side_effect=ClientError("offline")),
            ),
        )
        events = []

        @callback
        def observe(event):
            """Capture the actual public command event emitted for HA automations."""
            events.append(event.data)

        remove_listener = hass.bus.async_listen("open_energy_planner_command", observe)
        try:
            report(hass)
            now = dt_util.utcnow()
            accepted, battery_target, vehicle_target = install_mixed_schedule(hass, peer, now)
            peer.refresh(now)
            await hass.async_block_till_done()
            await peer.sync()
            assert peer.issue == "synchronization_failed"
            assert peer.projection.command.devices == accepted.command.devices
            expiry = now + timedelta(seconds=301)
            with patch(
                "custom_components.open_energy_planner.thermal.dt_util.utcnow", return_value=expiry
            ):
                await peer.sync()
                await hass.async_block_till_done()
            assert peer.projection.command.devices == accepted.command.devices
            hass.states.async_set("sensor.boiler_power", "unavailable")
            peer.refresh(dt_util.utcnow())
            await hass.async_block_till_done()
            targets = {target.device_id: target for target in peer.projection.command.devices}
            assert targets["tank"].power_w is None
            assert targets["battery"] == battery_target and targets["wallbox"] == vehicle_target
            assert events[-1]["devices"]["tank"]["power_w"] is None
            assert events[-1]["devices"]["battery"]["power_w"] == -500
            assert events[-1]["devices"]["wallbox"]["power_w"] == 7000
            report(hass)
            peer.refresh(dt_util.utcnow())
            await hass.async_block_till_done()
            assert peer.projection.command.devices == accepted.command.devices
        finally:
            peer.closed = True
            for cancel in (peer.boundary_cancel, peer.thermal_cancel):
                if cancel:
                    cancel()
            remove_listener()
            await hass.async_stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["authentication_failed", "release_mismatch"])
def test_thermal_observation_identity_failure_uses_connection_attention(
    monkeypatch, caplog, failure
):
    """A build mismatch withdraws the plan, while an authentication failure preserves local validity."""
    from homeassistant.helpers import entity_registry as er

    from custom_components.open_energy_planner.client import (
        AuthenticationError,
        ReleaseMismatchError,
    )
    from tests.custom_component.support.chain import running_chain

    async def scenario():
        """Reject the actual observation transfer after a valid thermal snapshot has been received."""
        async with running_chain() as (hass, entry, _url, _root):
            peer = entry.runtime_data
            snapshot, request = peer.client.service_requests, peer.client.request
            projection = coordinator(hass, device(dt_util.utcnow())).thermal
            accepted_plan = peer.schedule.plan
            error = (
                AuthenticationError if failure == "authentication_failed" else ReleaseMismatchError
            )

            async def configured_snapshot():
                """Keep a valid independent plan and configured thermal device in the received snapshot."""
                document = await snapshot()
                document["thermal"] = deepcopy(projection)
                return document

            async def rejected_observation(method, path, *args, **kwargs):
                """Reject only thermal peer identity so the coordinator preserves the error category."""
                if path == "/v1/thermal/observations":
                    raise error("peer identity rejected")
                return await request(method, path, *args, **kwargs)

            monkeypatch.setattr(peer.client, "service_requests", configured_snapshot)
            monkeypatch.setattr(peer.client, "request", rejected_observation)
            log_start = len(caplog.records)
            await peer.sync()
            await hass.async_block_till_done()
            assert peer.issue == failure
            assert peer.thermal["revision"] == projection["revision"]
            if failure == "release_mismatch":
                assert peer.schedule.plan is None
                assert peer.projection.command is None
            else:
                assert peer.schedule.plan == accepted_plan
                assert peer.projection.command is not None
                assert all(target.kind != "thermal" for target in peer.projection.command.devices)
            entity_id = er.async_get(hass).async_get_entity_id(
                "binary_sensor",
                "open_energy_planner",
                entry.entry_id + "_thermal_tank_requested_heating",
            )
            assert entity_id is not None
            assert hass.states.get(entity_id).state == "off"
            peer.refresh(accepted_plan.valid_until + timedelta(seconds=1))
            assert peer.projection.command is None
            assert not any(
                "Invalid thermal projection" in record.getMessage()
                for record in caplog.records[log_start:]
            )

    asyncio.run(scenario())


@pytest.mark.parametrize("field", ["minimum_c", "enabled"])
def test_native_thermal_intent_timeout_preserves_committed_values(tmp_path, field):
    """A timed-out app request becomes a native HA error and never claims an unsaved setting was committed."""

    async def scenario():
        """Invoke the native number or switch with a real transport timeout and inspect committed values."""
        hass = HomeAssistant(str(tmp_path))
        try:
            row = device(dt_util.utcnow())
            peer = coordinator(hass, row)
            peer.client.request.side_effect = TimeoutError("app did not respond")
            entity = (
                ThermalMinimum(peer, row, field)
                if field == "minimum_c"
                else ThermalEnabled(peer, row, field)
            )
            with pytest.raises(HomeAssistantError):
                if field == "minimum_c":
                    await entity.async_set_native_value(52.5)
                else:
                    await entity.async_turn_off()
            assert row["minimum_c"] == 50 and row["enabled"] is True
            peer.sync.assert_not_awaited()
        finally:
            await hass.async_stop()

    asyncio.run(scenario())


def test_malformed_projection_retains_virtual_registry_and_user_name(monkeypatch):
    """A broken optional thermal reply withdraws permission without erasing configured HA entities or user names."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    from tests.custom_component.support.chain import running_chain

    async def scenario():
        """Publish a valid device first, then corrupt only its next optional thermal projection."""
        async with running_chain() as (hass, entry, _url, _root):
            peer = entry.runtime_data
            snapshot, request = peer.client.service_requests, peer.client.request
            row = device(dt_util.utcnow())
            projection = coordinator(hass, row).thermal
            corrupt = False

            async def thermal_snapshot():
                """Keep the independently accepted plan while varying only thermal metadata."""
                data = await snapshot()
                data["thermal"] = {"broken": True} if corrupt else deepcopy(projection)
                data["consumers"] = {
                    "options": [{"entity_id": row["energy_entity"], "name": "Boiler"}],
                    "selected": [],
                    "result": None,
                }
                return data

            async def thermal_request(method, path, *args, **kwargs):
                """Echo valid readings metadata while preserving normal app traffic for other services."""
                if path == "/v1/thermal/observations":
                    return deepcopy(projection)
                return await request(method, path, *args, **kwargs)

            monkeypatch.setattr(peer.client, "service_requests", thermal_snapshot)
            monkeypatch.setattr(peer.client, "request", thermal_request)
            await peer.sync()
            await hass.async_block_till_done()
            registry = er.async_get(hass)
            entity_id = registry.async_get_entity_id(
                "binary_sensor",
                "open_energy_planner",
                entry.entry_id + "_thermal_tank_requested_heating",
            )
            assert entity_id is not None
            virtual = dr.async_get(hass).async_get(registry.async_get(entity_id).device_id)
            dr.async_get(hass).async_update_device(virtual.id, name_by_user="My boiler")
            plan_id = peer.schedule.plan.plan_id
            corrupt = True
            await peer.sync()
            await hass.async_block_till_done()
            assert peer.thermal["revision"] is None
            assert registry.async_get(entity_id).device_id == virtual.id
            assert dr.async_get(hass).async_get(virtual.id).name_by_user == "My boiler"
            assert peer.schedule.plan.plan_id == plan_id
            assert peer.projection.command is not None
            assert hass.states.get(entity_id).state == "off"

    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ["malformed", "missing", "revision", "binding", "withdrawn"])
def test_optional_thermal_projection_fault_keeps_real_mixed_plan_and_guards_only_heater(
    tmp_path, fault
):
    """A valid battery/EV/heater plan survives optional thermal faults, including acceptance of its next generation."""
    from homeassistant.core import callback

    from custom_components.open_energy_planner.const import RELEASE
    from custom_components.open_energy_planner.coordinator import PlanCoordinator

    def mixed_snapshot(now, identity):
        """Build one coherent original plan with independent Thermal and EV input revisions."""
        row = device(now)
        row["id"] = identity
        frozen = {
            key: row[key]
            for key in (
                "id",
                "energy_entity",
                "temperature_entity",
                "power_entity",
                "minimum_c",
                "maximum_c",
                "heater_w",
                "enabled",
            )
        }
        frozen.update(
            volume_litres=120, ambient_c=20, loss_w_per_c=1.2, draw_profile_kwh=[1] + [0] * 23
        )
        projection = {"configuration_version": "b" * 64, "revision": "a" * 64, "devices": [row]}
        plan = {
            "schema": 3,
            "release": RELEASE,
            "plan_id": "mixed-plan",
            "config_revision": "installation-revision",
            "strategy": "minimize cost",
            "solution_status": "optimal",
            "device_commands": True,
            "bounded_execution": True,
            "generated_at": (now - timedelta(seconds=2)).isoformat(),
            "valid_until": (now + timedelta(minutes=31)).isoformat(),
            "thermal_context": {"revision": "a" * 64, "devices": [frozen]},
            "ev_context": {
                "revision": "ev-revision",
                "work": [
                    {
                        "point_id": "wallbox",
                        "vehicle_id": "car",
                        "session_id": "connected-session",
                        "minimum_w": 1400,
                        "maximum_w": 7000,
                        "control": "variable",
                        "ready_at": (now - timedelta(minutes=1)).isoformat(),
                        "deadline": (now + timedelta(hours=1)).isoformat(),
                    }
                ],
            },
            "steps": [
                {
                    "start": (now - timedelta(seconds=1)).isoformat(),
                    "end": (now + timedelta(minutes=31)).isoformat(),
                    "grid_control_mode": "inactive",
                    "devices": {
                        "battery": {
                            "kind": "battery",
                            "mode": "fixed_power",
                            "power_w": -500,
                            "objective": None,
                            "charge_source": "grid_allowed",
                            "discharge_destination": "disabled",
                            "charge_limit_w": 500,
                            "discharge_limit_w": 0,
                        },
                        "wallbox": {
                            "kind": "ev",
                            "power_w": 7000,
                            "vehicle_id": "car",
                            "session_id": "connected-session",
                        },
                        identity: {"kind": "thermal", "power_w": 2000},
                    },
                }
            ],
        }
        snapshot = {
            "release": RELEASE,
            "source": "synthetic",
            "config_revision": "installation-revision",
            "enabled": True,
            "installation": {"devices": [{"id": "battery", "kind": "battery"}]},
            "consumers": {
                "options": [{"entity_id": row["energy_entity"], "name": "Boiler"}],
                "selected": [],
                "result": None,
            },
            "plan": plan,
            "thermal": projection,
        }
        return snapshot

    def mixed_transport(snapshot):
        """Expose current plan, commands and optional evidence through their distinct requests."""

        async def read_snapshot():
            """Return independently copied transport documents, preserving coordinator mutation ownership."""
            return deepcopy(snapshot)

        async def observations(_method, path, _body):
            """Echo only the optional valid projection, leaving the plan snapshot unchanged."""
            assert path == "/v1/thermal/observations"
            return deepcopy(snapshot["thermal"])

        acknowledged = None

        async def acknowledge(plan_id):
            """Record the exact accepted plan for the status read-back."""
            nonlocal acknowledged
            acknowledged = plan_id

        async def status():
            """Return plan identity independently of thermal metadata."""
            return {
                "release": RELEASE,
                "config_revision": snapshot["config_revision"],
                "enabled": True,
                "plan_id": snapshot["plan"]["plan_id"],
                "acknowledged_plan": acknowledged,
                "measurements_required": False,
            }

        async def commands(plan_id):
            """Return the matching commands and mounted capabilities."""
            assert plan_id == snapshot["plan"]["plan_id"]
            return {
                "plan": deepcopy(snapshot["plan"]),
                "devices": [{"id": "battery", "kind": "battery"}],
                "ev_points": [{"id": "wallbox", "control": "variable"}],
            }

        return SimpleNamespace(
            plan_status=AsyncMock(side_effect=status),
            plan=AsyncMock(side_effect=commands),
            service_requests=AsyncMock(side_effect=read_snapshot),
            request=AsyncMock(side_effect=observations),
            acknowledge=AsyncMock(side_effect=acknowledge),
        )

    def apply_projection_fault(snapshot):
        """Change only the optional Thermal part of an otherwise valid successor."""
        if fault == "malformed":
            snapshot["thermal"] = {"broken": True}
        elif fault == "missing":
            snapshot.pop("thermal")
        elif fault == "revision":
            snapshot["thermal"]["revision"] = "c" * 64
        elif fault == "binding":
            snapshot["thermal"]["devices"][0]["temperature_entity"] = "sensor.other_temperature"
        else:
            snapshot["thermal"]["devices"] = []
            snapshot["thermal"]["revision"] = "c" * 64

    async def verify_invalid_plan_refused(peer, snapshot, replacement, identity):
        """Optional projection tolerance must not weaken malformed-plan validation."""
        invalid = deepcopy(replacement)
        invalid["plan_id"] = "invalid-partial-heater-power"
        invalid["steps"][0]["devices"][identity]["power_w"] = 1000
        snapshot["plan"] = invalid
        await peer.sync()
        assert peer.schedule.plan.plan_id == "mixed-replacement"
        assert peer.issue == "synchronization_failed"

        for field, value in (
            ("volume_litres", 10**400),
            ("draw_profile_kwh", [10**400] + [0] * 23),
        ):
            invalid = deepcopy(replacement)
            invalid["plan_id"] = "invalid-out-of-range-boiler-" + field
            invalid["thermal_context"]["devices"][0][field] = value
            snapshot["plan"] = invalid
            await peer.sync()
            assert peer.schedule.plan.plan_id == "mixed-replacement"
            assert peer.issue == "synchronization_failed"

    async def scenario():
        """Use actual protocol parsing, membership checks and public events instead of a mocked Schedule."""
        hass = HomeAssistant(str(tmp_path))
        identity = "00000000-0000-4000-8000-000000000101"
        now = dt_util.utcnow()
        snapshot = mixed_snapshot(now, identity)
        plan = snapshot["plan"]
        client = mixed_transport(snapshot)
        peer = PlanCoordinator(
            hass, SimpleNamespace(entry_id="mixed-thermal", data={"url": "http://app"}), client
        )
        available_ev(peer, now)
        peer.save = AsyncMock()
        events = []

        @callback
        def observe(event):
            """Record emitted targets after the coordinator's local safety filtering."""
            events.append(event.data)

        remove_listener = hass.bus.async_listen("open_energy_planner_command", observe)
        try:
            report(hass)
            await peer.sync()
            await hass.async_block_till_done()
            assert peer.schedule.plan.plan_id == "mixed-plan"
            assert command(peer, identity) is True
            assert events[-1]["devices"][identity]["power_w"] == 2000
            replacement = deepcopy(plan)
            replacement.update(plan_id="mixed-replacement", generated_at=now.isoformat())
            snapshot["plan"] = replacement
            apply_projection_fault(snapshot)
            await peer.sync()
            await hass.async_block_till_done()
            assert peer.schedule.plan.plan_id == "mixed-replacement"
            assert command(peer, identity) is None
            targets = {target.device_id: target for target in peer.projection.command.devices}
            assert targets[identity].power_w is None
            assert targets["battery"].power_w == -500
            assert targets["wallbox"].power_w == 7000
            assert events[-1]["devices"][identity]["power_w"] is None
            assert events[-1]["devices"]["battery"]["power_w"] == -500
            assert events[-1]["devices"]["wallbox"]["power_w"] == 7000
            await verify_invalid_plan_refused(peer, snapshot, replacement, identity)
        finally:
            peer.closed = True
            for cancel in (peer.boundary_cancel, peer.thermal_cancel):
                if cancel:
                    cancel()
            remove_listener()
            await hass.async_stop()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "ui_url", [None, "/local_open_energy_planner", "homeassistant://app/local_open_energy_planner"]
)
def test_device_configuration_links_open_shared_settings_without_changing_identity(ui_url):
    """Standalone links open their category. Native HA app destinations and device IDs stay stable."""
    row = device(dt_util.utcnow())
    peer = coordinator(None, row)
    if ui_url:
        peer.entry.data["ui_url"] = ui_url
    thermal = ThermalMinimum(peer, row, "minimum_c")
    vehicle = EVTarget(peer, "vehicles", {"id": "car", "name": "Family car"}, "target_soc")
    expected = "homeassistant:/" + ui_url if ui_url and ui_url.startswith("/") else ui_url
    assert thermal.device_info.configuration_url == (
        expected or "http://app/appliance-settings/thermal"
    )
    assert vehicle.device_info.configuration_url == (expected or "http://app/appliance-settings/ev")
    assert thermal.unique_id == "entry_thermal_tank_minimum_c"
    assert vehicle.unique_id == "entry_ev_car_target_soc"


def test_buffer_cop_capture_skips_unavailable_invalid_and_stale_sensors(tmp_path):
    """Read each HA COP independently and leave absent values for the app's fixed fallback."""

    async def scenario():
        """Report valid and expired or unavailable observations through HA's state machine."""
        hass = HomeAssistant(str(tmp_path))
        try:
            now = dt_util.utcnow()
            hass.states.async_set(
                "climate.hall",
                "heat",
                {"current_temperature": 20, "temperature": 21},
                timestamp=now.timestamp(),
            )
            hass.states.async_set("sensor.direct_cop", "3.7", timestamp=now.timestamp())
            hass.states.async_set(
                "sensor.charge_cop", "2.8", timestamp=(now - timedelta(minutes=6)).timestamp()
            )
            source = SimpleNamespace(hass=hass)
            binding = {
                "id": "room",
                "climate_entity": "climate.hall",
                "buffer": {
                    "temperature_entity": "sensor.buffer_temperature",
                    "direct_cop_entity": "sensor.direct_cop",
                    "charge_cop_entity": "sensor.charge_cop",
                },
            }
            projection = {"climate_bindings": [binding]}
            (first,) = capture(source, projection, now)["climate"]
            assert first["direct_cop"] == 3.7
            assert "charge_cop" not in first

            hass.states.async_set("sensor.direct_cop", "unavailable", timestamp=now.timestamp())
            hass.states.async_set("sensor.charge_cop", "2.8", timestamp=now.timestamp())
            (second,) = capture(source, projection, now)["climate"]
            assert "direct_cop" not in second
            assert second["charge_cop"] == 2.8

            hass.states.async_set(
                "sensor.charge_cop", "3", {"unit_of_measurement": "kW"}, timestamp=now.timestamp()
            )
            (third,) = capture(source, projection, now)["climate"]
            assert "charge_cop" not in third
        finally:
            await hass.async_stop()

    asyncio.run(scenario())


def _buffer_target_fixture(hass, now, boundary):
    """Create coordinator evidence and buffer target controls for one HA instance."""
    from custom_components.open_energy_planner.protocol import Schedule
    from custom_components.open_energy_planner.thermal_controls import BufferTarget
    from tests.ha_contract.support.commands import accept_fixture, command_plan

    room = {
        "id": "room",
        "name": "Living room",
        "climate_entity": "climate.hall",
        "energy_entity": "sensor.room_heat",
        "maximum_preheat_c": 0.6,
        "buffer": {
            "temperature_entity": "sensor.buffer_water",
            "minimum_c": 35,
            "maximum_c": 55,
        },
    }
    data = coordinator(hass, device(now))
    data.thermal["climate_bindings"] = [room]
    data.consumer_forecasts["options"] = [{"entity_id": room["energy_entity"]}]
    data.schedule.document["thermal_context"]["devices"] = [
        {
            **deepcopy(room),
            "kind": "space_heating",
            "target_c": 20,
            "heater_w": 1000,
            "ready_at": now.isoformat(),
        }
    ]
    target = SimpleNamespace(
        device_id="room", buffer_mode="use_buffer", power_w=0, buffer_delivery_w=1250
    )
    data.schedule.project = lambda instant: SimpleNamespace(
        command=SimpleNamespace(devices=[target]) if instant < boundary else None
    )
    forecast_boundary = now + timedelta(minutes=1)
    plan = command_plan(now, powers=(0,), seconds=600)
    plan["grid_power"] = {
        "ends": [forecast_boundary.isoformat(), boundary.isoformat()],
        "watts": [300, -150],
    }
    timing = Schedule()
    accept_fixture(timing, plan, now)
    data.schedule.next_boundary = timing.next_boundary
    assert timing.next_refresh_boundary(now) == forecast_boundary
    hass.states.async_set("climate.hall", "heat", {"current_temperature": 20.1, "temperature": 20})
    return SimpleNamespace(
        data=data,
        target=target,
        mode=BufferTarget(data, room, "buffer_mode"),
        maximum=BufferTarget(data, room, "buffer_target"),
        expiry=BufferTarget(data, room, "buffer_valid_until"),
        power=BufferTarget(data, room, "buffer_power"),
        delivery=BufferTarget(data, room, "buffer_delivery"),
    )


@pytest.mark.parametrize("buffered", [False, True])
def test_room_request_continues_across_plan_replacement(tmp_path, buffered):
    """Existing virtual heat stays available through replacement while local evidence agrees."""

    async def verify():
        hass = HomeAssistant(str(tmp_path))
        try:
            now = dt_util.utcnow()
            fixture = _buffer_target_fixture(hass, now, now + timedelta(minutes=10))
            data = fixture.data
            original = data.schedule.document
            original["plan_id"] = "previous"
            entities, expected = _continuing_room_entities(hass, fixture, now, buffered)

            def result():
                return tuple(
                    entity.is_on if isinstance(entity, RoomHeatRequested) else entity.native_value
                    for entity in entities
                )

            captured_at = dt_util.utcnow()
            with patch(
                "custom_components.open_energy_planner.thermal.dt_util.utcnow",
                return_value=captured_at,
            ):
                assert result() == expected
                (reported,) = capture(data, data.thermal, captured_at)["climate"]
                mode = "use_buffer" if buffered else "direct_heating"
                assert reported["active_mode"] == mode
                assert reported["active_plan_id"] == original["plan_id"]
                if buffered:
                    _assert_idle_buffer_capture(data, fixture.target, captured_at)

                replacement = deepcopy(original)
                replacement["plan_id"] = "replacement"
                frozen = replacement["thermal_context"]["devices"][0]
                frozen.update(
                    ready_at=captured_at.isoformat(),
                    continuation_mode=mode,
                    continuation_until=(captured_at + timedelta(minutes=3)).isoformat(),
                )
                data.schedule.document = replacement
                assert result() == expected
                _assert_continuation_withdrawal(hass, data, frozen, captured_at, result, expected)
        finally:
            await hass.async_stop()

    asyncio.run(verify())


def _assert_idle_buffer_capture(data, target, captured_at):
    """Report the thermostat for an idle command with no delivery field."""
    target.buffer_mode, target.buffer_delivery_w = "direct_heating", None
    (reported,) = capture(data, data.thermal, captured_at)["climate"]
    assert "active_mode" not in reported and "active_plan_id" not in reported
    target.buffer_mode, target.buffer_delivery_w = "use_buffer", 1250


def _assert_continuation_withdrawal(hass, data, frozen, captured_at, result, expected):
    """Withdraw active requests after mode, water or thermostat evidence stops agreeing."""
    if "buffer" in frozen:
        frozen["continuation_mode"] = "charge_buffer"
        assert result() == (None, None)
        frozen["continuation_mode"] = "use_buffer"
        _set_buffer_water(hass, 30, captured_at)
        assert result() == (None, None)
        _set_buffer_water(hass, 42, captured_at)
    last_report = captured_at - timedelta(minutes=4)
    hass.states.async_set(
        "climate.hall",
        "heat",
        {"current_temperature": 20.15, "temperature": 20},
        timestamp=last_report.timestamp(),
    )
    assert result() == expected
    expiry = captured_at + timedelta(minutes=1)
    assert next_thermal_boundary(data, captured_at) == expiry
    if "buffer" in frozen:
        assert buffer_command(data, frozen["id"], captured_at)[-1] == expiry
    with patch(
        "custom_components.open_energy_planner.thermal.dt_util.utcnow",
        return_value=expiry,
    ):
        assert result() == (None, None)
    hass.states.async_set(
        "climate.hall",
        "heat",
        {"current_temperature": 20.1, "temperature": 20.2},
        timestamp=captured_at.timestamp(),
    )
    assert result() == (None, None)
    hass.states.async_set("climate.hall", "unavailable")
    assert result() == (None, None)


def _continuing_room_entities(hass, fixture, now, buffered):
    """Reuse the accepted buffer fixture for the distinct direct and hydraulic command paths."""
    if buffered:
        _set_buffer_water(hass, 42, now)
        return (fixture.mode, fixture.delivery), ("use_buffer", 1250)
    data = fixture.data
    binding = data.thermal["climate_bindings"][0]
    accepted = data.schedule.document["thermal_context"]["devices"][0]
    binding.pop("buffer")
    accepted.pop("buffer")
    fixture.target.kind = "thermal"
    fixture.target.power_w = 1000
    return (
        RoomHeatRequested(data, binding, "room_heat_requested"),
        RoomPreheatTarget(data, binding, "preheat_target"),
    ), (True, 20.6)


def _set_buffer_water(hass, value, reported_at=None):
    """Set the independent buffer thermometer, including unchanged reports."""
    hass.states.async_set(
        "sensor.buffer_water",
        value,
        {"device_class": "temperature", "unit_of_measurement": "°C"},
        timestamp=(reported_at or dt_util.utcnow()).timestamp(),
    )


async def _verify_buffer_watch_and_expiry(hass, fixture, now, boundary):
    """Watch the buffer sensor and assert initial availability and expiry boundaries."""
    from custom_components.open_energy_planner.coordinator import PlanCoordinator

    data, mode = fixture.data, fixture.mode
    assert fixture.maximum.icon == "mdi:water-thermometer"
    assert fixture.expiry.icon == "mdi:calendar-clock"
    assert fixture.power.icon == "mdi:heat-pump"
    assert fixture.delivery.icon == "mdi:radiator"
    _set_buffer_water(hass, 42, now - timedelta(minutes=6))
    assert not mode.available
    assert mode.icon == "mdi:heat-pump-outline"
    data.thermal_watch, data.thermal_cancel, data.thermal_report_cancel = (), None, None
    modes = []
    data.refresh = lambda: modes.append(mode.native_value)
    PlanCoordinator.watch_thermal(data)
    try:
        _set_buffer_water(hass, 42)
        await hass.async_block_till_done()
        assert modes == ["use_buffer"]
        assert mode.icon == "mdi:home-thermometer-outline"
    finally:
        data.thermal_cancel()
        data.thermal_report_cancel()
    assert fixture.delivery.native_value == 1250
    assert command(data, "room") is False
    assert mode.native_value == "use_buffer"
    report = hass.states.get("sensor.buffer_water")
    measurement_expiry = report.last_reported + timedelta(minutes=5)
    assert fixture.expiry.native_value == measurement_expiry
    assert next_thermal_boundary(data, dt_util.utcnow()) == measurement_expiry
    assert next_thermal_boundary(data, measurement_expiry) is None
    with patch(
        "custom_components.open_energy_planner.thermal.dt_util.utcnow",
        return_value=measurement_expiry,
    ):
        assert not mode.available
        assert not fixture.delivery.available
    assert not fixture.maximum.available


def _verify_buffer_mode_fallbacks(hass, fixture, boundary):
    """Assert cold-water, charging and direct-heating target fallbacks."""
    data, target, mode = fixture.data, fixture.target, fixture.mode
    _set_buffer_water(hass, 34)
    assert not mode.available
    target.buffer_mode = "charge_buffer"
    assert fixture.maximum.native_value == 55
    assert mode.icon == "mdi:water-boiler"
    _set_buffer_water(hass, 55)
    assert not mode.available
    target.buffer_mode = "direct_heating"
    assert mode.native_value == "direct_heating"
    assert mode.icon == "mdi:radiator"
    assert fixture.power.available and fixture.power.native_value == 0
    assert fixture.expiry.native_value == boundary
    assert not fixture.delivery.available
    assert command(data, "room") is False
    target.power_w = 1000
    assert fixture.power.native_value == 1000
    assert command(data, "room") is True
    with patch(
        "custom_components.open_energy_planner.thermal.dt_util.utcnow",
        return_value=boundary,
    ):
        assert not mode.available
        assert not fixture.expiry.available
        assert not fixture.power.available


def test_buffer_target_follows_the_mode_and_withdraws_on_cold_water_or_expiry(tmp_path):
    """Expose the current mode only while the matching plan and local sensor allow it."""

    async def scenario():
        """Use actual HA state transitions without an attached valve or heat pump."""
        hass = HomeAssistant(str(tmp_path))
        try:
            now = dt_util.utcnow()
            boundary = now + timedelta(minutes=10)
            fixture = _buffer_target_fixture(hass, now, boundary)
            await _verify_buffer_watch_and_expiry(hass, fixture, now, boundary)
            _verify_buffer_mode_fallbacks(hass, fixture, boundary)
        finally:
            await hass.async_stop()

    asyncio.run(scenario())
