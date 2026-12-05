"""Laboratory-only HA meters and seed history. Never controls or discovers physical equipment."""

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta

from homeassistant.components.energy.data import async_get_manager
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.core import CoreState, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .calculation.energy import quarter_energy
from .calculation.recorder.history import quarter_start, rows
from .grid import GRID_ROLES, GridMeterInputs, net_grid_power, prepare_grid
from .history import import_fine
from .policy import DOMAIN, ENERGY, FINE_HISTORY_VERSION, QUARTER_MINUTES


async def async_setup(hass, config):
    """Import one persistent test-only entry from the dedicated laboratory YAML."""
    if DOMAIN not in config:
        return True
    hass.async_create_task(
        hass.config_entries.flow.async_init(DOMAIN, context={"source": "import"}, data={})
    )
    return True


async def async_setup_entry(hass, entry):
    """Register simulated meters, seed Recorder once and refresh readings without executing any service."""
    if hass.state is not CoreState.running:

        @callback
        def after_start(_event):
            """Keep Recorder-dependent consumer initialization outside the HA bootstrap task set."""
            task = hass.async_create_background_task(
                async_setup_entry(hass, entry), "OEP laboratory initialization"
            )
            entry.async_on_unload(task.cancel)

        entry.async_on_unload(async_at_started(hass, after_start))
        return True
    if entry.data.get("existing_energy"):
        from .existing import async_setup_existing

        return await async_setup_existing(hass, entry)
    store = Store(hass, 1, "oep_test_fixture")
    saved = await store.async_load()
    now = dt_util.utcnow()
    anchor = (
        datetime.fromisoformat(saved["anchor"])
        if saved
        else now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=32)
    )
    meters = _register_meters(hass, entry)
    ids, specs = meters
    end = quarter_start(now)
    history, fine_history, totals = rows(anchor, end, dict.fromkeys(ENERGY, 1000.0), quarter_energy)
    from .balance import declare_sources

    declare_sources(
        hass,
        entry,
        {ids[key]: "solar" if key.startswith("solar_") else key for key in ENERGY},
        lambda instant: {
            ids[key]: value for key, value in quarter_energy(instant).items() if key in ENERGY
        },
    )
    await _refresh_energy_sources(hass, ids)
    seed = _MeterHistory(store, saved, anchor, history, fine_history)
    await _prepare_meter_history(hass, entry, meters, seed)
    await _track_meter_readings(hass, entry, now, _MeterReadings(ids, specs, totals))
    return True


def _register_meters(hass, entry):
    """Register the synthetic meter entities and their display attributes."""
    registry, devices = er.async_get(hass), dr.async_get(hass)
    ids = {}
    specs = {}
    for key in (*ENERGY, "grid_power", "battery_power", "battery_soc"):
        device = _meter_device(key)
        physical = devices.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, device)},
            name="Test " + device,
            manufacturer="Simulated laboratory",
        )
        entity = registry.async_get_or_create(
            "sensor",
            DOMAIN,
            key,
            config_entry=entry,
            device_id=physical.id,
            suggested_object_id="oep_test_" + key,
        )
        ids[key] = entity.entity_id
        specs[key] = _meter_attributes(key)
    return ids, specs


def _meter_device(key):
    """Assign the meter to its dedicated synthetic device."""
    if key.startswith("battery"):
        return "battery"
    return {"solar_roof": "roof", "solar_garage": "garage"}.get(key, "grid")


def _meter_attributes(key):
    """Describe the meter state contract for Recorder and Energy."""
    unit, device_class, state_class = "W", "power", "measurement"
    if key in ENERGY:
        unit, device_class, state_class = "kWh", "energy", "total_increasing"
    elif key.endswith("soc"):
        unit, device_class = "%", "battery"
    return {
        "friendly_name": "Test " + key.replace("_", " "),
        "unit_of_measurement": unit,
        "device_class": device_class,
        "state_class": state_class,
    }


async def _refresh_energy_sources(hass, ids):
    """Add current meter references to existing fixture Energy sources."""
    manager = await async_get_manager(hass)
    configured = deepcopy((manager.data or {}).get("energy_sources", []))
    for source in configured:
        _complete_meter_references(source, ids)
    if configured != (manager.data or {}).get("energy_sources", []):
        await manager.async_update({"energy_sources": configured})


def _complete_meter_references(source, ids):
    """Fill missing references on retained dashboard entries owned by the fixture."""
    source_type = source.get("type")
    meter = source.get("stat_energy_from")
    if (source_type, meter) == ("grid", ids["grid_import"]):
        source.setdefault("stat_rate", ids["grid_power"])
    if (source_type, meter) == ("battery", ids["battery_discharge"]):
        source.setdefault("stat_rate", ids["battery_power"])
        source.setdefault("stat_soc", ids["battery_soc"])
        source.setdefault("capacity", 10)


def _default_energy_sources(ids):
    """Describe the initial Energy dashboard for a fresh synthetic installation."""
    return [
        {
            "type": "grid",
            "stat_energy_from": ids["grid_import"],
            "stat_energy_to": ids["grid_export"],
            "stat_rate": ids["grid_power"],
            "stat_cost": None,
            "entity_energy_price": None,
            "number_energy_price": None,
            "stat_compensation": None,
            "entity_energy_price_export": None,
            "number_energy_price_export": None,
            "cost_adjustment_day": 0,
        },
        *[
            {
                "type": "solar",
                "stat_energy_from": ids[key],
                "config_entry_solar_forecast": None,
            }
            for key in ("solar_roof", "solar_garage")
        ],
        {
            "type": "battery",
            "stat_energy_from": ids["battery_discharge"],
            "stat_energy_to": ids["battery_charge"],
            "stat_rate": ids["battery_power"],
            "stat_soc": ids["battery_soc"],
            "capacity": 10,
        },
    ]


@dataclass(frozen=True)
class _MeterHistory:
    """Hold the stored checkpoint and both Recorder resolutions for one seed."""

    store: Store
    saved: dict | None
    anchor: datetime
    hourly: dict
    fine: dict


def _needs_energy_dashboard(saved):
    """Check whether the fixture still owes the initial dashboard configuration."""
    return not saved or not saved.get("seeded") or saved.get("energy_schema") != 1


async def _prepare_meter_history(hass, entry, meters, history):
    """Schedule Recorder seed when required or initialize consumers immediately."""
    from .consumer import setup_consumer

    ids, specs = meters
    store, saved, anchor = history.store, history.saved, history.anchor
    if saved and saved.get("seeded") and "energy_schema" not in saved:
        saved = {**saved, "energy_schema": 1}
        await store.async_save(saved)
    initialize_energy_dashboard = _needs_energy_dashboard(saved)
    if initialize_energy_dashboard or saved.get("quarter_history_version") != FINE_HISTORY_VERSION:
        await store.async_save(
            {
                **(saved or {}),
                "anchor": anchor.isoformat(),
                "seeded": not initialize_energy_dashboard,
            }
        )

        async def seed(_event):
            """Import statistics after HA startup so Recorder can process its queue without a bootstrap deadlock."""
            for key in ENERGY:
                metadata = {
                    "statistic_id": ids[key],
                    "source": "recorder",
                    "name": specs[key]["friendly_name"],
                    "has_sum": True,
                    "mean_type": StatisticMeanType.NONE,
                    "unit_of_measurement": "kWh",
                    "unit_class": "energy",
                }
                # Version 3 realigns both resolutions. Dashboard initialization is a separate concern.
                await import_fine(hass, metadata, history.fine[key], history.hourly[key])
            await get_instance(hass).async_block_till_done()
            if initialize_energy_dashboard:
                manager = await async_get_manager(hass)
                await manager.async_update(
                    {
                        "energy_sources": _default_energy_sources(ids),
                        "device_consumption": (manager.data or {}).get("device_consumption", []),
                    }
                )
            await store.async_save(
                {
                    "anchor": anchor.isoformat(),
                    "seeded": True,
                    "energy_schema": 1,
                    "quarter_history_version": FINE_HISTORY_VERSION,
                }
            )
            await get_instance(hass).async_block_till_done()
            await setup_consumer(hass, entry)

        @callback
        def schedule_seed(_event):
            """Run Recorder initialization outside the bootstrap task set so startup can finish first."""
            task = hass.async_create_background_task(seed(None), "OEP test history seed")
            entry.async_on_unload(task.cancel)

        if hass.is_running:
            schedule_seed(None)
        else:
            entry.async_on_unload(
                hass.bus.async_listen_once("homeassistant_started", schedule_seed)
            )
    else:
        await setup_consumer(hass, entry)


@dataclass(frozen=True)
class _MeterReadings:
    """Keep each displayed energy meter with its metadata and initial cumulative total."""

    ids: dict
    specs: dict
    totals: dict


async def _track_meter_readings(hass, entry, now, readings: _MeterReadings):
    """Publish current simulated states and refresh them on the fixture interval."""
    ids, specs, totals = readings.ids, readings.specs, readings.totals
    current_quarter = quarter_start(now)

    from .consumer import simulated_device_power

    grid_readings = await prepare_grid(
        hass,
        entry,
        now,
        GridMeterInputs(
            roles={ids[key]: key for key in GRID_ROLES},
            units={ids[key]: 1 for key in GRID_ROLES},
            totals={ids[key]: totals[key] for key in GRID_ROLES},
            sample=lambda instant: {
                ids[key]: value
                for key, value in quarter_energy(instant, include_dishwasher=False).items()
                if key in GRID_ROLES
            },
        ),
    )

    @callback
    def update(instant):
        """Advance cumulative energy and publish current simulated measurements. Sliders affect no physical devices."""
        nonlocal current_quarter, totals
        hour = quarter_start(instant)
        while current_quarter < hour:
            delta = quarter_energy(current_quarter, include_dishwasher=False)
            totals = {key: totals[key] + delta[key] for key in ENERGY}
            current_quarter += timedelta(minutes=QUARTER_MINUTES)
        delta = quarter_energy(hour, include_dishwasher=False)
        simulated_device_power_w = simulated_device_power(hass)
        grid_values = grid_readings(instant)
        fraction = (instant - hour).total_seconds() / (QUARTER_MINUTES * 60)
        for key in ENERGY:
            hass.states.async_set(
                ids[key],
                round(
                    grid_values[ids[key]]
                    if key in ("grid_import", "grid_export")
                    else totals[key] + fraction * delta[key],
                    6,
                ),
                specs[key],
            )
        available = hass.states.get("input_boolean.oep_test_grid_available")
        grid = (
            "unavailable"
            if available and available.state == "off"
            else round(net_grid_power(delta, simulated_device_power_w))
        )
        soc = hass.states.get("input_number.oep_test_soc")
        hass.states.async_set(ids["grid_power"], grid, specs["grid_power"])
        hass.states.async_set(ids["battery_power"], 0, specs["battery_power"])
        hass.states.async_set(
            ids["battery_soc"],
            soc.state if soc and soc.state not in ("unknown", "unavailable") else 50,
            specs["battery_soc"],
        )

    update(now)
    entry.async_on_unload(async_track_time_interval(hass, update, timedelta(seconds=15)))


async def async_remove_entry(hass, entry):
    """Clear only the existing-source fixture baseline after explicit entry removal. Retain Recorder history."""
    if entry.data.get("existing_energy"):
        await Store(hass, 1, "oep_existing_energy_test").async_remove()
