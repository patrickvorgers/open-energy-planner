"""Admit forecasts only when each record belongs to a distinct selected Energy source."""

import pytest

pytest.importorskip("homeassistant", reason="Real HA integration runs in the pinned container")

from custom_components.open_energy_planner.consumer_sensors import validate


@pytest.mark.parametrize(
    "second_source, valid",
    [("sensor.kitchen", True), ("sensor.living_room", False), ("sensor.unselected", False)],
)
def test_forecast_records_belong_to_distinct_selected_sources(second_source, valid):
    """A second selected meter owns its own forecast. Duplicated or foreign records fail closed."""
    selected = ("sensor.living_room", "sensor.kitchen")
    forecast = {
        "issued_at": "2026-10-25T10:00:00+00:00",
        "unit": "kWh",
        "model": "weekday-profile-v1",
        "steps": [],
    }
    document = {
        "selected": [{"entity_id": source, "weather_sensitive": False} for source in selected],
        "result": {
            "status": "active",
            "devices": [
                {"entity_id": source, "forecast": forecast}
                for source in (selected[0], second_source)
            ],
        },
    }
    if valid:
        assert validate(document) is document
    else:
        with pytest.raises(ValueError, match="Unexpected or duplicated consumer forecast"):
            validate(document)
