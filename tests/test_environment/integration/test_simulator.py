"""Verify simulator initialization, fixture repair arithmetic and retained history."""

import asyncio
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial

import pytest

pytest.importorskip(
    "homeassistant", reason="Real HA integration suite runs in the pinned container"
)


from homeassistant.auth import auth_manager_from_config
from homeassistant.components.energy.data import async_get_manager
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import get_metadata, statistics_during_period
from homeassistant.core import callback
from homeassistant.util import dt as dt_util

from test_environment.oep_test_fixture.existing import async_setup_existing
from tests.custom_component.support.chain import running_chain, setup_energy


async def wait_for_simulator_history(hass):
    """Drain only finite laboratory tasks while the OEP connection remains live."""
    fixture_tasks = {
        "OEP existing Energy test history",
        "OEP laboratory initialization",
        "OEP test history seed",
    }
    async with asyncio.timeout(90):
        while True:
            await hass.async_block_till_done()
            pending = [task for task in asyncio.all_tasks() if task.get_name() in fixture_tasks]
            if not pending:
                return
            await asyncio.gather(*pending)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf")])
def test_simulated_ev_rejects_nonfinite_service_values(value):
    """Nonfinite power or SoC must fail before a durable simulated counter can be poisoned."""
    import voluptuous as vol

    from test_environment.oep_test_fixture.ev import finite_number

    with pytest.raises(vol.Invalid, match="finite"):
        finite_number(value)


def test_provisioned_dishwasher_action_updates_the_live_grid_meter(tmp_path):
    """Charge a provisioner-owned synthetic cycle to the same fixture grid meters."""
    from script.provisioning.automations import _appliance_automations
    from script.provisioning.device_examples import ExampleJournal, configure
    from test_environment.oep_test_fixture.dishwasher import DATA_KEY, setup_dishwasher
    from test_environment.oep_test_fixture.grid import GridMeterInputs, prepare_grid, quarter_start
    from test_environment.oep_test_fixture.profiles import DURATION_SECONDS
    from tests.provisioning.support.device_examples import NOW, ProductBoundary

    async def scenario():
        """Use the generated service with real Home Assistant and its synthetic energy sensors."""
        boundary = ProductBoundary()
        journal = ExampleJournal(tmp_path / "examples.json")
        await configure(boundary.request, journal, NOW)

        async with running_chain(live=True, recorder=True) as (hass, entry, _url, _root):
            await setup_dishwasher(hass, entry)
            fixture = hass.data[DATA_KEY]
            source = fixture["ids"]["energy"]
            assert boundary.devices[source]["shiftable"]
            assert source in journal.state["appliances"]

            owned = tuple(journal.state["appliances"])
            rows = [
                {
                    "entity_id": entity + "_task",
                    "unique_id": entity + "_task_status",
                    "device_id": entity,
                }
                for entity in owned
            ]
            states = [
                {"entity_id": entity + "_task", "attributes": {"source_entity": entity}}
                for entity in owned
            ]
            automation = dict(_appliance_automations(rows, states, journal))[
                "automation:dishwasher"
            ]
            action = automation["actions"][0]["choose"][0]["sequence"][-1]["sequence"][0]["action"]
            domain, service = action.split(".")
            assert (domain, service) == ("oep_test_fixture", "dishwasher_start")

            start = quarter_start(dt_util.utcnow())
            quarter = timedelta(minutes=15)
            roles = {"fixture_import": "grid_import", "fixture_export": "grid_export"}
            publish = await prepare_grid(
                hass,
                entry,
                start,
                GridMeterInputs(
                    roles=roles,
                    units={"fixture_import": 1000, "fixture_export": 1},
                    totals={"fixture_import": 100000, "fixture_export": 100},
                    sample=lambda _at: {"fixture_import": 0, "fixture_export": 0.25},
                ),
            )
            assert publish(start + quarter) == {"fixture_import": 100000, "fixture_export": 100.25}

            await hass.services.async_call(domain, service, {}, blocking=True)
            await hass.services.async_call(
                domain, "dishwasher_advance", {"seconds": DURATION_SECONDS}, blocking=True
            )
            assert fixture["starts"] == 1
            assert fixture["data"]["status"] == "completed"
            assert fixture["data"]["total_kwh"] - fixture["initial_kwh"] == pytest.approx(0.83)
            assert publish(start + 2 * quarter) == pytest.approx(
                {"fixture_import": 100580, "fixture_export": 100.25}
            )
            await hass.async_block_till_done()

    asyncio.run(scenario())


def test_seeded_lab_without_schema_marker_preserves_energy_configuration(monkeypatch):
    """An already-seeded lab preserves Energy membership and counter history while joining imported sums to the native origin."""
    from copy import deepcopy
    from unittest.mock import Mock

    from homeassistant.components.energy.data import async_get_manager
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.statistics import statistics_during_period
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers.storage import Store

    from test_environment import oep_test_fixture

    async def scenario():
        """Use a real HA store/manager and observe normalized statistics imports without replacing configured devices."""
        async with running_chain(live=True, recorder=True) as (hass, entry, _url, _root):
            manager = await async_get_manager(hass)
            sources = [
                {
                    "type": "grid",
                    "stat_energy_from": "sensor.custom_import",
                    "stat_rate": "sensor.custom_power",
                }
            ]
            devices = [{"stat_consumption": "sensor.custom_device"}]
            await manager.async_update({"energy_sources": sources, "device_consumption": devices})
            original = deepcopy(manager.data)
            anchor = (
                (dt_util.utcnow() - timedelta(days=1))
                .replace(hour=0, minute=0, second=0, microsecond=0)
                .isoformat()
            )
            store = Store(hass, 1, "oep_test_fixture")
            await store.async_save({"anchor": anchor, "seeded": True})
            writes = []
            original_save = store.async_save

            async def retain_seed_marker(data):
                """Every intermediate write must retain hourly completion if fine-history import is interrupted."""
                writes.append(deepcopy(data))
                await original_save(data)

            monkeypatch.setattr(store, "async_save", retain_seed_marker)
            monkeypatch.setattr(
                "test_environment.oep_test_fixture.runtime.Store", Mock(return_value=store)
            )
            from test_environment.oep_test_fixture.history import async_import_statistics

            imports = Mock(wraps=async_import_statistics)
            monkeypatch.setattr(
                "test_environment.oep_test_fixture.history.async_import_statistics", imports
            )
            assert await oep_test_fixture.async_setup_entry(hass, entry)
            await wait_for_simulator_history(hass)
            await get_instance(hass).async_block_till_done()
            assert manager.data["energy_sources"] == original["energy_sources"]
            assert all(item in manager.data["device_consumption"] for item in devices)
            added_consumers = [
                item for item in manager.data["device_consumption"] if item not in devices
            ]
            assert len(added_consumers) == 7
            assert {item["stat_consumption"] for item in added_consumers} == {
                "sensor.oep_test_heat_pump_energy",
                "sensor.oep_test_dishwasher_energy",
                "sensor.oep_test_washing_machine_energy",
                "sensor.oep_test_dryer_energy",
                "sensor.oep_test_wallbox_a_energy",
                "sensor.oep_test_wallbox_b_energy",
                "sensor.oep_test_boiler_energy",
            }
            assert await store.async_load() == {
                "anchor": anchor,
                "seeded": True,
                "energy_schema": 1,
                "quarter_history_version": 3,
            }
            assert imports.call_count == len(oep_test_fixture.ENERGY) + 4
            assert all(value["seeded"] for value in writes)
            fine_start = (dt_util.utcnow() - timedelta(hours=2)).replace(
                minute=0, second=0, microsecond=0
            )
            ids = [
                er.async_get(hass).async_get_entity_id("sensor", "oep_test_fixture", key)
                for key in oep_test_fixture.ENERGY
            ]
            assert all(ids)
            fine = await get_instance(hass).async_add_executor_job(
                statistics_during_period,
                hass,
                fine_start,
                fine_start + timedelta(hours=1),
                ids,
                "5minute",
                {"energy": "kWh"},
                {"sum"},
            )
            assert set(fine) == set(ids)
            assert all(len(values) == 12 for values in fine.values())

    asyncio.run(scenario())


@dataclass(frozen=True)
class _SeededMeterHistory:
    """Snapshot native household and consumer counters before the first reload."""

    start: datetime
    end: datetime
    household: dict
    consumer_id: str
    consumer: dict


async def _start_existing_energy_fixture(hass, entry, power_config):
    """Start the real lab with an existing flat or nested power meter and native units."""
    hass.auth = await auth_manager_from_config(hass, [], [])
    assert await setup_energy(hass)
    manager = await async_get_manager(hass)
    sources = [
        {
            "type": "grid",
            "stat_energy_from": "sensor.native_import",
            "stat_energy_to": "sensor.native_export",
            "stat_rate": "sensor.native_power",
        },
        {"type": "solar", "stat_energy_from": "sensor.native_solar"},
    ]
    if power_config:
        sources[0]["power_config"] = {"stat_rate": sources[0].pop("stat_rate")}
    await manager.async_update({"energy_sources": sources, "device_consumption": []})
    sources = deepcopy(manager.data["energy_sources"])
    ids = {"sensor.native_import", "sensor.native_export", "sensor.native_solar"}
    hass.states.async_set(
        "sensor.native_power",
        "99999",
        {"unit_of_measurement": "W", "device_class": "power", "state_class": "measurement"},
    )
    if power_config:
        hass.states.async_remove("sensor.native_power")
    for entity in ids:
        hass.states.async_set(
            entity,
            "1000000",
            {
                "unit_of_measurement": "Wh" if entity.endswith("solar") else "kWh",
                "device_class": "energy",
                "state_class": "total_increasing",
            },
        )
    assert await async_setup_existing(hass, entry)
    return manager, sources, ids


async def _assert_energy_extension(hass, entry, manager, sources, ids):
    """Preserve existing Energy links, extend the battery, and publish its hints."""
    extended = await _assert_battery_extension(hass, entry, manager, sources)
    ids |= {
        source[key]
        for source in extended
        for key in ("stat_energy_from", "stat_energy_to")
        if source.get(key)
    }
    from custom_components.open_energy_planner.catalogue import energy_suggestions

    hints = await energy_suggestions(hass)
    assert hints["batteries"][0]["soc_entity"] == "sensor.oep_test_battery_soc"
    assert hints["batteries"][0]["power_entity"] == "sensor.oep_test_battery_power"
    assert abs(float(hass.states.get("sensor.native_power").state)) <= 3000
    assert hass.states.get("sensor.native_power").attributes["unit_of_measurement"] == "W"
    return extended


async def _assert_battery_extension(hass, entry, manager, sources):
    """Retain original dashboard links and repopulate missing fixture battery attributes."""
    extended = manager.data["energy_sources"]
    assert extended[: len(sources)] == sources
    assert sum(source["type"] == "solar" for source in extended) == 2
    assert sum(source["type"] == "battery" for source in extended) == 1
    incomplete = deepcopy(extended)
    battery = next(source for source in incomplete if source["type"] == "battery")
    battery.pop("stat_soc")
    battery.pop("capacity")
    await manager.async_update({"energy_sources": incomplete})
    before_refresh = manager.data["energy_sources"]
    from test_environment.oep_test_fixture.existing import extend_installation

    await extend_installation(hass, entry, manager)
    assert "capacity" not in next(
        source for source in before_refresh if source["type"] == "battery"
    )
    extended = manager.data["energy_sources"]
    assert next(source for source in extended if source["type"] == "battery")["capacity"] == 10
    return extended


async def _assert_initial_recorder_seed(hass, manager, ids):
    """Record native unit metadata and both resolutions with matching sum origins."""
    await wait_for_simulator_history(hass)
    await get_instance(hass).async_block_till_done()
    metadata = await get_instance(hass).async_add_executor_job(
        partial(get_metadata, hass, statistic_ids=ids)
    )
    assert set(metadata) == ids
    assert metadata["sensor.native_solar"][1]["unit_of_measurement"] == "Wh"
    start = dt_util.utcnow() - timedelta(days=31)
    # Recorder can finish the latest hour while live fixture counters keep advancing.
    history_end = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    first = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        history_end,
        ids,
        "hour",
        {"energy": "kWh"},
        {"sum"},
    )
    assert all(len(rows) >= 30 * 24 for rows in first.values())
    consumer_id = next(
        item["stat_consumption"]
        for item in manager.data["device_consumption"]
        if item["stat_consumption"].startswith("sensor.oep_test_heat_pump")
    )
    consumer_history = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        history_end,
        {consumer_id},
        "hour",
        {"energy": "kWh"},
        {"sum"},
    )
    assert len(consumer_history[consumer_id]) >= 30 * 24

    await _assert_fine_history_matches_hour(hass, ids, first)
    return _SeededMeterHistory(start, history_end, first, consumer_id, consumer_history)


async def _assert_fine_history_matches_hour(hass, ids, first):
    """Native five-minute samples retain the same sum origin as the completed hour."""
    fine_start = (dt_util.utcnow() - timedelta(days=1)).replace(minute=0, second=0, microsecond=0)
    fine = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        fine_start,
        fine_start + timedelta(hours=1),
        ids,
        "5minute",
        {"energy": "kWh"},
        {"sum"},
    )
    assert all(len(values) == 12 for values in fine.values())
    for entity, values in fine.items():
        hour = next(row for row in first[entity] if row["start"] == fine_start.timestamp())
        assert values[-1]["sum"] == pytest.approx(hour["sum"])


async def _assert_restored_meters(hass, entry, manager, ids, extended, initial):
    """Both absent and unavailable states must retain the exact native counter history."""
    # Both terminal sensor conditions share only the already accepted history.
    # Reset their states and capture fresh counters for each real reload.
    for restored_placeholders in (False, True):
        await _assert_meters_after_reload(
            hass, entry, manager, ids, extended, initial, restored_placeholders
        )


async def _assert_meters_after_reload(
    hass, entry, manager, ids, extended, initial, restored_placeholders
):
    """Observe native counters around one absent or unavailable sensor reload."""
    start, history_end, first = initial.start, initial.end, initial.household
    counters = {entity: float(hass.states.get(entity).state) for entity in ids}
    events = []

    @callback
    def record_counter(event, expected_counters=counters, observed_events=events):
        """Record numeric counter changes across reload.

        Ignore unknown and unavailable state-change events.
        """
        state = event.data.get("new_state")
        if (
            state
            and state.entity_id in expected_counters
            and state.state not in ("unknown", "unavailable")
        ):
            observed_events.append((state.entity_id, float(state.state)))

    cancel = hass.bus.async_listen("state_changed", record_counter)
    assert await async_setup_existing(hass, entry)
    await wait_for_simulator_history(hass)
    await get_instance(hass).async_block_till_done()
    second = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        history_end,
        ids,
        "hour",
        {"energy": "kWh"},
        {"sum"},
    )
    assert first == second
    assert all(value >= counters[entity] for entity, value in events)
    counters = {entity: float(hass.states.get(entity).state) for entity in ids}
    events.clear()
    for entity in (
        "sensor.oep_test_solar_garage",
        "sensor.oep_test_battery_charge",
        "sensor.oep_test_battery_discharge",
    ):
        if restored_placeholders:
            hass.states.async_set(entity, "unavailable", {})
        else:
            hass.states.async_remove(entity)
    assert await async_setup_existing(hass, entry)
    await wait_for_simulator_history(hass)
    await get_instance(hass).async_block_till_done()
    restored_history = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        history_end,
        ids,
        "hour",
        {"energy": "kWh"},
        {"sum"},
    )
    assert restored_history == first, f"{restored_placeholders=}"
    assert all(float(hass.states.get(entity).state) >= value for entity, value in counters.items())
    assert all(value >= counters[entity] for entity, value in events)
    cancel()
    assert manager.data["energy_sources"] == extended
    for entity in (
        "sensor.oep_test_battery_charge",
        "sensor.oep_test_battery_discharge",
        "sensor.oep_test_solar_garage",
    ):
        assert first[entity][-1]["sum"] > first[entity][0]["sum"]
    assert 50 <= float(hass.states.get("sensor.oep_test_battery_soc").state) <= 62


async def _assert_retained_preferences(hass, entry, manager, extended, initial):
    """Keep consumer membership and Energy preferences even after fixture removal."""
    start, history_end = initial.start, initial.end
    consumer_id, consumer_history = initial.consumer_id, initial.consumer
    retained_consumer_history = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        history_end,
        {consumer_id},
        "hour",
        {"energy": "kWh"},
        {"sum"},
    )
    assert retained_consumer_history == consumer_history
    assert (
        sum(item["stat_consumption"] == consumer_id for item in manager.data["device_consumption"])
        == 1
    )
    # Existing fixture timers restore native_import. Use an external meter they do not own.
    missing_units = deepcopy(extended)
    next(source for source in missing_units if source["type"] == "grid")["stat_energy_from"] = (
        "sensor.external_missing_units"
    )
    await manager.async_update({"energy_sources": missing_units})
    hass.states.async_set("sensor.external_missing_units", "unavailable", {})
    with pytest.raises(ValueError, match="original energy units"):
        await async_setup_existing(hass, entry)
    await manager.async_update({"energy_sources": extended})
    from types import SimpleNamespace

    from homeassistant.helpers.storage import Store

    from test_environment.oep_test_fixture import async_remove_entry

    assert await Store(hass, 1, "oep_existing_energy_test").async_load()
    await async_remove_entry(hass, SimpleNamespace(data={"existing_energy": True}))
    assert await Store(hass, 1, "oep_existing_energy_test").async_load() is None
    assert manager.data["energy_sources"] == extended


@pytest.mark.parametrize("power_config", [False, True], ids=["flat-power", "nested-power"])
def test_native_test_data_reuses_energy_ids_units_and_preferences(power_config):
    """Each fresh Energy configuration preserves history and units through both absent and restored sensor reloads."""

    async def scenario():
        """Use actual Recorder imports and read-back so test-only state updates cannot masquerade as stored history."""
        async with running_chain(live=True, recorder=True) as (hass, entry, _url, _root):
            manager, sources, ids = await _start_existing_energy_fixture(hass, entry, power_config)
            extended = await _assert_energy_extension(hass, entry, manager, sources, ids)
            initial = await _assert_initial_recorder_seed(hass, manager, ids)
            await _assert_restored_meters(hass, entry, manager, ids, extended, initial)
            await _assert_retained_preferences(hass, entry, manager, extended, initial)

    asyncio.run(scenario())


@pytest.mark.parametrize("yaml_configured", [False, True])
def test_fixture_user_setup_cannot_start_the_yaml_scenario(yaml_configured):
    """Only explicit lab YAML may create the default scenario. Native UI setup must never replace existing Energy sources."""
    from unittest.mock import AsyncMock, patch

    from test_environment.oep_test_fixture import async_setup

    async def scenario():
        """Observe the genuine HA task scheduling boundary used when a user adds a custom integration."""
        async with running_chain(live=True) as (hass, _entry, _url, _root):
            with patch.object(
                hass.config_entries.flow, "async_init", new_callable=AsyncMock
            ) as start:
                assert await async_setup(hass, {"oep_test_fixture": {}} if yaml_configured else {})
                await hass.async_block_till_done()
                assert start.await_count == int(yaml_configured)
                if yaml_configured:
                    assert start.call_args.kwargs["context"] == {"source": "import"}

    asyncio.run(scenario())


def test_existing_lab_initializes_new_ev_history_after_ha_start_without_bootstrap_deadlock():
    """A previously seeded lab must return from integration setup before Recorder starts, then add new EVs without resetting its retained seed."""
    from homeassistant.components.recorder import get_instance
    from homeassistant.helpers.storage import Store

    from test_environment import oep_test_fixture

    async def scenario():
        """Pre-start setup creates no EVs. Startup creates both car SoC sensors and wallbox energy while preserving the existing seed."""
        original = {
            "anchor": (dt_util.utcnow() - timedelta(days=32))
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .isoformat(),
            "seeded": True,
            "energy_schema": 1,
            "quarter_history_version": 3,
        }

        async def prepare(hass, entry, _url):
            """Retain an existing lab seed and require nonblocking setup while HA is not running."""
            assert not hass.is_running
            from homeassistant.auth import auth_manager_from_config
            from homeassistant.components.energy.data import async_get_manager

            hass.auth = await auth_manager_from_config(hass, [], [])
            assert await setup_energy(hass)
            manager = await async_get_manager(hass)
            await manager.async_update(
                {
                    "energy_sources": [
                        {
                            "type": "grid",
                            "stat_energy_from": "sensor.oep_test_grid_import",
                            "stat_energy_to": "sensor.oep_test_grid_export",
                            "stat_rate": "sensor.oep_test_grid_power",
                        }
                    ],
                    "device_consumption": [],
                }
            )
            await Store(hass, 1, "oep_test_fixture").async_save(original)
            assert await asyncio.wait_for(oep_test_fixture.async_setup_entry(hass, entry), 1)
            assert hass.states.get("sensor.oep_test_car_a_soc") is None

        async with running_chain(live=True, recorder=True, before_start=prepare) as (
            hass,
            _entry,
            _url,
            _root,
        ):
            await wait_for_simulator_history(hass)
            await get_instance(hass).async_block_till_done()
            assert hass.states.get("sensor.oep_test_car_a_soc").state == "35"
            assert hass.states.get("sensor.oep_test_car_b_soc").state == "45"
            assert hass.states.get("sensor.oep_test_wallbox_a_energy") is not None
            assert await Store(hass, 1, "oep_test_fixture").async_load() == original

    asyncio.run(scenario())


def test_fresh_lab_seeds_household_before_individual_consumer():
    """A fresh simulator creates its Energy sources first, then derives nonnegative disjoint heat-pump history."""
    from homeassistant.components.energy.data import async_get_manager
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.statistics import statistics_during_period

    from test_environment import oep_test_fixture

    async def scenario():
        """Exercise the actual initialization sequence without pre-existing Energy configuration."""
        async with running_chain(live=True, recorder=True) as (hass, entry, _url, _root):
            manager = await async_get_manager(hass)
            await manager.async_update({"energy_sources": [], "device_consumption": []})
            assert await oep_test_fixture.async_setup_entry(hass, entry)
            await wait_for_simulator_history(hass)
            await get_instance(hass).async_block_till_done()
            assert manager.data["energy_sources"]
            consumer = manager.data["device_consumption"][0]["stat_consumption"]
            end = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
            rows = await get_instance(hass).async_add_executor_job(
                statistics_during_period,
                hass,
                end - timedelta(days=2),
                end,
                {consumer},
                "hour",
                {"energy": "kWh"},
                {"sum"},
            )
            assert len(rows[consumer]) >= 24
            amounts = [
                after["sum"] - before["sum"]
                for before, after in zip(rows[consumer], rows[consumer][1:])
            ]
            assert min(amounts) >= 0 and max(amounts) > 0

    asyncio.run(scenario())


@pytest.mark.parametrize("origin", ["short_term", "hourly", "new_meter"])
def test_simulator_history_keeps_native_sum_origin_when_reseeding(origin):
    """Persisted fine/hourly origin 1500.0 joins seeded 1500.3 at sum .3. A new meter ends at zero without inventing energy."""
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.db_schema import StatisticsShortTerm
    from homeassistant.components.recorder.models import StatisticMeanType
    from homeassistant.components.recorder.statistics import (
        async_import_statistics,
        statistics_during_period,
    )

    from test_environment.oep_test_fixture import history

    async def scenario():
        """Read persisted Recorder origins without mocks. Retain .1-kWh increments and source rows."""
        async with running_chain(recorder=True) as (hass, _entry, _url, _root):
            start = (dt_util.utcnow() - timedelta(hours=2)).replace(
                minute=0, second=0, microsecond=0
            )
            metadata = {
                "statistic_id": "sensor.fixture_join",
                "source": "recorder",
                "name": "Fixture join",
                "has_sum": True,
                "mean_type": StatisticMeanType.NONE,
                "unit_of_measurement": "kWh",
                "unit_class": "energy",
            }
            if origin != "new_meter":
                previous = [{"start": start - timedelta(hours=1), "sum": 0.0, "state": 1500.0}]
                if origin == "short_term":
                    get_instance(hass).async_import_statistics(
                        metadata, previous, StatisticsShortTerm
                    )
                else:
                    async_import_statistics(hass, metadata, previous)
                # Queue a fence even when Recorder already dequeued the active import.
                await hass.async_add_executor_job(get_instance(hass).block_till_done)
            rows = [
                {
                    "start": start + timedelta(minutes=5 * index),
                    "state": 1500.1 + 0.1 * index,
                    "sum": 1500.1 + 0.1 * index,
                }
                for index in range(3)
            ]
            await history.import_fine(
                hass, metadata, rows, [{"start": start, "sum": 1500.3, "state": 1500.3}]
            )
            await hass.async_add_executor_job(get_instance(hass).block_till_done)
            result = await get_instance(hass).async_add_executor_job(
                statistics_during_period,
                hass,
                start,
                start + timedelta(minutes=15),
                {"sensor.fixture_join"},
                "5minute",
                {"energy": "kWh"},
                {"sum", "state"},
            )
            assert [row["sum"] for row in result["sensor.fixture_join"]] == pytest.approx(
                [-0.2, -0.1, 0] if origin == "new_meter" else [0.1, 0.2, 0.3]
            )
            assert [row["state"] for row in result["sensor.fixture_join"]] == pytest.approx(
                [1500.1, 1500.2, 1500.3]
            )
            assert [row["sum"] for row in rows] == pytest.approx([1500.1, 1500.2, 1500.3])
            hourly = await get_instance(hass).async_add_executor_job(
                statistics_during_period,
                hass,
                start,
                start + timedelta(hours=1),
                {"sensor.fixture_join"},
                "hour",
                {"energy": "kWh"},
                {"sum", "state"},
            )
            assert hourly["sensor.fixture_join"][0]["sum"] == pytest.approx(
                0 if origin == "new_meter" else 0.3
            )
            assert hourly["sensor.fixture_join"][0]["state"] == pytest.approx(1500.3)

    asyncio.run(scenario())


def test_simulator_history_barrier_waits_for_a_dequeued_import():
    """A queued barrier waits for an active import even after Recorder's queue empties."""
    from threading import Event
    from unittest.mock import patch

    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.db_schema import StatisticsShortTerm
    from homeassistant.components.recorder.models import StatisticMeanType
    from homeassistant.components.recorder.statistics import get_last_short_term_statistics
    from homeassistant.components.recorder.tasks import ImportStatisticsTask, WaitTask

    async def scenario():
        """Pause a real import, observe its queued fence, then verify durable meter data."""
        async with running_chain(recorder=True) as (hass, _entry, _url, _root):
            recorder = get_instance(hass)
            started, fenced = asyncio.Event(), asyncio.Event()
            release = Event()
            original_import, original_queue = ImportStatisticsTask.run, recorder.queue_task

            def pause_import(task, instance):
                """Hold the dequeued import until the test observes its waiting fence."""
                hass.loop.call_soon_threadsafe(started.set)
                if not release.wait(10):
                    raise TimeoutError("The synthetic Recorder import was not released")
                original_import(task, instance)

            def track_fence(task):
                """Expose the fence enqueue without changing Recorder's task order."""
                original_queue(task)
                if isinstance(task, WaitTask):
                    hass.loop.call_soon_threadsafe(fenced.set)

            metadata = {
                "statistic_id": "sensor.fixture_barrier",
                "source": "recorder",
                "name": "Fixture barrier",
                "has_sum": True,
                "mean_type": StatisticMeanType.NONE,
                "unit_of_measurement": "kWh",
                "unit_class": "energy",
            }
            previous = [
                {
                    "start": (dt_util.utcnow() - timedelta(hours=3)).replace(
                        minute=0, second=0, microsecond=0
                    ),
                    "sum": 0.0,
                    "state": 1500.0,
                }
            ]
            with (
                patch.object(ImportStatisticsTask, "run", pause_import),
                patch.object(recorder, "queue_task", track_fence),
            ):
                waiter = None
                try:
                    recorder.async_import_statistics(metadata, previous, StatisticsShortTerm)
                    await asyncio.wait_for(started.wait(), 5)
                    assert recorder.async_get_commit_future() is None
                    waiter = hass.async_add_executor_job(recorder.block_till_done)
                    await asyncio.wait_for(fenced.wait(), 5)
                    assert not waiter.done()
                finally:
                    release.set()
                    if waiter is not None:
                        await asyncio.wait_for(waiter, 10)
            result = await recorder.async_add_executor_job(
                get_last_short_term_statistics,
                hass,
                1,
                "sensor.fixture_barrier",
                False,
                {"sum", "state"},
            )
            assert result["sensor.fixture_barrier"][0]["sum"] == 0.0
            assert result["sensor.fixture_barrier"][0]["state"] == 1500.0

    asyncio.run(scenario())


async def _assert_independent_laundry_cycles(hass):
    """Each simulated cycle supplies its original measured energy and then stops."""
    from test_environment.oep_test_fixture.dishwasher import laundry_extra

    for identity, expected_kwh, seconds in (
        ("washing_machine", 0.92, 9000),
        ("dryer", 1.4, 10800),
    ):
        entity = "sensor.oep_test_" + identity + "_energy"
        state = hass.states.get(entity)
        assert float(state.state) == 50.0
        assert state.attributes["synthetic"] is True
        await hass.services.async_call("oep_test_fixture", identity + "_start", {}, blocking=True)
        await hass.services.async_call(
            "oep_test_fixture", identity + "_advance", {"seconds": seconds}, blocking=True
        )
        assert float(hass.states.get(entity).state) == pytest.approx(50 + expected_kwh)
        assert hass.states.get("sensor.oep_test_" + identity + "_status").state == "completed"
    totals, power = laundry_extra(hass)
    assert sum(total - initial for total, initial in totals.values()) == pytest.approx(2.32)
    assert power == 0


async def _assert_saved_laundry_membership(hass, entry, manager, original):
    """Preserve each registered meter and the user's removed live link on reload."""
    from test_environment.oep_test_fixture.dishwasher import setup_laundry

    consumers = (manager.data or {})["device_consumption"]
    assert all(item in consumers for item in original)
    assert (
        sum(
            item["stat_consumption"] == "sensor.oep_test_washing_machine_energy"
            for item in consumers
        )
        == 1
    )
    assert (
        sum(item["stat_consumption"] == "sensor.oep_test_dryer_energy" for item in consumers) == 1
    )
    await manager.async_update(
        {
            "device_consumption": [
                {key: value for key, value in item.items() if key != "stat_rate"}
                if item["stat_consumption"] == "sensor.oep_test_washing_machine_energy"
                else item
                for item in consumers
            ]
        }
    )
    hass.data.pop("oep_test_washing_machine")
    await setup_laundry(hass, entry)
    retained = next(
        item
        for item in manager.data["device_consumption"]
        if item["stat_consumption"] == "sensor.oep_test_washing_machine_energy"
    )
    assert "stat_rate" not in retained
    assert float(hass.states.get("sensor.oep_test_washing_machine_energy").state) == pytest.approx(
        50.92
    )


def test_laundry_fixtures_keep_independent_cycles_and_preserve_energy_membership():
    """Washer .92 kWh over 150 minutes and dryer 1.4 kWh over 180 minutes preserve separate durable meters and existing consumers."""
    from unittest.mock import patch

    from homeassistant.components.energy.data import async_get_manager

    from test_environment.oep_test_fixture.dishwasher import setup_laundry

    async def scenario():
        """Run only synthetic start/advance services against the isolated HA Recorder."""
        async with running_chain(live=True, recorder=True) as (hass, entry, _url, _root):
            manager = await async_get_manager(hass)
            original = list((manager.data or {}).get("device_consumption", []))
            with patch(
                "test_environment.oep_test_fixture.dishwasher.rows",
                side_effect=AssertionError("Laundry must not generate historical measurements"),
            ):
                await setup_laundry(hass, entry)
            await _assert_independent_laundry_cycles(hass)
            with patch(
                "test_environment.oep_test_fixture.dishwasher.rows",
                side_effect=AssertionError("Laundry must not generate historical measurements"),
            ):
                await setup_laundry(hass, entry)
            await _assert_saved_laundry_membership(hass, entry, manager, original)

    asyncio.run(scenario())


def test_laundry_legacy_meter_initializes_only_its_missing_power_link():
    """Upgrade an old native fixture checkpoint while keeping its recorded energy and the dryer link."""
    from homeassistant.helpers.storage import Store

    from test_environment.oep_test_fixture.dishwasher import setup_laundry

    async def scenario():
        """Restore one old washer checkpoint through the native setup entry point."""
        async with running_chain(live=True, recorder=True) as (hass, entry, _url, _root):
            await setup_laundry(hass, entry)
            manager = await async_get_manager(hass)
            original = deepcopy(manager.data["device_consumption"])
            washer_key = "oep_test_washing_machine"
            washer = hass.data[washer_key]["ids"]["energy"]
            store = Store(hass, 1, washer_key + "." + entry.entry_id)
            legacy = await store.async_load()
            del legacy["energy_power_link_initialized"]
            await store.async_save(legacy)
            await manager.async_update(
                {
                    "device_consumption": [
                        {name: value for name, value in item.items() if name != "stat_rate"}
                        if item["stat_consumption"] == washer
                        else item
                        for item in original
                    ]
                }
            )
            hass.data.pop(washer_key)
            await setup_laundry(hass, entry)
            assert manager.data["device_consumption"] == original
            assert await store.async_load() == {**legacy, "energy_power_link_initialized": True}
            assert float(hass.states.get(washer).state) == 50.0

    asyncio.run(scenario())
