"""Native virtual thermal controls and evidence. No physical actions or helper entities."""

from collections import Counter

from aiohttp import ClientError
from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.number import NumberEntity
from homeassistant.components.select import SelectEntity
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.const import UnitOfEnergy, UnitOfPower, UnitOfTemperature
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .entity import PlannerEntity
from .protocol import timestamp
from .thermal import buffer_command, command, reading, room_command

HEATING_POWER_FRACTION = 0.5
LABELS = {
    "temperature": "Water temperature",
    "planned_power": "Requested heating power",
    "predicted_temperature": "Predicted interval-end temperature",
    "comfort_shortfall": "Predicted comfort shortfall",
    "requested_heating": "Heating requested",
    "measured_heating": "Measured heating",
    "minimum_c": "Minimum water temperature",
    "enabled": "Thermal planning enabled",
}
MODE_UNKNOWN = "Unknown"
MODE_VALIDITY_SECONDS = 300
BUFFER_MODE_ICONS = {
    "direct_heating": "mdi:radiator",
    "charge_buffer": "mdi:water-boiler",
    "use_buffer": "mdi:home-thermometer-outline",
}
BUFFER_MODE_DEFAULT_ICON = "mdi:heat-pump-outline"
THERMAL_SENSOR_ICONS = {
    "temperature": "mdi:water-thermometer",
    "planned_power": "mdi:heat-pump",
    "predicted_temperature": "mdi:chart-timeline-variant",
    "comfort_shortfall": "mdi:alert-circle-outline",
}
BUFFER_VALUE_ICONS = {
    "buffer_target": "mdi:water-thermometer",
    "buffer_power": "mdi:heat-pump",
    "buffer_delivery": "mdi:radiator",
    "buffer_valid_until": "mdi:calendar-clock",
}


class BufferTarget(PlannerEntity, SensorEntity):
    """Expose the current buffer mode, charging ceiling or command expiry."""

    planning_group = "thermal"

    def __init__(self, coordinator, row, key):
        """Bind read-only attributes to the app-owned heating device identity."""
        label = {
            "buffer_mode": "Requested operating mode",
            "buffer_target": "Requested buffer temperature",
            "buffer_power": "Requested heat pump power",
            "buffer_delivery": "Requested buffer heat delivery",
            "buffer_valid_until": "Buffer plan valid until",
        }[key]
        super().__init__(coordinator, "thermal_" + row["id"], key, label)
        self.identity, self.key = row["id"], key
        self._attr_device_info.name = row["name"]
        if key == "buffer_target":
            self._attr_device_class = SensorDeviceClass.TEMPERATURE
            self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        elif key in ("buffer_power", "buffer_delivery"):
            self._attr_device_class = SensorDeviceClass.POWER
            self._attr_native_unit_of_measurement = UnitOfPower.WATT
        elif key == "buffer_valid_until":
            self._attr_device_class = SensorDeviceClass.TIMESTAMP

    @property
    def icon(self):
        """Select an icon for the buffer mode and distinguish its target, power, delivery and expiry values."""
        if self.key != "buffer_mode":
            return BUFFER_VALUE_ICONS.get(self.key)
        return BUFFER_MODE_ICONS.get(self.native_value, BUFFER_MODE_DEFAULT_ICON)

    @property
    def native_value(self):
        """Return the individual value from fresh, matching published evidence."""
        current = buffer_command(self.coordinator, self.identity)
        if current is None:
            return None
        mode, power, delivery, limit, until = current
        if self.key == "buffer_delivery":
            return delivery if mode == "use_buffer" else None
        if self.key == "buffer_power":
            return power
        if self.key == "buffer_mode":
            return mode
        if self.key == "buffer_valid_until":
            return until
        return limit if mode == "charge_buffer" else None

    @property
    def available(self):
        """Distinguish a withdrawn plan from every executable operating mode."""
        return self.native_value is not None


class RoomPreheatTarget(PlannerEntity, SensorEntity):
    """Expose a time-bounded room target for a user-owned automation."""

    planning_group = "thermal"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_icon = "mdi:home-thermometer-outline"
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator, row, key):
        """Preserve one virtual device identity per configured heating area."""
        super().__init__(coordinator, "thermal_" + row["id"], key, "Requested preheating target")
        self.identity = row["id"]
        self._attr_device_info.name = row["name"]

    @property
    def native_value(self):
        """Return the setpoint only within a current authorized heating interval."""
        request = room_command(self.coordinator, self.identity)
        return request[1] if request and request[0] else None

    @property
    def extra_state_attributes(self):
        """Identify the source and independent reference for a consuming automation."""
        row = next(
            (
                row
                for row in self.coordinator.thermal.get("climate_bindings", [])
                if row["id"] == self.identity
            ),
            {},
        )
        return {
            "heat_source": row.get("energy_entity"),
            "reference_thermostat": row.get("climate_entity"),
        }


class RoomHeatRequested(PlannerEntity, BinarySensorEntity):
    """Separate an explicit valid no-heat interval from loss of planning authority."""

    planning_group = "thermal"

    def __init__(self, coordinator, row, key):
        """Create the authorization indicator on the same virtual room device."""
        super().__init__(coordinator, "thermal_" + row["id"], key, "Room heating requested")
        self.identity = row["id"]
        self._attr_device_info.name = row["name"]

    @property
    def icon(self):
        """Distinguish requested room heating from an explicit no-heat interval."""
        request = self.is_on
        if request is None:
            return "mdi:help-circle-outline"
        return "mdi:radiator" if request else "mdi:radiator-off"

    @property
    def available(self):
        """Expose off only while Home Assistant can still verify a plan for this room."""
        return room_command(self.coordinator, self.identity) is not None

    @property
    def is_on(self):
        """Return explicit requested heat, off, or unknown."""
        request = room_command(self.coordinator, self.identity)
        return request[0] if request else None


class ThermalOperatingMode(PlannerEntity, SelectEntity):
    """Accept HA's observed operating mode for one shared physical heat source."""

    planning_group = "thermal"

    def __init__(self, coordinator, row, key):
        """Use a stable app-owned identity without changing or commanding the physical device."""
        super().__init__(coordinator, "thermal_" + row["id"], key, "Reported operating mode")
        self.identity = row["id"]
        self._attr_device_info.name = row["name"]
        self._attr_icon = "mdi:heat-pump"

    def row(self):
        """Find the current source projection, including current permitted applications."""
        return next(
            (
                row
                for row in self.coordinator.thermal.get("shared_sources", [])
                if row["id"] == self.identity
            ),
            {},
        )

    def mode_options(self):
        """Use readable names and disambiguate repeated labels without losing their identities."""
        modes = self.row().get("options", {})
        counts = Counter(modes.values())
        reserved = {MODE_UNKNOWN, *counts}
        options = {}
        for identity, name in modes.items():
            label = name
            if counts[name] > 1 or name == MODE_UNKNOWN:
                base = label = f"{name} ({identity})"
                suffix = 2
                while label in reserved or label in options:
                    label = f"{base} {suffix}"
                    suffix += 1
            options[label] = identity
        return options

    @property
    def available(self):
        """Reject contributions for a withdrawn virtual source."""
        return bool(self.row()) and not self.coordinator.closed

    @property
    def options(self):
        """Expose only the linked thermal applications and explicit unknown mode."""
        return [MODE_UNKNOWN, *self.mode_options()]

    @property
    def current_option(self):
        """Expose a fresh confirmed report without inventing a default application."""
        mode = self.row().get("mode")
        if not mode:
            return MODE_UNKNOWN
        age = (dt_util.utcnow() - timestamp(mode["observed_at"])).total_seconds()
        if not 0 <= age < MODE_VALIDITY_SECONDS:
            return MODE_UNKNOWN
        return next(
            (
                label
                for label, identity in self.mode_options().items()
                if identity == mode["application_id"]
            ),
            MODE_UNKNOWN,
        )

    async def async_select_option(self, option):
        """Report observed context through the same authenticated HA peer as boiler readings."""
        modes = self.mode_options()
        if not self.available or option not in (MODE_UNKNOWN, *modes):
            raise HomeAssistantError("Select an application linked to this heat source")
        try:
            await self.coordinator.client.request(
                "POST",
                "/v1/thermal/mode",
                {"meter": self.row()["meter"], "application_id": modes.get(option)},
            )
            await self.coordinator.sync()
        except (ClientError, TimeoutError, ValueError, KeyError) as error:
            raise HomeAssistantError("The app could not accept this thermal mode") from error


class ThermalEntity(PlannerEntity):
    """Read committed app-owned settings using one stable virtual-device identity."""

    planning_group = "thermal"

    def __init__(self, coordinator, row, key):
        """Bind the configured identity while preserving HA user-assigned device names."""
        super().__init__(coordinator, "thermal_" + row["id"], key, LABELS[key])
        self.identity, self.key = row["id"], key
        self._attr_device_info.name = row["name"]
        url = self._attr_device_info.configuration_url
        if url.endswith("/setup"):
            self._attr_device_info.configuration_url = (
                url[: -len("/setup")] + "/appliance-settings/thermal"
            )

    def row(self):
        """Read current metadata rather than retaining stale constructor configuration."""
        return next(
            (
                row
                for row in getattr(self.coordinator, "thermal", {}).get("devices", [])
                if row["id"] == self.identity
            ),
            {},
        )

    @property
    def available(self):
        """Retain configuration controls only while the app still owns this virtual device."""
        return bool(self.row()) and not self.coordinator.closed

    def measured(self):
        """Return an independently fresh local measurement cohort or unknown."""
        row = self.row()
        return reading(self.coordinator.hass, row, dt_util.utcnow()) if row else None

    def planned(self):
        """Expose the current planned interval only under an accepted matching plan revision."""
        if command(self.coordinator, self.identity) is None:
            return None
        now = dt_util.utcnow()
        return next(
            (
                step
                for step in self.row().get("planned", [])
                if timestamp(step["start"]) <= now < timestamp(step["end"])
            ),
            None,
        )

    async def intent(self, field, value):
        """Forward explicit intent and refresh only after the application accepts it durably."""
        if not self.available:
            raise HomeAssistantError("This thermal device is no longer configured")
        try:
            await self.coordinator.client.request(
                "POST",
                "/v1/thermal/intent",
                {"device_id": self.identity, "field": field, "value": value},
            )
            await self.coordinator.sync()
        except (ClientError, TimeoutError, ValueError, KeyError) as error:
            raise HomeAssistantError("The app could not accept this thermal request") from error


class ThermalSensor(ThermalEntity, SensorEntity):
    """Keep measured temperature, proposed power and forecast state visibly distinct."""

    def __init__(self, coordinator, row, key):
        """Set physical units, purpose icon and precision without rounding the underlying evidence."""
        super().__init__(coordinator, row, key)
        self._attr_icon = THERMAL_SENSOR_ICONS[key]
        self._attr_suggested_display_precision = 1
        if key in ("temperature", "predicted_temperature"):
            self._attr_device_class = SensorDeviceClass.TEMPERATURE
            self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        elif key == "planned_power":
            self._attr_device_class = SensorDeviceClass.POWER
            self._attr_native_unit_of_measurement = UnitOfPower.WATT
            self._attr_suggested_display_precision = 0
        else:
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR

    @property
    def native_value(self):
        """Withhold unavailable measurements and predictions instead of fabricating zero."""
        if self.key == "temperature":
            measured = self.measured()
            return measured["temperature_c"] if measured is not None else None
        requested = command(self.coordinator, self.identity)
        if self.key == "planned_power":
            return self.row()["heater_w"] if requested else 0 if requested is False else None
        planned = self.planned()
        if planned is None:
            return None
        return planned["end_c" if self.key == "predicted_temperature" else "shortfall_kwh"]

    @property
    def extra_state_attributes(self):
        """Expose correlated plan/configuration identities and the app's readiness explanation."""
        plan = self.coordinator.schedule.plan
        return {
            "plan_id": plan.plan_id if plan else None,
            "configuration_version": getattr(self.coordinator, "thermal", {}).get(
                "configuration_version"
            ),
            "issue": self.row().get("issue"),
        }


class ThermalHeating(ThermalEntity, BinarySensorEntity):
    """Separate virtual heating permission from fresh measured element activity."""

    @property
    def icon(self):
        """Use element and radiator icons to distinguish measured heat from virtual permission."""
        if self.key == "requested_heating":
            return "mdi:radiator" if self.is_on else "mdi:radiator-off"
        measured = self.is_on
        if measured is None:
            return "mdi:help-circle-outline"
        return "mdi:fire" if measured else "mdi:radiator-off"

    @property
    def is_on(self):
        """Withdraw permission immediately and avoid treating standby watts as element heating."""
        if self.key == "requested_heating":
            return command(self.coordinator, self.identity) is True
        measured = self.measured()
        if measured is None:
            return None
        return measured["power_w"] >= self.row()["heater_w"] * HEATING_POWER_FRACTION


class ThermalMinimum(ThermalEntity, NumberEntity):
    """A helper-free comfort intent. Temperature calculations stay in the application."""

    _attr_native_min_value = 0
    _attr_native_step = 0.1
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_icon = "mdi:water-thermometer"

    @property
    def native_max_value(self):
        """Respect the currently configured upper bound rather than caching a former rating."""
        return self.row().get("maximum_c", 0)

    @property
    def native_value(self):
        """Return only the committed minimum temperature."""
        return self.row().get("minimum_c")

    async def async_set_native_value(self, value):
        """Send the user's comfort change without optimistic local state."""
        await self.intent("minimum_c", value)


class ThermalEnabled(ThermalEntity, SwitchEntity):
    """Control planning participation without switching the physical heating element."""

    _attr_icon = "mdi:heat-pump-outline"

    @property
    def is_on(self):
        """Read the application-owned planning intent."""
        return self.row().get("enabled", False)

    async def async_turn_on(self, **kwargs):
        """Enable future thermal planning through the authenticated application boundary."""
        await self.intent("enabled", True)

    async def async_turn_off(self, **kwargs):
        """Withdraw planning intent. The user's automation owns physical fallback."""
        await self.intent("enabled", False)
