"""Project Grid, Solar, EV and thermal plan signals for Home Assistant automations."""

from homeassistant.components.binary_sensor import BinarySensorEntity

from .device_sensors import register_devices
from .entity import PlannerEntity
from .ev import register_entities
from .ev_controls import EVCharging


async def async_setup_entry(hass, entry, async_add_entities):
    """Register read-only command signals independently of physical execution."""
    async_add_entities([ZeroGridRequested(entry.runtime_data)])
    await register_devices(hass, entry, async_add_entities, domain="binary_sensor")
    register_entities(hass, entry, async_add_entities, (("points", "charging", EVCharging),))
    from .thermal import register_entities as register_thermal

    register_thermal(entry.runtime_data, async_add_entities, "binary_sensor")


class ZeroGridRequested(PlannerEntity, BinarySensorEntity):
    """Show whether the current plan calls for a zero-watt grid setpoint."""

    def __init__(self, coordinator):
        """Add the binary signal to the existing Grid device."""
        super().__init__(coordinator, "grid", "zero_grid_requested", "Zero on the meter requested")

    @property
    def available(self):
        """Withdraw the signal when no current grid command is usable."""
        return self.coordinator.projection.command is not None

    @property
    def icon(self):
        """Show a grid tower-off icon only while zero-grid control is requested."""
        return "mdi:transmission-tower-off" if self.is_on else "mdi:transmission-tower"

    @property
    def is_on(self):
        """Read the requested mode without inferring actual power at the meter."""
        command = self.coordinator.projection.command
        return command.grid_control_mode == "zero_grid" if command is not None else None
