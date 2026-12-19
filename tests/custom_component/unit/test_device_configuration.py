"""Bound diagnostic configuration properties before they become Home Assistant attributes."""

import pytest

from custom_components.open_energy_planner.protocol import validate_device_configuration
from custom_components.open_energy_planner.service_projection import service_devices


@pytest.mark.parametrize(
    "device",
    [
        {"configured": "yes"},
        {"configuration": {"recover_reserve": "yes"}},
        {"configuration": {"calibration_enabled": "yes"}},
        {"configuration": {"calibration_interval_days": 0}},
        {"configuration": {"calibration_interval_days": 181}},
        {"configuration": {"calibration_interval_days": True}},
        {"configuration": {"calibration_hold_hours": float("nan")}},
        {"configuration": {"calibration_hold_hours": 0}},
        {"configuration": {"calibration_hold_hours": True}},
        {"configuration": {"calibration_hold_hours": 25}},
        {"kind": "battery", "reserve_status": "charging"},
        {"kind": "solar", "reserve_status": "below_reserve"},
        {"configuration": {"unexpected": "private"}},
        {"configuration": {"capacity_kwh": float("inf")}},
        {"configuration": {"capacity_kwh": [10]}},
        {"configuration": {"soc_entity": "x" * 161}},
        {"configuration": {"inverter": {"ac_limit_w": 1000}}},
    ],
)
def test_configuration_rejects_unbounded_or_unknown_properties(device):
    """Malformed metadata cannot publish arbitrary attributes, nonfinite values or malformed inverter records."""
    with pytest.raises(ValueError):
        validate_device_configuration(device)


@pytest.mark.parametrize("interval_days", [1, 14, 180])
def test_configuration_preserves_units_permissions_and_explicit_optional_bindings(interval_days):
    """Small typed settings, including absent export and zero wear cost, remain valid without any active command."""
    device = {
        "id": "battery-a",
        "kind": "battery",
        "configured": True,
        "can_curtail": False,
        "energy_entity": "sensor.battery_energy",
        "configuration": {
            "capacity_w": 3000,
            "wear_cost_per_kwh": 0,
            "calibration_enabled": True,
            "calibration_interval_days": interval_days,
            "calibration_hold_hours": 3,
            "grid_export_entity": None,
            "inverter": {
                "inverter_id": "hybrid",
                "ac_limit_w": 3000,
                "efficiency": 0.96,
                "hybrid": True,
            },
        },
    }
    projected = service_devices([device])
    assert projected == [device]
    configuration = projected[0]["configuration"]
    assert configuration["grid_export_entity"] is None
    assert type(configuration["calibration_interval_days"]) is int
    assert configuration["calibration_interval_days"] == interval_days


@pytest.mark.parametrize(
    ("device", "message"),
    [
        (
            {"kind": "solar", "reserve_status": "below_reserve", "configured": "yes"},
            "Invalid reserve status",
        ),
        (
            {"configured": "yes", "configuration": {"calibration_interval_days": False}},
            "Invalid device capability",
        ),
        (
            {"configuration": {"calibration_enabled": 1, "inverter": {"hybrid": True}}},
            "Invalid calibration permission",
        ),
        (
            {"configuration": {"inverter": {"hybrid": True}, "capacity_kwh": float("inf")}},
            "Invalid inverter configuration",
        ),
    ],
)
def test_configuration_retains_the_first_reported_validation_error(device, message):
    """Bound the submitted fields in the existing order when independent settings are invalid."""
    with pytest.raises(ValueError) as error:
        validate_device_configuration(device)
    assert str(error.value) == message


def _battery_limit_metadata():
    """Model the app's two directional bands and the physical HA SoC binding."""
    return {
        "id": "battery-a",
        "kind": "battery",
        "configuration": {
            "soc_entity": "sensor.soc",
            "charge_limit_w": 1000,
            "discharge_limit_w": 1000,
            "minimum_soc": 10,
            "maximum_soc": 99,
        },
        "soc_power_limits": {
            "charge": [{"soc_percent": 90, "power_w": 300}],
            "discharge": [{"soc_percent": 20, "power_w": 150}],
        },
    }


def test_soc_power_limits_preserve_the_measurement_binding_and_both_limits():
    """Preserve valid bands and optional legacy catalogue entries without an active plan."""
    device = _battery_limit_metadata()
    assert service_devices([device]) == [device]
    del device["soc_power_limits"]
    assert service_devices([device]) == [device]


@pytest.mark.parametrize(
    ("section", "key", "invalid"),
    [
        ("configuration", "soc_entity", "number.soc"),
        ("configuration", "charge_limit_w", -1),
        ("configuration", "minimum_soc", 101),
        ("soc_power_limits", "charge", {}),
        ("soc_power_limits", "charge", [{"soc_percent": 100, "power_w": 300}]),
        ("soc_power_limits", "charge", [{"power_w": 300}]),
        ("soc_power_limits", "charge", [{"soc_percent": 90, "power_w": 1001}]),
        ("soc_power_limits", "charge", [{"soc_percent": 90, "power_w": float("nan")}]),
        (
            "soc_power_limits",
            "charge",
            [
                {"soc_percent": 90, "power_w": 100},
                {"soc_percent": 95, "power_w": 200},
            ],
        ),
        (
            "soc_power_limits",
            "discharge",
            [
                {"soc_percent": 20, "power_w": 100},
                {"soc_percent": 10, "power_w": 200},
            ],
        ),
        ("soc_power_limits", "unrecognized", []),
    ],
)
def test_soc_power_limits_reject_invalid_bindings_and_bands(section, key, invalid):
    """Reject malformed source bindings and limits before they reach the live battery sensors."""
    device = _battery_limit_metadata()
    device[section][key] = invalid
    with pytest.raises(ValueError):
        service_devices([device])


def test_soc_power_limits_reject_a_nonbattery_device():
    """Keep battery limits out of the catalogue for other device types."""
    device = _battery_limit_metadata()
    device["kind"] = "solar"
    with pytest.raises(ValueError, match="Invalid battery SoC power limits"):
        service_devices([device])
