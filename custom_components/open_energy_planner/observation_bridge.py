"""Map the app's selected sources to in-process readings and plain wire reports."""

from dataclasses import asdict

from .measurement_sources import HomeAssistantMeasurementSource
from .measurements import Quantity, SourceBinding, battery_override_id
from .protocol import identifier


class ObservationBridge:
    """Bind one app source revision to selected in-process HA measurements and wire reports."""

    def __init__(self, states, document):
        """Validate source configuration and create an entry-local in-process reader."""
        if not isinstance(document, dict) or not isinstance(document.get("bindings"), list):
            raise TypeError("Invalid app measurement configuration")
        self.revision = identifier(document.get("revision"))
        self.bindings = tuple(
            SourceBinding(
                key=raw["key"],
                entity_id=raw["entity_id"],
                quantity=Quantity(raw["quantity"]),
                required=raw["required"],
                multiplier=raw["multiplier"],
                maximum_age_s=raw["maximum_age_s"],
                timestamp_attribute=raw["timestamp_attribute"],
            )
            for raw in document["bindings"]
        )
        if not self.bindings:
            raise ValueError("Invalid source count")
        self.source = HomeAssistantMeasurementSource(states)
        self.states = states
        island_binding = next(
            (binding for binding in self.bindings if binding.key == "grid.island_mode"),
            None,
        )
        self.island_entity = island_binding.entity_id if island_binding else None
        self.island_inverted = island_binding is not None and island_binding.multiplier == -1
        self.island_reading = None
        self.battery_override_sources = {
            battery_override_id(binding.key): binding.entity_id
            for binding in self.bindings
            if battery_override_id(binding.key)
        }
        if self.island_entity in self.battery_override_sources.values():
            raise ValueError(
                "Choose different Home Assistant entities for island mode and the battery time limit override."
            )
        self.battery_override_boundary = None
        self._battery_override_states = {
            entity: self._override_is_on(self.states.get(entity))
            for entity in self.battery_override_sources.values()
        }

    @staticmethod
    def _override_is_on(state):
        """Apply normal power only while the matching Home Assistant entity is on."""
        return state is not None and state.state == "on"

    def admits_battery_overrides(self, document):
        """Compare planned override authority with the local source before acknowledging commands."""
        active = sorted(
            identity
            for identity, entity in self.battery_override_sources.items()
            if self._override_is_on(self.states.get(entity))
        )
        if self.battery_override_sources and self.battery_override_boundary is None:
            return False
        return (
            document.get("battery_power_overrides", []) == active
            and document.get("battery_override_boundary") == self.battery_override_boundary
        )

    def observe_grid_mode(self, entity_id, now):
        """Record each confirmed transition before debounced observation transport."""
        if entity_id is None or entity_id != self.island_entity:
            return False
        state = self.states.get(entity_id)
        value = state.state if state is not None else None
        return self.record_grid_mode(value, now)

    def record_grid_mode(self, value, now):
        """Keep the last confirmed state through unavailable or repeated readings."""
        if value not in ("on", "off"):
            return False
        if self.island_inverted:
            value = "off" if value == "on" else "on"
        if self.island_reading and self.island_reading[0] == value:
            return False
        self.island_reading = value, now.isoformat()
        return True

    def admits_grid_mode(self, document):
        """Accept only plans frozen at the currently confirmed local grid boundary."""
        if self.island_entity is None:
            return True
        return bool(
            self.island_reading and document.get("grid_mode_boundary") == self.island_reading[1]
        )

    def required_entity_ready(self, entity_id, now):
        """Check only the changed entity against its current required bindings."""
        required = tuple(
            binding
            for binding in self.bindings
            if self._requires(binding.key, binding.required) and binding.entity_id == entity_id
        )
        return not required or self.source.read(required, now).ready

    def source_changed(self, entity_id, state, now):
        """Return whether a local event invalidates the previously installed commands."""
        if entity_id == self.island_entity:
            return self.record_grid_mode(state.state if state is not None else None, now)
        return self._observe_battery_override(
            entity_id, state, now
        ) or not self.required_entity_ready(entity_id, now)

    def _observe_battery_override(self, entity_id, state, now):
        """Keep the last effective transition even when later events coalesce into one report."""
        if entity_id not in self._battery_override_states:
            return False
        active = self._override_is_on(state)
        if active == self._battery_override_states[entity_id]:
            return False
        self._battery_override_states[entity_id] = active
        self.battery_override_boundary = now.isoformat()
        return True

    def _requires(self, key, required):
        """Keep battery measurements required while the disconnected grid may be unavailable."""
        island_mode = self.island_reading is not None and self.island_reading[0] == "on"
        return required and not (island_mode and key.startswith("grid."))

    def capture(self, now, *, location=None):
        """Return required-input readiness and a report retaining timestamp provenance.

        Args:
            now: Aware capture time used to check source freshness.
            location: Optional HA configuration with latitude, longitude and
                timezone keys. The app validates it for daylight bonus windows.
                None omits the location field.
        """
        self.observe_grid_mode(self.island_entity, now)
        batch = self.source.read(self.bindings, now)
        readings = []
        for reading in batch.readings:
            raw = asdict(reading)
            raw["observed_at"] = (
                self.island_reading[1]
                if reading.key == "grid.island_mode"
                else reading.observed_at.isoformat()
            )
            raw["reported_at"] = reading.reported_at.isoformat()
            readings.append(raw)
        document = {
            "config_revision": self.revision,
            "captured_at": batch.captured_at.isoformat(),
            "readings": readings,
            "issues": [asdict(issue) for issue in batch.issues],
        }
        if self.battery_override_sources:
            self.battery_override_boundary = self.battery_override_boundary or now.isoformat()
            document["battery_override_boundary"] = self.battery_override_boundary
        if location is not None:
            document["location"] = location
        ready = not any(self._requires(issue.key, issue.required) for issue in batch.issues)
        return ready, document
