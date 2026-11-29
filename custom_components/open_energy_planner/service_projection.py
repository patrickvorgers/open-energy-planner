"""Validate installation metadata in the independent HA service response."""

from .protocol import identifier, validate_device_configuration
from .wire_limits import MAX_SNAPSHOT_RESPONSE_BYTES, validate_projection_size


def service_devices(devices):
    """Admit a bounded device catalogue before replacing local installation metadata."""
    if devices is None:
        return None
    validate_projection_size(devices, MAX_SNAPSHOT_RESPONSE_BYTES)
    if not isinstance(devices, list) or any(
        not isinstance(device, dict) or device.get("kind") not in ("solar", "battery")
        for device in devices
    ):
        raise ValueError("Invalid device catalogue")
    keys = [identifier(device.get("id")) for device in devices]
    if len(set(keys)) != len(keys):
        raise ValueError("Duplicate device catalogue")
    for device in devices:
        validate_device_configuration(device)
    return devices


def service_grid_configuration(physical):
    """Keep only admitted virtual grid metadata from the physical installation."""
    if physical is not None and not isinstance(physical, dict):
        raise ValueError("Invalid grid configuration")
    grid = {
        key: physical[key]
        for key in (
            "grid_power_entity",
            "grid_power_inverted",
            "grid_export_entity",
            "import_limit_w",
            "export_limit_w",
        )
        if physical is not None and key in physical
    }
    validate_device_configuration({"configuration": grid})
    return grid or None
