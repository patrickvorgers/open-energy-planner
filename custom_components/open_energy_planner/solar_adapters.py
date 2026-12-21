"""Read selected HA solar configuration through explicit, read-only provider adapters.

Adapters expose panel geometry and declared forecast configuration only. They
never forward credentials, infer physical wiring or modify the HA integration.
The registry is the sole provider-specific seam for future supported adapters.
"""

from hashlib import sha256
from math import isfinite

from homeassistant.config_entries import ConfigEntryState

from .catalogue_transfer import CATALOGUE_PAGE_BYTES
from .wire_limits import validate_projection_size

MAX_SOLAR_POWER_W = 10000000
MAX_SOLAR_TILT_DEGREES = 90
MAX_SOLAR_AZIMUTH_DEGREES = 360
MAX_SOLAR_PANEL_NAME_LENGTH = 200
WATTS_PER_KILOWATT = 1000
FORECAST_SOLAR_CONFIG_SCHEMA = (3, 1)
SOLCAST_DOMAIN = "solcast_solar"
SOLCAST_CONFIG_SCHEMA = (20, 1)
OPEN_METEO_DOMAIN = "open_meteo_solar_forecast"
OPEN_METEO_CONFIG_SCHEMA = (1, 1)


class _UnsupportedSolarSchema(ValueError):
    """Keep unknown configuration versions distinct from unreadable current settings."""


def _require_schema(entry, schema):
    """Require the exact HA config-entry schema proved by the provider's current flow."""
    if (entry.version, entry.minor_version) != schema:
        raise _UnsupportedSolarSchema("Unsupported solar configuration schema")


def _quantity(value, lower, upper):
    """Reject nonnumeric and unbounded provider settings without float overflow."""
    if type(value) not in (int, float) or not lower <= value <= upper or not isfinite(value):
        raise ValueError("Invalid solar configuration quantity")
    return float(value)


def _forecast_solar_panels(entry):
    """Read all planes with declared watt ratings and exact north-based azimuth."""
    planes = entry.get_subentries_of_type("plane")
    if not planes:
        raise ValueError("Incomplete solar panel configuration")
    if any(
        "azimuth_sensor" in plane.data or "declination_sensor" in plane.data for plane in planes
    ):
        raise ValueError(
            "Forecast.Solar sensor-driven angles do not represent fixed panel geometry"
        )
    panels = [
        {
            "panel_id": entry.entry_id + "." + plane.subentry_id,
            "name": entry.title if len(planes) == 1 and entry.title else plane.title,
            "capacity_w": _quantity(plane.data.get("modules_power"), 1, MAX_SOLAR_POWER_W),
            "azimuth": _quantity(plane.data.get("azimuth"), 0, MAX_SOLAR_AZIMUTH_DEGREES),
            "tilt": _quantity(plane.data.get("declination"), 0, MAX_SOLAR_TILT_DEGREES),
        }
        for plane in planes
    ]
    if any(
        not isinstance(panel["name"], str) or len(panel["name"]) > MAX_SOLAR_PANEL_NAME_LENGTH
        for panel in panels
    ):
        raise ValueError("Invalid solar panel name")
    return panels


def forecast_solar_configuration(entry):
    """Return the declared planes and the separate forecast-model inverter limit.

    Forecast.Solar stores module ratings in watts, tilt in degrees and azimuth
    clockwise from north. An inverter setting does not establish physical wiring.
    """
    _require_schema(entry, FORECAST_SOLAR_CONFIG_SCHEMA)
    panels = _forecast_solar_panels(entry)
    limit = entry.options.get("inverter_size")
    result = {
        "adapter": "forecast_solar",
        "entry_id": entry.entry_id,
        "panels": panels,
        "inverter_limit_w": (
            None
            if limit is None or type(limit) in (int, float) and limit == 0
            else _quantity(limit, 1, MAX_SOLAR_POWER_W)
        ),
    }
    validate_projection_size(result, CATALOGUE_PAGE_BYTES)
    return result


def _custom_configuration(entry, panels, inverter_limit):
    """Project only geometry and an optional aggregate forecast-model limit."""
    result = {
        "adapter": entry.domain,
        "entry_id": entry.entry_id,
        "panels": panels,
        "inverter_limit_w": inverter_limit,
    }
    validate_projection_size(result, CATALOGUE_PAGE_BYTES)
    return result


def solcast_coordinator(entry):
    """Read the loaded rooftop cache from the current Solcast schema."""
    _require_schema(entry, SOLCAST_CONFIG_SCHEMA)
    if entry.state is not ConfigEntryState.LOADED:
        raise ValueError("Solcast configuration unavailable")
    return entry.runtime_data.coordinator


def _solcast_site_index(rows):
    """Validate the rooftop cache shape and require unambiguous resource identities."""
    if not isinstance(rows, list):
        raise TypeError("Invalid Solcast rooftop collection")
    sites = {}
    for site in rows:
        resource_id = site["resource_id"]
        if not isinstance(resource_id, str) or not resource_id or resource_id in sites:
            raise ValueError("Invalid Solcast site identity")
        sites[resource_id] = site
    return sites


def _solcast_sites(api):
    """Read exactly the rooftop sites included in Solcast's combined forecast."""
    exclusions = api.options.exclude_sites
    if not isinstance(exclusions, (list, tuple)):
        raise TypeError("Invalid Solcast rooftop exclusion collection")
    if any(not isinstance(identity, str) or not identity for identity in exclusions):
        raise ValueError("Invalid Solcast site exclusion")
    sites = _solcast_site_index(api.sites)
    excluded = set(exclusions)
    selected = {identity: sites[identity] for identity in sorted(sites.keys() - excluded)}
    if not selected:
        raise ValueError("No included Solcast sites")
    return selected


def _solcast_panel(entry_id, resource_id, site):
    """Convert rooftop DC kWp to Wp and west-positive azimuth to compass degrees."""
    capacity = _quantity(
        site.get("capacity_dc"), 1 / WATTS_PER_KILOWATT, MAX_SOLAR_POWER_W / WATTS_PER_KILOWATT
    )
    azimuth = _quantity(site.get("azimuth"), -180, 180)
    return {
        "panel_id": entry_id + "." + sha256(resource_id.encode()).hexdigest(),
        "name": "",
        "capacity_w": capacity * WATTS_PER_KILOWATT,
        "azimuth": -azimuth % MAX_SOLAR_AZIMUTH_DEGREES,
        "tilt": _quantity(site.get("tilt"), 0, MAX_SOLAR_TILT_DEGREES),
    }


def solcast_configuration(entry):
    """Read cached rooftop geometry without projecting site IDs, names or per-key limits."""
    sites = _solcast_sites(solcast_coordinator(entry).solcast)
    panels = [
        _solcast_panel(entry.entry_id, resource_id, site) for resource_id, site in sites.items()
    ]
    return _custom_configuration(entry, panels, None)


def _array_values(value):
    """Read a scalar or the ordered list persisted by Open-Meteo's options flow."""
    return tuple(value) if isinstance(value, (list, tuple)) else (value,)


def _broadcast_array_option(value, count):
    """Follow Open-Meteo's scalar and one-element option broadcasting."""
    values = _array_values(value)
    if len(values) == 1:
        return values * count
    if len(values) != count:
        raise ValueError("Inconsistent Open-Meteo array settings")
    return values


def _open_meteo_panels(entry):
    """Read ordered fixed arrays with individually declared module power."""
    _require_schema(entry, OPEN_METEO_CONFIG_SCHEMA)
    options = entry.options
    capacities = _array_values(options.get("modules_power"))
    count = len(capacities)
    if not count:
        raise ValueError("No Open-Meteo arrays")
    _validate_open_meteo_array_count(entry, count)
    azimuths = _broadcast_array_option(options.get("azimuth"), count)
    tilts = _broadcast_array_option(options.get("declination"), count)
    return [
        {
            "panel_id": f"{entry.entry_id}.{index}",
            "name": "",
            "capacity_w": _quantity(capacity, 1, MAX_SOLAR_POWER_W),
            "azimuth": _quantity(azimuth, 0, MAX_SOLAR_AZIMUTH_DEGREES),
            "tilt": _quantity(tilt, 0, MAX_SOLAR_TILT_DEGREES),
        }
        for index, (capacity, azimuth, tilt) in enumerate(
            zip(capacities, azimuths, tilts, strict=True), start=1
        )
    ]


def _validate_open_meteo_array_count(entry, count):
    """Detect arrays implied by upstream settings without projecting their private values."""
    options = entry.options
    axes = ("latitude", "longitude")
    values = (
        *(options.get(axis, entry.data.get(axis)) for axis in axes),
        *(
            options.get(key)
            for key in (
                "efficiency_factor",
                "use_horizon",
                "partial_shading",
                "horizon_filepath",
                "max_snowcover_depth_cm",
            )
        ),
    )
    for value in values:
        _broadcast_array_option(value, count)
    if any(
        tracking != "none"
        for tracking in _broadcast_array_option(options.get("tracking", "none"), count)
    ):
        raise ValueError("Open-Meteo tracking does not represent fixed panel geometry")


def _open_meteo_limits(options, count):
    """Read shared and per-array W limits, keeping the upstream precedence."""
    shared = _quantity(options.get("inverter_power", 0), 0, MAX_SOLAR_POWER_W)
    individual = _broadcast_array_option(options.get("array_inverter_power", 0), count)
    return shared, tuple(_quantity(limit, 0, MAX_SOLAR_POWER_W) for limit in individual)


def open_meteo_configuration(entry):
    """Read fixed-array Wp and geometry, with a single model limit where representable."""
    panels = _open_meteo_panels(entry)
    shared, individual = _open_meteo_limits(entry.options, len(panels))
    # Any active per-array limit supersedes the shared limit. The wire contract
    # has no field for independent caps and must not imply a shared inverter.
    limit = (individual[0] if len(panels) == 1 else None) if any(individual) else shared
    return _custom_configuration(entry, panels, limit or None)


CONFIGURATION_ADAPTERS = {
    "forecast_solar": forecast_solar_configuration,
    SOLCAST_DOMAIN: solcast_configuration,
    OPEN_METEO_DOMAIN: open_meteo_configuration,
}


def _read_selected_providers(hass, selected):
    """Read every selected provider or return the first reason the group is unusable."""
    providers = []
    for entry_id in selected:
        entry = hass.config_entries.async_get_entry(entry_id)
        adapter = CONFIGURATION_ADAPTERS.get(entry.domain) if entry else None
        if adapter is None:
            return [], "solar_configuration_unsupported"
        try:
            providers.append(adapter(entry))
        except _UnsupportedSolarSchema:
            return [], "solar_configuration_unsupported"
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            return [], "solar_configuration_incomplete"
    return providers, None


def solar_configuration_suggestion(hass, source):
    """Normalize the selected forecasts for one Energy production meter.

    An unsupported, missing or malformed selected entry leaves the entire group
    incomplete. Importing a partial group would silently omit panel capacity.
    A supported adapter can be added without changing catalogue or browser code.
    """
    selected = source.get("config_entry_solar_forecast")
    result = {"entity_id": source["stat_energy_from"], "providers": [], "issue": None}
    if not selected:
        return {**result, "issue": "solar_configuration_not_available"}
    if (
        not isinstance(selected, list)
        or any(not isinstance(entry_id, str) for entry_id in selected)
        or len(set(selected)) != len(selected)
    ):
        return {**result, "issue": "solar_configuration_incomplete"}
    providers, issue = _read_selected_providers(hass, selected)
    if issue is not None:
        return {**result, "issue": issue}
    if (
        sum(panel["capacity_w"] for provider in providers for panel in provider["panels"])
        > MAX_SOLAR_POWER_W
    ):
        return {**result, "issue": "solar_configuration_incomplete"}
    complete = {**result, "providers": providers}
    try:
        validate_projection_size(complete, CATALOGUE_PAGE_BYTES)
    except ValueError:
        return {**result, "issue": "solar_configuration_incomplete"}
    return complete
