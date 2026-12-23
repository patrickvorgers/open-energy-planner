"""Map the app's selected sources to in-process readings and plain wire reports."""

from dataclasses import asdict

from .measurement_sources import HomeAssistantMeasurementSource
from .measurements import Quantity, SourceBinding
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
            (binding for binding in self.bindings if binding.quantity == Quantity.BINARY),
            None,
        )
        self.island_entity = island_binding.entity_id if island_binding else None
        self.island_inverted = island_binding is not None and island_binding.multiplier == -1
        self.island_reading = None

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
        return not self.required_entity_ready(entity_id, now)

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
        if location is not None:
            document["location"] = location
        ready = not any(self._requires(issue.key, issue.required) for issue in batch.issues)
        return ready, document
