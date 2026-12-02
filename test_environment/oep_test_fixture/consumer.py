"""Persistent forecast-only individual consumer for the designated HA laboratories."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import pairwise

from homeassistant.components.energy.data import async_get_manager
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import (
    statistics_during_period,
)
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .calculation.consumption import recorded_additions
from .calculation.recorder.history import quarter_start
from .history import import_fine
from .policy import PARTS_PER_QUARTER, QUARTER_MINUTES, QUARTER_WEIGHTS, STATISTIC_MINUTES

CONSUMER_HISTORY_DAYS = 35
CONSUMER_LOAD_SHARE = 0.2
CONSUMER_BASELINE_KWH = 100.0
CONSUMER_REFRESH_SECONDS = 30
SECONDS_PER_HOUR = 3600
CONSUMER_ENERGY_TOLERANCE_KWH = 0.00001
LOGGER = logging.getLogger(__name__)


def _register_consumer(hass, entry):
    """Register the forecast-only consumption meter on its labelled test device."""
    from . import DOMAIN

    physical = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "forecast_heat_pump")},
        name="Test heat pump",
        manufacturer="Simulated laboratory",
    )
    registry = er.async_get(hass)
    entity = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "forecast_heat_pump_energy",
        config_entry=entry,
        device_id=physical.id,
        suggested_object_id="oep_test_heat_pump_energy",
    ).entity_id
    return registry, entity


async def _consumer_history_anchor(hass, entry, end):
    """Retain the original consumer history start across fixture reloads."""
    store = Store(hass, 1, "oep_test_consumer." + entry.entry_id)
    saved = await store.async_load()
    if saved:
        return datetime.fromisoformat(saved["anchor"])
    anchor = end.replace(hour=0, minute=0) - timedelta(days=CONSUMER_HISTORY_DAYS)
    await store.async_save({"anchor": anchor.isoformat()})
    return anchor


async def _setup_consumer_devices(hass, entry):
    """Complete fixture setup before reading their measured histories."""
    from .balance import setup_balance
    from .dishwasher import setup_dishwasher, setup_laundry
    from .ev import setup_ev
    from .thermal import async_setup as setup_thermal

    await setup_dishwasher(hass, entry)
    await setup_laundry(hass, entry)
    await setup_ev(hass, entry)
    await setup_thermal(hass, entry)
    await setup_balance(hass, entry)


def simulated_device_power(hass):
    """Aggregate only the independent synthetic appliances' live power in watts."""
    from .dishwasher import laundry_extra, live_extra
    from .ev import live_extra as ev_extra
    from .thermal import live_extra as thermal_extra

    _, dishwasher_w = live_extra(hass)
    _, ev_power_w = ev_extra(hass)
    _, laundry_w = laundry_extra(hass)
    _, thermal_power_w = thermal_extra(hass)
    return dishwasher_w + ev_power_w + laundry_w + thermal_power_w


def _hourly_sums(rows, sources):
    """Index only the original cumulative sums returned by Recorder."""
    return {
        source: {
            row["start"]: row["sum"] for row in rows.get(source, []) if row.get("sum") is not None
        }
        for source in sources
    }


def _measured_household(roles, deltas):
    """Apply the existing sign of each physical source before removing appliance demand."""
    return sum(
        amount * (-1 if roles[source] in ("grid_export", "battery_charge") else 1)
        for source, amount in deltas.items()
        if source in roles
    )


def _consumer_fine_hour(start, total, energy):
    """Keep the original fine sample weighting and order for one measured hour."""
    fine = []
    for quarter, weight in enumerate(QUARTER_WEIGHTS):
        for part in range(PARTS_PER_QUARTER):
            total += energy * weight / len(QUARTER_WEIGHTS) / PARTS_PER_QUARTER
            fine.append(
                {
                    "start": start
                    + timedelta(minutes=quarter * QUARTER_MINUTES + part * STATISTIC_MINUTES),
                    "sum": total,
                    "state": total,
                }
            )
    return fine


def _controlled_meter_ids(registry, entry):
    """Select the fixture meters whose measured demand is excluded from consumer history."""
    from . import DOMAIN

    return {
        registered.entity_id
        for registered in er.async_entries_for_config_entry(registry, entry.entry_id)
        if registered.platform == DOMAIN and _is_controlled_meter(registered.unique_id)
    }


def _is_controlled_meter(unique_id):
    """Recognize the synthetic cycle meters excluded from consumer measurements."""
    if unique_id in ("dishwasher_energy", "boiler_energy"):
        return True
    return unique_id.startswith("ev_wallbox_") and unique_id.endswith("_energy")


def _laundry_meter_anchors(hass):
    """Allow only measured laundry usage after each fixture's retained start."""
    return {
        fixture["ids"]["energy"]: datetime.fromisoformat(fixture["data"]["anchor"]).timestamp()
        for key in ("oep_test_washing_machine", "oep_test_dryer")
        if (fixture := hass.data.get(key))
    }


@dataclass(frozen=True)
class _ConsumerEvidence:
    """Identify native household counters and the independent measured loads."""

    roles: dict
    controlled: set
    laundry: dict


def _valid_hourly_demand(evidence, deltas, laundry_series, interval):
    """Remove measured device use from a valid household interval."""
    minimum = min(deltas.values())
    if minimum < 0:
        return None, minimum < -CONSUMER_ENERGY_TOLERANCE_KWH
    household = _measured_household(evidence.roles, deltas)
    extra = recorded_additions(laundry_series, evidence.laundry, *interval)
    if extra is None:
        return None, False
    return household - (sum(deltas[source] for source in evidence.controlled) + extra), False


def _retained_consumer_history(entity, previous):
    """Keep the original archive intact when a grid repair is required."""
    if not previous:
        raise ValueError("Cannot preserve missing simulated consumer history")
    LOGGER.warning("Repair simulated grid balance before rebuilding consumer history")
    return [], [], {entity: previous[-1]}


def _complete_hour_deltas(series):
    """Yield the measured increment only between adjacent common hourly endpoints."""
    stamps = sorted(set.intersection(*(set(values) for values in series.values())))
    for before, after in pairwise(stamps):
        if after - before == SECONDS_PER_HOUR:
            yield (
                (before, after),
                {source: values[after] - values[before] for source, values in series.items()},
            )


def _build_measured_history(rows, entity, evidence):
    """Rebuild only complete hours and retain the whole archive on inconsistent evidence."""
    series = _hourly_sums(rows, (*evidence.roles, *evidence.controlled))
    laundry_series = _hourly_sums(rows, evidence.laundry)
    previous = [row["state"] for row in rows.get(entity, []) if row.get("state") is not None]
    hourly, fine, total = [], [], CONSUMER_BASELINE_KWH
    for interval, deltas in _complete_hour_deltas(series):
        household, degraded = _valid_hourly_demand(evidence, deltas, laundry_series, interval)
        if degraded and previous:
            LOGGER.warning("Repair simulated counter origins before rebuilding consumer history")
            return [], [], {entity: previous[-1]}
        if household is None:
            continue
        if household < 0:
            if household < -CONSUMER_ENERGY_TOLERANCE_KWH:
                return _retained_consumer_history(entity, previous)
            continue
        energy = household * CONSUMER_LOAD_SHARE
        start = datetime.fromtimestamp(interval[1], UTC)
        fine.extend(_consumer_fine_hour(start, total, energy))
        total += energy
        hourly.append({"start": start, "sum": total, "state": total})
    return hourly, fine, {entity: total}


async def setup_consumer(hass, entry):
    """Add only a labelled synthetic Energy consumer, preserving other devices and source history."""
    from . import quarter_energy

    registry, entity = _register_consumer(hass, entry)
    attributes = {
        "friendly_name": "Test heat pump energy",
        "unit_of_measurement": "kWh",
        "device_class": "energy",
        "state_class": "total_increasing",
        "synthetic": True,
    }
    manager = await async_get_manager(hass)
    consumers = list((manager.data or {}).get("device_consumption", []))
    if not any(item["stat_consumption"] == entity for item in consumers):
        await manager.async_update(
            {"device_consumption": [*consumers, {"stat_consumption": entity}]}
        )
    end = quarter_start(dt_util.utcnow())
    anchor = await _consumer_history_anchor(hass, entry, end)

    def sample(instant):
        """Measure a disjoint fraction of the existing conserved synthetic household demand."""
        values = quarter_energy(instant, include_dishwasher=False)
        household = (
            values["grid_import"]
            - values["grid_export"]
            + values["solar_roof"]
            + values["solar_garage"]
        )
        return {entity: household * CONSUMER_LOAD_SHARE}

    from .existing import channels

    await _setup_consumer_devices(hass, entry)

    roles = channels((manager.data or {}).get("energy_sources", []))
    controlled = _controlled_meter_ids(registry, entry)
    laundry = _laundry_meter_anchors(hass)
    evidence = _ConsumerEvidence(roles, controlled, laundry)

    def historical():
        """Derive only from complete valid measured household hours, preserving old offline gaps/resets."""
        rows = statistics_during_period(
            hass,
            anchor - timedelta(hours=1),
            end,
            {*roles, *controlled, *laundry, entity},
            "hour",
            {"energy": "kWh"},
            {"sum", "state"},
        )
        return _build_measured_history(rows, entity, evidence)

    hourly, fine, totals = await get_instance(hass).async_add_executor_job(historical)
    metadata = {
        "has_sum": True,
        "mean_type": StatisticMeanType.NONE,
        "name": attributes["friendly_name"],
        "source": "recorder",
        "statistic_id": entity,
        "unit_of_measurement": "kWh",
        "unit_class": "energy",
    }
    if hourly:
        await import_fine(hass, metadata, fine, hourly)
    cursor = end

    @callback
    def update(_now=None):
        """Advance the cumulative consumer on native quarter boundaries without affecting real devices."""
        nonlocal cursor
        boundary = quarter_start(dt_util.utcnow())
        while cursor < boundary:
            totals[entity] += sample(cursor)[entity]
            cursor += timedelta(minutes=QUARTER_MINUTES)
        hass.states.async_set(entity, totals[entity], attributes)

    update()
    entry.async_on_unload(
        async_track_time_interval(hass, update, timedelta(seconds=CONSUMER_REFRESH_SECONDS))
    )
