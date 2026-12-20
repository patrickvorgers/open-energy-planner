"""Validate thermal applications and derive one forecast membership per physical Energy meter."""

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from itertools import pairwise
from uuid import UUID

from open_energy_planner.appliances.sources import (
    replacement_selection,
    validate_membership,
)
from open_energy_planner.appliances.thermal.buffer import BUFFER_COP_ENTITIES, configured_buffer
from open_energy_planner.appliances.thermal.model import THERMAL_CONFIGURATION_BOUNDS, number
from open_energy_planner.home_assistant.names import source_name

MAXIMUM_PREHEATING_C = 3
MAXIMUM_SPACE_TEMPERATURE_C = 50
ROOM_HEATER_POWER_BOUNDS_W = (100, 12000)
MAX_APPLICATION_NAME_LENGTH = 160
METERED_HOUR = timedelta(hours=1)
UNKNOWN_MODE = "Select an application linked to this heat source"
INVALID_APPLICATION = "Invalid thermal application"
DUPLICATE_AREA = "Configure only one space heating application per Home Assistant area"
UNKNOWN_AREA = "Select an available Home Assistant area"
UNKNOWN_CLIMATE = "Select an available Home Assistant climate entity"
THERMOSTAT_REQUIRED = "Link a thermostat before allowing space heating schedules"
CONFLICTING_METER = "A thermal meter cannot also control an EV or appliance cycle"
UNKNOWN_METER = "Select consumers configured in Home Assistant Energy"
OVERLAPPING_METER = "Do not select overlapping upstream/downstream meters"
MISSING_UPSTREAM = "Upstream Energy meter is missing"


class ApplicationKind(StrEnum):
    """Distinguish area-based space heating from independently named hot water."""

    SPACE_HEATING = "space_heating"
    HOT_WATER = "hot_water"


def validate_shape(applications):
    """Check persisted application identities, local permissions and structural invariants."""
    if not isinstance(applications, list):
        raise TypeError(INVALID_APPLICATION)
    identities, areas = set(), set()
    for application in applications:
        _validate_application_fields(application)
        identity = application["id"]
        _validate_identity(identity, identities)
        identities.add(identity)
        if application["kind"] not in (ApplicationKind.SPACE_HEATING, ApplicationKind.HOT_WATER):
            raise ValueError(INVALID_APPLICATION)
        if not _valid_label(application["name"]):
            raise ValueError(INVALID_APPLICATION)
        _validate_sources(application["sources"], application["kind"])
        _validate_application_binding(application, areas)
        if "buffer" in application:
            _validate_buffer(application)


def _validate_application_fields(application):
    """Check durable fields, including the optional boolean island permission."""
    required = {"id", "kind", "name", "area_id", "climate_entity", "maximum_preheat_c", "sources"}
    if (
        not isinstance(application, dict)
        or set(application) - {"buffer", "allow_island_start"} != required
    ):
        raise ValueError(INVALID_APPLICATION)
    if type(application.get("allow_island_start", False)) is not bool:
        raise ValueError(INVALID_APPLICATION)


def _validate_buffer(application):
    """Keep the buffer subordinate to one independently metered space-heating source."""
    row = application["buffer"]
    sources = application["sources"]
    if application["kind"] != ApplicationKind.SPACE_HEATING or len(sources) != 1:
        raise ValueError(INVALID_APPLICATION)
    _validate_buffer_bindings(row)
    heater_w = sources[0].get("full_load_power_w")
    if row["enabled"] and not (sources[0]["allow_scheduling"] and heater_w):
        raise ValueError("Enable heating scheduling and enter full-load power first")
    number(row["volume_litres"], *THERMAL_CONFIGURATION_BOUNDS["volume_litres"])
    configured_buffer(row, row["minimum_c"], heater_w or 100)


def _validate_buffer_bindings(row):
    """Require the complete physical configuration and optional sensor identities."""
    required = {
        "temperature_entity",
        "volume_litres",
        "minimum_c",
        "maximum_c",
        "ambient_c",
        "loss_w_per_c",
        "delivery_w",
        "direct_cop",
        "charge_cop",
        "enabled",
    }
    if not isinstance(row, dict) or set(row) - BUFFER_COP_ENTITIES != required:
        raise ValueError(INVALID_APPLICATION)
    entities = ({"temperature_entity"} | BUFFER_COP_ENTITIES) & row.keys()
    if any(not valid_entity(row[field], "sensor") for field in entities):
        raise ValueError(INVALID_APPLICATION)
    if type(row["enabled"]) is not bool:
        raise ValueError(INVALID_APPLICATION)


def _validate_identity(identity, seen):
    """Require a unique canonical UUID before validating the application fields."""
    if not isinstance(identity, str) or str(UUID(identity)) != identity or identity in seen:
        raise ValueError(INVALID_APPLICATION)


def _valid_label(value):
    """Accept nonblank text within the application label length limit."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= MAX_APPLICATION_NAME_LENGTH
        and bool(value.strip())
    )


def _validate_sources(sources, kind):
    """Check unique meters, scheduling flags and optional full-load power."""
    if not isinstance(sources, list):
        raise TypeError(INVALID_APPLICATION)
    meters = set()
    for source in sources:
        _validate_meter_binding(source, meters)
        if "full_load_power_w" in source:
            _validate_full_load_power(source["full_load_power_w"], kind)
        meters.add(source["energy_entity"])


def _validate_meter_binding(source, seen):
    """Require one unique Energy sensor with an explicit scheduling permission."""
    if (
        not isinstance(source, dict)
        or source.keys() - {"full_load_power_w"} != {"energy_entity", "allow_scheduling"}
        or not valid_entity(source["energy_entity"], "sensor")
        or type(source["allow_scheduling"]) is not bool
        or source["energy_entity"] in seen
    ):
        raise ValueError(INVALID_APPLICATION)


def _validate_full_load_power(value, kind):
    """Only room sources accept full-load input, specified in whole watts."""
    if kind != ApplicationKind.SPACE_HEATING:
        raise ValueError(INVALID_APPLICATION)
    power = number(value, *ROOM_HEATER_POWER_BOUNDS_W)
    if not power.is_integer():
        raise ValueError("Heater power requires whole watts")


def _validate_application_binding(application, areas):
    """Validate area and thermostat bindings for the application's kind."""
    area, climate, preheat = (
        application[field] for field in ("area_id", "climate_entity", "maximum_preheat_c")
    )
    if application["kind"] != ApplicationKind.SPACE_HEATING:
        if any(value is not None for value in (area, climate, preheat)):
            raise ValueError(INVALID_APPLICATION)
        return
    if not _valid_label(area):
        raise ValueError(UNKNOWN_AREA)
    if area in areas:
        raise ValueError(DUPLICATE_AREA)
    areas.add(area)
    _validate_room_schedule(application["sources"], climate, preheat)


def _validate_room_schedule(sources, climate, preheat):
    """Require a valid thermostat and margin before admitting a heating schedule."""
    if climate is not None and not valid_entity(climate, "climate"):
        raise ValueError(UNKNOWN_CLIMATE)
    scheduled = any(source["allow_scheduling"] for source in sources)
    if scheduled and not climate:
        raise ValueError(THERMOSTAT_REQUIRED)
    if scheduled or preheat is not None:
        number(preheat, 0, MAXIMUM_PREHEATING_C)


def valid_entity(identity, domain):
    """Accept one bounded Home Assistant entity identity in the required domain."""
    if not isinstance(identity, str) or len(identity) > 127:
        return False
    actual, _, identifier = identity.partition(".")
    return actual == domain and identifier.isascii() and identifier.replace("_", "").isalnum()


def application_meters(configuration, kind=None):
    """Collect source identities across applications, collapsing shared meters."""
    return {
        source["energy_entity"]
        for application in configuration.get("applications", [])
        if kind is None or application["kind"] == kind
        for source in application["sources"]
    }


def validate_choices(configuration, previous, catalogue):
    """Validate new bindings while allowing retained HA sources to be temporarily unavailable."""
    areas = {row["id"] for row in catalogue.get("areas", [])}
    climates = {
        row["entity_id"]
        for row in catalogue.get("entities", [])
        if row["entity_id"].startswith("climate.")
    }
    thermometers = {
        row["entity_id"]
        for row in catalogue.get("entities", [])
        if row.get("device_class") == "temperature" and row.get("unit") in {"°C", "°F"}
    }
    cop_sensors = {
        row["entity_id"]
        for row in catalogue.get("entities", [])
        if row["entity_id"].startswith("sensor.") and row.get("unit") in (None, "")
    }
    old = {row["id"]: row for row in previous.get("applications", [])}
    for application in configuration.get("applications", []):
        saved = old.get(application["id"], {})
        area, climate = application["area_id"], application["climate_entity"]
        _validate_choice(area, saved.get("area_id"), areas, UNKNOWN_AREA)
        _validate_choice(climate, saved.get("climate_entity"), climates, UNKNOWN_CLIMATE)
        _validate_choice(
            application.get("buffer", {}).get("temperature_entity"),
            saved.get("buffer", {}).get("temperature_entity"),
            thermometers,
            "Select a temperature sensor or water heater",
        )
        for field in sorted(BUFFER_COP_ENTITIES):
            _validate_choice(
                application.get("buffer", {}).get(field),
                saved.get("buffer", {}).get(field),
                cop_sensors,
                "Select a unitless COP sensor",
            )


def _validate_choice(proposed, saved, available, error):
    """Check a changed Home Assistant binding against the current catalogue."""
    if proposed is not None and proposed != saved and proposed not in available:
        raise ValueError(error)


def forecast_selection(configuration, previous, consumers, occupied):
    """Reuse the ordinary individual forecast and preserve the household measurement boundary."""
    meters = application_meters(configuration)
    if meters & occupied:
        raise ValueError(CONFLICTING_METER)
    stores = configuration["stores"]
    # Unlinking a general heat source leaves it available as an ordinary forecast.
    # Removing a boiler retains that behavior only when another application uses its meter.
    requested = [*stores, *({"energy_entity": meter} for meter in meters)]
    detached = application_meters(previous) - {row["energy_entity"] for row in requested}
    options = consumers.options
    missing_detached = detached - {row["entity_id"] for row in options}
    selected = [row for row in consumers.selected if row["entity_id"] not in missing_detached]
    selection = replacement_selection(selected, previous["stores"], requested)
    weather_meters = application_meters(configuration, ApplicationKind.SPACE_HEATING)
    selection = [
        {**row, "weather_sensitive": True} if row["entity_id"] in weather_meters else row
        for row in selection
    ]
    validate_membership(selection, options)
    return selection


def application_documents(configuration, catalogue):
    """Show the latest area and source names while retaining unavailable saved bindings."""
    metadata = {row["entity_id"]: row for row in catalogue.get("entities", [])}
    areas = {row["id"]: row["name"] for row in catalogue.get("areas", [])}
    result = []
    for application in configuration.get("applications", []):
        result.append(
            {
                **application,
                "name": areas.get(application["area_id"], application["name"]),
                "sources": [
                    {
                        **source,
                        "name": source_name(
                            metadata.get(source["energy_entity"], {}), source["energy_entity"]
                        ),
                    }
                    for source in application["sources"]
                ],
            }
        )
    return result


def shared_sources(applications):
    """Project each physical meter used in multiple applications with its permitted modes."""
    by_meter = {}
    for application in applications:
        for source in application["sources"]:
            meter = source["energy_entity"]
            row = by_meter.setdefault(
                meter, {"meter": meter, "name": source["name"], "options": []}
            )
            row["options"].append({"id": application["id"], "name": application["name"]})
    return {meter: row for meter, row in by_meter.items() if len(row["options"]) > 1}


def _ordered_mode_reports(samples):
    """Sort valid timezone-aware mode reports by time, skipping malformed reports."""
    reports = []
    for sample in samples:
        try:
            reported = datetime.fromisoformat(sample["observed_at"])
            if reported.utcoffset() is not None:
                reports.append((reported, sample["application_id"]))
        except (KeyError, TypeError, ValueError):
            continue
    reports.sort(key=lambda report: report[0])
    return reports


@dataclass(frozen=True)
class AttributionRequest:
    """History, reports and validity window used to attribute one meter's metered hours."""

    history: object
    samples: object
    linked_ids: object
    start: datetime
    validity: timedelta
    limit_to_retained: bool = False


def attribute_history(request):
    """Allocate a complete metered hour only when fresh reports agree throughout it."""
    reports = _ordered_mode_reports(request.samples)
    times = [reported for reported, _application in reports]
    totals = {identity: 0.0 for identity in request.linked_ids}
    unknown = 0.0
    retained_from = _retained_window_start(request.start, times, request.limit_to_retained)
    start = retained_from if retained_from is not None else request.start
    for beginning, usage in _metered_application_hours(request.history.hours, start):
        assigned = _complete_hour_mode((reports, times), totals, beginning, request.validity)
        if assigned is None:
            unknown += usage
        else:
            totals[assigned] += usage
    result = {"applications_kwh": totals, "unknown_kwh": unknown}
    if retained_from is not None:
        result["retained_from"] = retained_from.isoformat()
    return result


def _metered_application_hours(endpoints, start):
    """Yield the non-negative usage of contiguous hours inside the attribution window."""
    for before, after in pairwise(endpoints):
        if before.start + METERED_HOUR != after.start or after.start < start:
            continue
        # HA's hourly cumulative sum is the endpoint of the labelled hour.
        usage = after.total_kwh - before.total_kwh
        if usage < 0:
            continue
        yield after.start, usage


def _retained_window_start(start, times, limit_to_retained):
    """Start at the first whole UTC hour covered by the retained mode reports."""
    if not limit_to_retained or not times or times[0] <= start:
        return None
    oldest = times[0].astimezone(UTC)
    hour = oldest.replace(minute=0, second=0, microsecond=0)
    return hour if hour == oldest else hour + METERED_HOUR


def _complete_hour_mode(timeline, linked_ids, beginning, validity):
    """Find the one linked mode that continuously covers a metered hour."""
    reports, times = timeline
    ending = beginning + METERED_HOUR
    index = bisect_right(times, beginning) - 1
    if index < 0:
        return None
    observation, mode = reports[index]
    if mode not in linked_ids or observation + validity < beginning:
        return None
    for reported, observed_mode in reports[index + 1 : bisect_left(times, ending)]:
        if reported > observation + validity or observed_mode != mode:
            return None
        observation = reported
    return mode if observation + validity >= ending else None
