"""Validate and normalize persisted Thermal settings before admitting planning intent."""

from copy import deepcopy
from uuid import UUID

from open_energy_planner.appliances.thermal.model import (
    MAX_THERMAL_ENTITY_ID_LENGTH,
    MAX_THERMAL_HOURLY_DRAW_KWH,
    THERMAL_CONFIGURATION_BOUNDS,
    number,
)
from open_energy_planner.core.units import HOURS_PER_DAY

CONFIGURATION_FIELDS = {
    "id",
    "energy_entity",
    "temperature_entity",
    "power_entity",
    "volume_litres",
    "minimum_c",
    "maximum_c",
    "ambient_c",
    "loss_w_per_c",
    "heater_w",
    "draw_profile_kwh",
    "enabled",
}


def _validate_boiler_header(row):
    """Require the saved boiler fields, canonical identity and explicit enablement."""
    if not isinstance(row, dict) or set(row) - {"allow_island_start"} != CONFIGURATION_FIELDS:
        raise ValueError("Invalid thermal settings")
    if not isinstance(row["id"], str) or str(UUID(row["id"])) != row["id"]:
        raise ValueError("Invalid thermal identity")
    if type(row.get("allow_island_start", False)) is not bool:
        raise ValueError("Invalid thermal settings")
    if type(row["enabled"]) is not bool:
        raise ValueError("Thermal enabled must be boolean")


def _validate_boiler_draw_profile(profile, enabled):
    """Check the declared hourly demand and require positive total demand if enabled."""
    if not isinstance(profile, list) or len(profile) != HOURS_PER_DAY:
        raise ValueError("Specify 24 hourly thermal draw rates")
    for rate in profile:
        number(rate, 0, MAX_THERMAL_HOURLY_DRAW_KWH)
    if enabled and sum(profile) <= 0:
        raise ValueError("Declare expected hot-water heat demand before enabling")


def validate_boiler_settings(row):
    """Validate one boiler's identity, physical bounds and declared draw in order."""
    _validate_boiler_header(row)
    for field, (minimum, maximum) in THERMAL_CONFIGURATION_BOUNDS.items():
        number(row[field], minimum, maximum)
    if row["minimum_c"] > row["maximum_c"] or row["ambient_c"] > row["maximum_c"]:
        raise ValueError("Thermal temperatures exceed the supported planning maximum")
    if row["heater_w"] != round(row["heater_w"]):
        raise ValueError("Heater power requires whole watts")
    _validate_boiler_draw_profile(row["draw_profile_kwh"], row["enabled"])


def _validate_boiler_binding(value, domains):
    """Distinguish missing entity references from invalid domains or object IDs."""
    if not isinstance(value, str) or len(value) > MAX_THERMAL_ENTITY_ID_LENGTH:
        raise ValueError("Select a Home Assistant entity")
    domain, separator, object_id = value.partition(".")
    if not separator:
        raise ValueError("Select a Home Assistant entity")
    if domain not in domains or not object_id.isascii() or not object_id.replace("_", "").isalnum():
        raise ValueError("Invalid Home Assistant entity")


def validate_boiler_bindings(row):
    """Check saved boiler entity IDs independently of their current HA availability."""
    for field, domains in (
        ("energy_entity", ("sensor",)),
        ("power_entity", ("sensor",)),
        ("temperature_entity", ("sensor", "water_heater")),
    ):
        _validate_boiler_binding(row[field], domains)


def named_applications(configuration, catalogue):
    """Copy applications only when a configured area name will own their current display name."""
    if not configuration.get("applications"):
        return configuration
    configuration = deepcopy(configuration)
    area_names = {area["id"]: area["name"] for area in catalogue.get("areas", [])}
    for application in configuration["applications"]:
        application["name"] = area_names.get(application["area_id"], application["name"])
    return configuration


def validate_store_choices(stores, catalogue, occupied):
    """Check current sensor units and distinguish metering overlap from invalid bindings."""
    metadata = {row["entity_id"]: row for row in catalogue.get("entities", [])}
    for row in stores:
        temperature = metadata.get(row["temperature_entity"], {})
        power = metadata.get(row["power_entity"], {})
        if temperature.get("device_class") != "temperature" or temperature.get("unit") not in (
            "°C",
            "°F",
        ):
            raise ValueError("Select a temperature sensor or water heater")
        if power.get("device_class") != "power" or power.get("unit") not in ("W", "kW"):
            raise ValueError("Select the heater's electrical power sensor")
        if row["energy_entity"] in occupied:
            raise ValueError("A thermal meter cannot also control an EV or appliance cycle")
