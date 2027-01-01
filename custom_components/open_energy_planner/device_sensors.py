"""Capability-driven virtual sensors. Every value remains a proposed command for user automations."""

from math import floor

from homeassistant.components import persistent_notification
from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.energy import data as energy_data
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import PERCENTAGE, UnitOfPower
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util.dt import utcnow

from .battery_dispatch import CHARGE_SOURCES, DISCHARGE_DESTINATIONS, OBJECTIVES
from .configuration_sensors import DeviceProperty, property_values
from .const import projection_id
from .entity import PlannerEntity, source_device_name
from .measurement_sources import FULL_SOC_PERCENT, HomeAssistantMeasurementSource
from .measurements import Quantity, SourceBinding
from .subentries import add_grouped_entities, retire_empty_groups


class DeviceCommand(PlannerEntity):
    """Share current-command availability and virtual-device identity across entity platforms."""

    def __init__(self, coordinator, device, key, name):
        """Bind the command entity to the source device and its stable key."""
        super().__init__(coordinator, "unit_" + device["id"], key, name)
        self.device_id, self.kind, self.key = device["id"], device["kind"], key
        self.planning_group = self.kind
        self._attr_device_info.name = device.get("name", device["id"])

    def command(self):
        """Read only the currently active complete plan. Disconnection does not invent a fallback target."""
        command = self.coordinator.projection.command
        return (
            next(
                (
                    device_item
                    for device_item in command.devices
                    if device_item.device_id == self.device_id and device_item.kind == self.kind
                ),
                None,
            )
            if command
            else None
        )

    @property
    def available(self):
        """Keep stale/expired/paused or removed capabilities unavailable to physical automations."""
        return self.command() is not None and any(
            device_item["id"] == self.device_id and device_item["kind"] == self.kind
            for device_item in self.coordinator.devices or []
        )


class SolarProductionPermitted(DeviceCommand, BinarySensorEntity):
    """Expose the current controllable solar production recommendation as a binary state."""

    def __init__(self, coordinator, device):
        """Use the same virtual device as the existing solar command sensor."""
        super().__init__(coordinator, device, "enabled", "Production permitted")

    @property
    def icon(self):
        """Show permitted production and curtailment with distinct solar icons."""
        return "mdi:solar-power" if self.is_on else "mdi:solar-power-variant-outline"

    @property
    def is_on(self):
        """Return the requested permission, with no state if a current command is absent."""
        command = self.command()
        return command.enabled if command is not None else None


class DeviceTarget(DeviceCommand, SensorEntity):
    """Expose the existing battery targets and solar enum to Home Assistant automations."""

    def __init__(self, coordinator, device, key):
        """Preserve the existing target names, units and enum states."""
        name = {"power": "Power target", "mode": "Control mode", "enabled": "Enabled target"}[key]
        super().__init__(coordinator, device, key, name)
        if key == "power":
            self._attr_device_class = SensorDeviceClass.POWER
            self._attr_native_unit_of_measurement = UnitOfPower.WATT
            self._attr_suggested_display_precision = 0
        else:
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_translation_key = "battery_mode" if key == "mode" else "solar_enabled"
            self._attr_options = (
                ["fixed_power", "dynamic_power", "follow_grid_target"]
                if key == "mode"
                else ["on", "off"]
            )

    @property
    def icon(self):
        """Show battery target direction while translated mode and solar targets keep icon resources."""
        if self.key != "power" or self.kind != "battery":
            return None
        value = self.native_value
        if value is None:
            return None
        if value > 0:
            return "mdi:battery-minus"
        if value < 0:
            return "mdi:battery-plus"
        return "mdi:battery-outline"

    @property
    def options(self):
        """Only show the public battery modes used by the current command format."""
        command = self.command() if self.key == "mode" else None
        if command is not None and command.dispatch is not None:
            return ["fixed_power", "dynamic_power"]
        return super().options

    @property
    def native_value(self):
        """Return a whole DC-watt battery target or a PV enable proposal without driving equipment."""
        command = self.command()
        if command is None:
            return None
        if self.key == "mode":
            return command.automation_mode
        if (
            self.key == "power"
            and command.dispatch is not None
            and command.automation_mode == "dynamic_power"
        ):
            return 0
        return (
            command.automation_power_w
            if self.kind == "battery"
            else "on"
            if command.enabled
            else "off"
        )

    @property
    def extra_state_attributes(self):
        """Publish command interpretation without retriggering unchanged targets for a new plan ID."""
        command = self.command()
        if self.kind == "solar":
            return {
                "mode": "on_off",
                "applicable": command is not None,
                "grid_device": None,
                "measurement_side": "solar_production",
            }

        return self._battery_attributes(command)

    def _battery_attributes(self, command):
        """Describe which battery target applies and which local signal it follows."""
        attributes = {"measurement_side": "battery_terminal_dc", "grid_device": None}
        if command is None:
            return {**attributes, "mode": None, "applicable": False}
        mode = command.automation_mode
        attributes.update(mode=mode, applicable=self.key != "power" or mode == "fixed_power")
        if command.objective == "follow_grid_target":
            attributes["grid_device"] = "grid"
        if command.solar_surplus:
            attributes["solar_surplus"] = True
        return attributes


_BATTERY_DISPATCH_SENSORS = {
    "objective": (*OBJECTIVES, "not_applicable"),
    "charge_source": CHARGE_SOURCES,
    "discharge_destination": DISCHARGE_DESTINATIONS,
    "charge_limit_w": None,
    "discharge_limit_w": None,
}


class BatteryDispatchSensor(DeviceCommand, SensorEntity):
    """Expose battery permissions and directional limits as individual sensors."""

    def __init__(self, coordinator, device, key):
        """Bind the existing battery identity and choose the matching HA sensor type."""
        options = _BATTERY_DISPATCH_SENSORS[key]
        super().__init__(coordinator, device, key, None)
        del self._attr_name
        self._attr_translation_key = key
        if options is not None:
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = list(options)
        else:
            self._attr_device_class = SensorDeviceClass.POWER
            self._attr_native_unit_of_measurement = UnitOfPower.WATT
            self._attr_suggested_display_precision = 0

    def _dispatch(self):
        """Read permissions while the command remains valid."""
        command = self.command()
        if command is None or self.coordinator.schedule.command_window(utcnow(), command) is None:
            return None
        return command.dispatch

    @property
    def available(self):
        """Withdraw the sensor value when the admitted command expires."""
        return super().available and self._dispatch() is not None

    @property
    def native_value(self):
        """Read this sensor's field from the current battery dispatch."""
        dispatch = self._dispatch()
        if dispatch is None:
            return None
        if self.key == "objective":
            return dispatch.objective or "not_applicable"
        return getattr(dispatch, self.key)


class PlannedBatterySoc(DeviceCommand, SensorEntity):
    """Expose the accepted battery forecast without adding equipment control."""

    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_icon = "mdi:battery-sync"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_suggested_display_precision = 1
    _unrecorded_attributes = frozenset({"forecast"})

    def __init__(self, coordinator, device):
        """Register a stable forecast entity on the existing virtual battery."""
        super().__init__(coordinator, device, "planned_soc", "Planned state of charge")

    @property
    def available(self):
        """Require current battery commands and matching optional forecast evidence."""
        return super().available and self._forecast_and_index() is not None

    def _forecast_and_index(self):
        """Read the chart and its current index from the same accepted plan."""
        plan = self.coordinator.schedule.plan
        index = self.coordinator.projection.battery_soc_index
        if index is None or plan is None:
            return None
        forecast = plan.battery_soc
        return (forecast, index) if self.device_id in forecast.percent else None

    @property
    def native_value(self):
        """Return the stored percentage forecast at the end of the current interval."""
        current = self._forecast_and_index()
        if current is None:
            return None
        forecast, index = current
        return forecast.percent[self.device_id][index]

    @property
    def extra_state_attributes(self):
        """Expose current grid intent and live chart points without recording the whole series."""
        current = self._forecast_and_index()
        if current is None:
            return None
        forecast, _ = current
        return {
            "zero_on_meter_requested": self.coordinator.projection.command.grid_control_mode
            == "zero_grid",
            "forecast": [
                {"end": end.isoformat(), "soc": percent, "zero_on_meter_requested": zero_grid}
                for end, percent, zero_grid in zip(
                    forecast.ends, forecast.percent[self.device_id], forecast.zero_grid, strict=True
                )
            ],
        }


class DeviceConfiguration(PlannerEntity, SensorEntity):
    """Keep confirmed device properties readable even while commands are paused or unavailable."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_translation_key = "setup_status"

    def __init__(self, coordinator, device, key="setup_status"):
        """Use a stable device identity without publishing a physical control or fabricated measurement."""
        super().__init__(
            coordinator,
            "unit_" + device["id"],
            key,
            "Reserve status" if key == "reserve_status" else "Setup status",
        )
        self.key = key
        self._attr_translation_key = key
        self._attr_options = (
            ["measurement_unavailable", "reserve_satisfied", "recovery_required", "below_reserve"]
            if key == "reserve_status"
            else ["configured", "setup_required"]
        )
        self.device_id, self.kind = device["id"], device["kind"]
        self.planning_group = self.kind
        self._attr_device_info.name = device.get("name", device["id"])

    def definition(self):
        """Read the latest configuration rather than retaining properties from entity creation."""
        return next(
            (
                device_item
                for device_item in self.coordinator.devices or []
                if device_item["id"] == self.device_id
            ),
            None,
        )

    @property
    def available(self):
        """Remain readable without a plan. A removed device has no current definition."""
        return self.definition() is not None

    @property
    def native_value(self):
        """Expose app-derived reserve need or distinguish confirmed ratings from incomplete setup."""
        if self.key == "reserve_status":
            return (self.definition() or {}).get("reserve_status", "measurement_unavailable")
        return (
            "configured" if (self.definition() or {}).get("configured", True) else "setup_required"
        )

    @property
    def extra_state_attributes(self):
        """Link device status to its authoritative Energy meter without bundling property values."""
        device = self.definition() or {}
        return {"energy_entity": device.get("energy_entity")}


_BATTERY_LIMIT_SENSORS = {
    "effective_charge_limit": "charge",
    "effective_discharge_limit": "discharge",
}


class BatteryPowerLimit(PlannerEntity, SensorEntity):
    """Expose the current whole DC-watt limit independently of the active plan."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_suggested_display_precision = 0
    _attr_available = False
    planning_group = "battery"
    kind = "battery"

    def __init__(self, coordinator, device, key):
        """Keep entity identity stable when settings or the physical SoC source change."""
        self.direction = _BATTERY_LIMIT_SENSORS[key]
        super().__init__(coordinator, "unit_" + device["id"], key, None)
        # Home Assistant resolves the translated entity name only when no explicit name is set.
        del self._attr_name
        self._attr_translation_key = key
        self.device_id = device["id"]
        self._attr_device_info.name = device.get("name", self.device_id)
        self._binding = None
        self._cancel_source = None

    def definition(self):
        """Read the latest admitted catalogue entry for this battery."""
        return next(
            (
                device
                for device in self.coordinator.devices or ()
                if device["id"] == self.device_id and "soc_power_limits" in device
            ),
            None,
        )

    async def async_added_to_hass(self):
        """Follow both SoC events and catalogue changes without waiting for planning."""
        self.async_on_remove(self.coordinator.subscribe(self._catalogue_changed))
        self.async_on_remove(self._unsubscribe_source)
        self._update_limit()

    @callback
    def _catalogue_changed(self):
        """Refresh limits after settings, binding or availability changes."""
        self._update_limit()
        self.async_write_ha_state()

    @callback
    def _bind_source(self, entity_id):
        """Subscribe once per configured physical SoC entity."""
        if self._binding and self._binding.entity_id == entity_id:
            return
        self._unsubscribe_source()
        if entity_id is not None:
            self._binding = SourceBinding("battery.soc", entity_id, Quantity.SOC)
            self._cancel_source = async_track_state_change_event(
                self.hass, [entity_id], self._source_changed
            )

    @callback
    def _unsubscribe_source(self):
        """Remove the previous physical subscription during rebinding or removal."""
        if self._cancel_source is not None:
            self._cancel_source()
            self._cancel_source = None
        self._binding = None

    @callback
    def _source_changed(self, _event):
        """Publish the new limit immediately after the physical SoC changes."""
        self._catalogue_changed()

    @callback
    def _update_limit(self):
        """Compute availability and the limit from one normalized SoC read."""
        device = self.definition()
        self._bind_source(device["configuration"]["soc_entity"] if device else None)
        value = self._read_limit(device) if device else None
        self._attr_native_value = value
        self._attr_available = value is not None

    def _read_limit(self, device):
        """Read the selected entity without substituting a rating for invalid SoC."""
        measurement = HomeAssistantMeasurementSource(self.hass.states).read(
            (self._binding,), utcnow()
        )
        if not measurement.ready or not measurement.readings:
            return None
        return _effective_battery_limit(device, self.direction, measurement.readings[0].value)

    @property
    def extra_state_attributes(self):
        """Identify the terminal measurement boundary for consumer automations."""
        return {"measurement_side": "battery_terminal_dc"}


def _effective_battery_limit(device, direction, soc):
    """Apply the app's directional bands, rounding down to executable whole watts."""
    configuration = device["configuration"]
    charging = direction == "charge"
    if _outside_battery_window(configuration, soc, charging=charging):
        return 0
    powers = (
        point["power_w"]
        for point in device["soc_power_limits"][direction]
        if _soc_limit_applies(soc, point["soc_percent"], charging=charging)
    )
    return floor(min(powers, default=configuration[f"{direction}_limit_w"]))


def _outside_battery_window(configuration, soc, *, charging):
    """Block power further toward the battery's configured charge ceiling or reserve."""
    if charging:
        return soc >= configuration.get("maximum_soc", FULL_SOC_PERCENT)
    return soc <= configuration.get("minimum_soc", 0)


def _soc_limit_applies(soc, threshold, *, charging):
    """Select the tighter band at a threshold in either direction."""
    return soc >= threshold if charging else soc <= threshold


def _solar_command_allowed(device: dict) -> bool:
    """Only configured solar sources with on/off curtailment can expose a command."""
    return device.get("configured", True) and device.get("can_curtail", True)


def _capability_keys(device: dict) -> list[str]:
    """List available diagnostics and the confirmed device's command capabilities."""
    keys = ["config_" + key for key in property_values(device)]
    kind = device["kind"]
    if kind == "grid":
        return keys

    keys.append("setup_status")
    if kind == "battery":
        keys.extend(_battery_sensor_keys(device))
    elif _solar_command_allowed(device):
        keys.append("enabled")
    return keys


def _battery_sensor_keys(device):
    """Keep setup diagnostics and add commands and limits only for configured batteries."""
    if not device.get("configured", True):
        return ["reserve_status"]
    keys = ["reserve_status", "power", "mode", "planned_soc", *_BATTERY_DISPATCH_SENSORS]
    if "soc_power_limits" in device:
        keys.extend(_BATTERY_LIMIT_SENSORS)
    return keys


def _device_sensor(coordinator, device: dict, key: str) -> PlannerEntity:
    """Use the sensor class that owns the requested capability's state and attributes."""
    if key in ("setup_status", "reserve_status"):
        return DeviceConfiguration(coordinator, device, key)
    if key.startswith("config_"):
        return DeviceProperty(coordinator, device, key.removeprefix("config_"))
    if key == "planned_soc":
        return PlannedBatterySoc(coordinator, device)
    if key in _BATTERY_LIMIT_SENSORS:
        return BatteryPowerLimit(coordinator, device, key)
    if key in _BATTERY_DISPATCH_SENSORS:
        return BatteryDispatchSensor(coordinator, device, key)
    return DeviceTarget(coordinator, device, key)


async def register_devices(hass, entry, async_add_entities, *, domain="sensor"):
    """Add/remove entity capabilities as the app-owned catalogue changes, using stable IDs and subscriptions."""
    coordinator = entry.runtime_data
    energy = await energy_data.async_get_manager(hass)
    entities = {}
    pending = {}

    async def remove(identity, entity):
        """Remove a withdrawn capability instead of leaving a silent stale command entity behind."""
        try:
            if entity.hass is not None:
                await entity.async_remove()
            registry = er.async_get(hass)
            entity_id = registry.async_get_entity_id(
                domain, "open_energy_planner", entity.unique_id
            )
            if entity_id:
                device_id = registry.async_get(entity_id).device_id
                registry.async_remove(entity_id)
                if device_id and not er.async_entries_for_device(registry, device_id):
                    dr.async_get(hass).async_remove_device(device_id)
                if identity[1] in ("power", "mode", "enabled"):
                    persistent_notification.async_create(
                        hass,
                        f"The virtual command entity {entity_id} was removed because its configured capability was withdrawn. Check automations that refer to it.",
                        title="Open Energy Planner configuration changed",
                        notification_id=f"oep_capability_{entry.entry_id}_{identity}",
                    )
        finally:
            restored_while_pending = pending.pop(identity)
            retire_empty_groups(coordinator)
        if restored_while_pending:
            update()

    def named_definitions():
        """Use Energy source names and include the grid's separate diagnostic definition."""
        definitions = [
            {
                **device,
                "name": source_device_name(
                    hass, device, (energy.data or {}).get("energy_sources", ())
                ),
            }
            for device in coordinator.devices or []
        ]
        if coordinator.grid_configuration:
            definitions.append(
                {
                    "id": "grid",
                    "kind": "grid",
                    "name": "Grid",
                    "configuration": coordinator.grid_configuration,
                }
            )
        return definitions

    def configured_capabilities():
        """Resolve current capability identities and refresh existing virtual device names."""
        configured = {}
        for device in named_definitions():
            if domain == "binary_sensor":
                if device["kind"] == "solar" and _solar_command_allowed(device):
                    configured[("unit_" + device["id"], "enabled")] = device
                continue
            identity = "grid" if device["kind"] == "grid" else "unit_" + device["id"]
            devices = dr.async_get(hass)
            registered = devices.async_get_device_by_identifier(
                ("open_energy_planner", f"{projection_id(entry)}_{identity}"), entry.entry_id
            )
            if registered and registered.name != device["name"]:
                devices.async_update_device(registered.id, name=device["name"])
            configured.update({(identity, key): device for key in _capability_keys(device)})
        return configured

    def remove_legacy_battery():
        """Retire the old shared battery identities once the device catalogue is known."""
        if coordinator.devices is None:
            return
        registry = er.async_get(hass)
        for key in ("mode", "power"):
            legacy = registry.async_get_entity_id(
                "sensor", "open_energy_planner", f"{entry.entry_id}_battery_{key}"
            )
            if legacy:
                registry.async_remove(legacy)
        devices = dr.async_get(hass)
        legacy_device = devices.async_get_device_by_identifier(
            ("open_energy_planner", f"{entry.entry_id}_battery"), entry.entry_id
        )
        if legacy_device and not er.async_entries_for_device(registry, legacy_device.id):
            devices.async_remove_device(legacy_device.id)

    def remove_withdrawn(configured):
        """Schedule removal when a device no longer offers the same command capability."""
        for identity, entity in list(entities.items()):
            if identity not in configured or configured[identity]["kind"] != entity.kind:
                entities.pop(identity)
                pending[identity] = False
                entry.async_create_task(
                    hass, remove(identity, entity), "Remove withdrawn OEP target"
                )

    @callback
    def update():
        """Reconcile only capability identities. Unchanged targets do not recreate entities."""
        configured = configured_capabilities()
        if domain == "sensor":
            remove_legacy_battery()
        remove_withdrawn(configured)
        added = []
        for identity, device in configured.items():
            if identity in pending:
                pending[identity] = True
                continue
            if identity in entities:
                continue
            entity = (
                SolarProductionPermitted(coordinator, device)
                if domain == "binary_sensor"
                else _device_sensor(coordinator, device, identity[1])
            )
            entities[identity] = entity
            added.append(entity)
        if added:
            add_grouped_entities(coordinator, async_add_entities, added)

    entry.async_on_unload(coordinator.subscribe(update))
    update()
