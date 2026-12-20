"""Bounded setup validation details for the wizard and support logs."""

import re
from contextlib import contextmanager

from open_energy_planner.installation.model import MissingBatteryInverter

_VALID_REFERENCE = re.compile(r"[A-Za-z0-9_.:-]{1,255}")
_INVALID_SETTINGS = (ValueError, TypeError, KeyError, OverflowError)
_FIELDS = {
    "Maximum state of charge must not be below minimum state of charge": "battery_soc_order",
    "Calibration requires charging capability": "battery_calibration_power",
    "Calibration interval must be between 1 and 180 whole days": "battery_calibration_interval",
    "Battery SoC thresholds must increase in the permitted direction range": "battery_soc_thresholds",
    "Battery SoC power limits must tighten near the battery extreme": "battery_soc_power",
    "Battery charge and discharge meters must differ": "battery_energy_meters",
    "Measurement roles must be disjoint": "duplicate_measurement",
    "The final inverter stage must match the AC rating": "inverter_curve_endpoint",
    "Inverter stage power must increase": "inverter_curve_order",
    "Inverter DC stage power must increase": "inverter_curve_dc_order",
    "Solar panel capacities must equal their metered group capacity": "solar_panel_capacity",
    "Historical production confirmation cannot cover the future": "solar_history_date",
    "Solar learning start cannot be in the future": "solar_learning_date",
    "Panel settings are managed in Home Assistant. Reload before saving": "solar_managed_panels",
    "The solar forecast link changed. Reload before saving": "solar_managed_panels",
}


class SetupBlocker(ValueError):
    """Describe a failed setup requirement without returning raw exception text."""

    def __init__(self, code, area, reference=None, *, status=400):
        """Keep stable reason and area codes with an optional bounded reference."""
        super().__init__(code)
        self.code = code
        self.area = area
        self.status = status
        self.reference = (
            reference
            if isinstance(reference, str) and _VALID_REFERENCE.fullmatch(reference)
            else None
        )

    def document(self):
        """Serialize public diagnostic fields without the underlying exception."""
        return {"code": self.code, "area": self.area, "reference": self.reference}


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
