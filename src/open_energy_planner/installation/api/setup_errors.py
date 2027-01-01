"""Bounded setup validation details for the wizard and support logs."""

import re
from contextlib import contextmanager
from dataclasses import dataclass

from open_energy_planner.installation.model import MissingBatteryInverter

_VALID_REFERENCE = re.compile(r"[A-Za-z0-9_.:-]{1,255}")
_INVALID_SETTINGS = (ValueError, TypeError, KeyError, OverflowError)
# Only known Home Assistant labels may be reflected in setup errors.
_PUBLIC_METADATA = {
    "device_class": frozenset(
        [
            "absolute_humidity",
            "apparent_power",
            "aqi",
            "area",
            "atmospheric_pressure",
            "battery",
            "blood_glucose_concentration",
            "carbon_dioxide",
            "carbon_monoxide",
            "conductivity",
            "current",
            "data_rate",
            "data_size",
            "date",
            "distance",
            "duration",
            "energy",
            "energy_distance",
            "energy_storage",
            "enum",
            "frequency",
            "gas",
            "humidity",
            "illuminance",
            "irradiance",
            "moisture",
            "monetary",
            "nitrogen_dioxide",
            "nitrogen_monoxide",
            "nitrous_oxide",
            "ozone",
            "ph",
            "pm1",
            "pm10",
            "pm25",
            "pm4",
            "power",
            "power_factor",
            "precipitation",
            "precipitation_intensity",
            "pressure",
            "radon",
            "reactive_energy",
            "reactive_power",
            "signal_strength",
            "sound_pressure",
            "speed",
            "sulphur_dioxide",
            "temperature",
            "temperature_delta",
            "timestamp",
            "uptime",
            "volatile_organic_compounds",
            "volatile_organic_compounds_parts",
            "voltage",
            "volume",
            "volume_flow_rate",
            "volume_storage",
            "water",
            "weight",
            "wind_direction",
            "wind_speed",
        ]
    ),
    "unit_of_measurement": frozenset(
        (
            "%",
            "mW",
            "W",
            "kW",
            "MW",
            "Wh",
            "kWh",
            "MWh",
            "J",
            "kJ",
            "MJ",
            "GJ",
            "W/h",
            "kW/h",
            "VA",
            "kVA",
            "var",
            "kvar",
            "V",
            "mV",
            "A",
            "mA",
            "Hz",
            "°C",
            "°F",
            "K",
            "s",
            "min",
            "h",
            "L",
            "m³",
            "bar",
            "kg",
        )
    ),
    "state_class": frozenset(("measurement", "measurement_angle", "total", "total_increasing")),
}
_FIELDS = {
    "Maximum state of charge must not be below minimum state of charge": "battery_soc_order",
    "Calibration requires charging capability": "battery_calibration_power",
    "Calibration interval must be between 1 and 180 whole days": "battery_calibration_interval",
    "Battery SoC thresholds must increase in the permitted direction range": "battery_soc_thresholds",
    "Battery SoC power limits must tighten near the battery extreme": "battery_soc_power",
    "Battery charge and discharge meters must differ": "battery_energy_meters",
    "Choose a single-phase or three-phase grid connection": "connection_phases",
    "Invalid phase assignment for the grid connection": "inverter_phase",
    "Invalid phase assignment": "inverter_phase",
    "Measurement roles must be disjoint": "duplicate_measurement",
    "Choose different Home Assistant entities for island mode and the battery time limit override.": "battery_override_island_sensor",
    "The final inverter stage must match the AC rating": "inverter_curve_endpoint",
    "Inverter stage power must increase": "inverter_curve_order",
    "Inverter DC stage power must increase": "inverter_curve_dc_order",
    "Solar panel capacities must equal their metered group capacity": "solar_panel_capacity",
    "Historical production confirmation cannot cover the future": "solar_history_date",
    "Solar learning start cannot be in the future": "solar_learning_date",
    "Panel settings are managed in Home Assistant. Reload before saving": "solar_managed_panels",
    "The solar forecast link changed. Reload before saving": "solar_managed_panels",
}


@dataclass(frozen=True)
class SensorMetadataIssue:
    """Describe a mismatch using known public metadata labels, even for custom HA sensors."""

    role: str
    attribute: str
    expected: tuple[str, ...]
    found: str

    def document(self):
        """Return known HA values exactly. Give arbitrary custom text a fixed safe label."""
        found = self.found if self.found in _PUBLIC_METADATA[self.attribute] else ""
        return {
            "role": self.role,
            "attribute": self.attribute,
            "expected": self.expected,
            "found": found,
            "unrecognized": bool(self.found and not found),
        }


class SetupBlocker(ValueError):
    """Describe a failed setup requirement without returning raw exception text."""

    def __init__(self, code, area, reference=None, *, status=400, metadata=None):
        """Keep stable reason and area codes with an optional bounded reference."""
        super().__init__(code)
        self.code = code
        self.area = area
        self.status = status
        self.metadata = metadata
        self.reference = (
            reference
            if isinstance(reference, str) and _VALID_REFERENCE.fullmatch(reference)
            else None
        )

    def document(self):
        """Serialize public diagnostic fields without the underlying exception."""
        document = {"code": self.code, "area": self.area, "reference": self.reference}
        if self.metadata is not None:
            document["metadata"] = self.metadata.document()
        return document


@contextmanager
def setup_validation(code, area, reference=None):
    """Add an actionable category to an existing validator without relaxing its rules."""
    try:
        yield
    except SetupBlocker:
        raise
    except MissingBatteryInverter as error:
        raise SetupBlocker("battery_inverter_missing", "battery", error.device_id) from None
    except _INVALID_SETTINGS as error:
        raise SetupBlocker(_FIELDS.get(str(error), code), area, reference) from None


def setup_record(kind, value, *, solar_inverters=()):
    """Identify editable records using the same stable identifiers as the draft."""
    code, area, key = {
        "battery": ("battery_settings", "battery", "device_id"),
        "battery_inverter": ("inverter_settings", "battery", "inverter_id"),
        "solar_inverter": ("inverter_settings", "solar", "inverter_id"),
        "solar": ("solar_settings", "solar", "entity_id"),
    }[kind]
    reference = value.get(key) if isinstance(value, dict) else None
    if kind == "battery_inverter" and isinstance(reference, str) and reference in solar_inverters:
        area = "solar"
    return setup_validation(code, area, reference)
