"""Verify real Recorder history, settlement reconstruction and optional-history failures."""

import asyncio
import json
import logging
from datetime import datetime, timedelta

import pytest

pytest.importorskip(
    "homeassistant", reason="Real HA integration suite runs in the pinned container"
)
pytest.register_assert_rewrite(
    "tests.custom_component.integration.history.recorder_appliance_evidence",
    "tests.custom_component.integration.history.recorder_energy_evidence",
)

from aiohttp import ClientSession
from homeassistant.util import dt as dt_util

from custom_components.open_energy_planner.const import DOMAIN
from tests.custom_component.integration.history import (
    recorder_appliance_evidence as appliance_evidence,
)
from tests.custom_component.integration.history import (
    recorder_energy_evidence as energy_evidence,
)
from tests.custom_component.support.chain import (
    TOKEN,
    running_chain,
    setup_energy,
)


def test_dishwasher_history_learning_virtual_entities_and_automation_reject_stale_start():
    """Real Recorder supplies .83-kWh completed cycles. Normal HA actions configure the app and a stale automation request cannot start hardware."""

    async def scenario():
        async with running_chain(live=True, recorder=True) as (hass, entry, url, _root):
            # Select a cycle that will already be complete when the fixture seeds Recorder.
            cycle_end = dt_util.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
            entity, device = await appliance_evidence.configure_shiftable_dishwasher(
                hass, entry, url
            )
            await appliance_evidence.assert_dishwasher_cycle_measurements(
                hass, entry, entity, device, cycle_end
            )
            (
                date_entity,
                ready_entity,
                time_entity,
                cancel_entity,
                accepted_task,
            ) = await appliance_evidence.submit_dishwasher_task(hass, entry, entity, device)
            await appliance_evidence.assert_stale_automation_does_not_start_dishwasher(hass, device)
            await appliance_evidence.assert_dishwasher_cancellation(
                hass, entry, device, date_entity, ready_entity, cancel_entity, accepted_task
            )
            await appliance_evidence.assert_dishwasher_controls_removed(
                hass,
                entry,
                url,
                entity,
                device,
                date_entity,
                time_entity,
                ready_entity,
                cancel_entity,
            )

    asyncio.run(scenario())


def test_live_dishwasher_grid_allocation_preserves_direction_units_and_quarter_history():
    """.1-kWh appliance use reduces .25 export to .15. Next-quarter .3+.2=.5 import never rewrites old export."""
    from copy import deepcopy
    from datetime import UTC

    from test_environment.oep_test_fixture.grid import LiveGridMeter

    start = datetime(2026, 10, 24, 12, tzinfo=UTC)
    roles = {
        "import_wh": "grid_import",
        "import_kwh": "grid_import",
        "export_mwh": "grid_export",
        "export_wh": "grid_export",
    }
    units = {"import_wh": 1000, "import_kwh": 1, "export_mwh": 0.001, "export_wh": 1000}

    def sample(at):
        """Declare independent aggregate .25-kWh export then .2-kWh import quarter baselines."""
        return {
            "import_wh": 0 if at.minute == 0 else 0.1,
            "import_kwh": 0 if at.minute == 0 else 0.1,
            "export_mwh": 0.125 if at.minute == 0 else 0,
            "export_wh": 0.125 if at.minute == 0 else 0,
        }

    data = {"at": start.isoformat(), "counters": dict.fromkeys(roles, 0.0), "dishwasher_kwh": 10.0}
    meter = LiveGridMeter(roles, units, sample, data)
    first = meter.advance(start + timedelta(minutes=15), 10.1, 10)
    assert first == pytest.approx(
        {"import_wh": 0, "import_kwh": 0, "export_mwh": 0.000075, "export_wh": 75}
    )
    second = meter.advance(start + timedelta(minutes=30), 10.4, 10)
    assert second == pytest.approx(
        {"import_wh": 250, "import_kwh": 0.25, "export_mwh": 0.000075, "export_wh": 75}
    )
    assert all(second[entity] >= first[entity] for entity in roles)
    restored = LiveGridMeter(roles, units, sample, deepcopy(meter.data))
    third = restored.advance(start + timedelta(minutes=45), 10.4, 10.4)
    assert third == pytest.approx(
        {"import_wh": 350, "import_kwh": 0.35, "export_mwh": 0.000075, "export_wh": 75}
    )
    before = deepcopy(restored.data)
    with pytest.raises(ValueError, match="counter reset"):
        restored.advance(start + timedelta(minutes=46), 1, 1)
    assert restored.data == before
    with pytest.raises(ValueError, match="dishwasher counter reset"):
        restored.advance(start + timedelta(minutes=46), 1, 1, {"ev": (100, 0)})
    assert restored.data == before


@pytest.mark.parametrize(
    "power_mode,expected_powers",
    [
        ("separate", ["sensor.grid0", "sensor.grid1"]),
        ("tariff", ["sensor.grid0"]),
        ("absent", []),
        ("shared", ["sensor.grid0"]),
    ],
)
def test_energy_multiple_grid_pairs_and_explicit_battery_settings_without_history(
    power_mode, expected_powers
):
    """Both tariff pairs survive without readings. Explicit SoC/capacity lead and distinct configured powers are used once, requiring at least one."""
    from homeassistant.auth import auth_manager_from_config
    from homeassistant.components.energy.data import async_get_manager

    from custom_components.open_energy_planner.catalogue import setup_catalogue
    from open_energy_planner.home_assistant.catalogue import HACatalogue

    async def scenario():
        """Read real HA Energy preferences and validate the complete integration-to-app metadata contract."""
        async with running_chain(live=True, recorder=True) as (hass, _entry, _url, _root):
            hass.auth = await auth_manager_from_config(hass, [], [])
            assert "energy" not in hass.config.components
            manager = await async_get_manager(hass)
            grid = [
                {
                    "type": "grid",
                    "stat_energy_from": f"sensor.import{index}",
                    "stat_energy_to": f"sensor.export{index}",
                    "stat_rate": f"sensor.grid{index}",
                }
                for index in range(2)
            ]
            if power_mode in ("tariff", "absent"):
                grid[1].pop("stat_rate")
            if power_mode == "absent":
                grid[0].pop("stat_rate")
            if power_mode == "shared":
                grid[1]["stat_rate"] = "sensor.grid0"
            await manager.async_update(
                {
                    "energy_sources": [
                        *grid,
                        {
                            "type": "battery",
                            "stat_energy_from": "sensor.discharge",
                            "stat_energy_to": "sensor.charge",
                            "stat_rate": "sensor.battery",
                            "stat_soc": "sensor.soc",
                            "capacity": 13.5,
                        },
                    ],
                    "device_consumption": [],
                }
            )
            body = await setup_catalogue(hass)
            hints = body["suggestions"]
            assert hints["energy_status"] == "ready"
            assert hints["grid_power_entities"] == expected_powers
            assert hints["settlement"] == {
                "imports": ["sensor.import0", "sensor.import1"],
                "exports": ["sensor.export0", "sensor.export1"],
            }
            assert hints["batteries"] == [
                {
                    "energy_entity": "sensor.discharge",
                    "charge_energy_entity": "sensor.charge",
                    "power_entity": "sensor.battery",
                    "soc_entity": "sensor.soc",
                    "capacity_kwh": 13.5,
                }
            ]
            assert {term["entity_id"]: term["sign"] for term in hints["terms"]} == {
                "sensor.import0": 1,
                "sensor.export0": -1,
                "sensor.import1": 1,
                "sensor.export1": -1,
                "sensor.discharge": 1,
                "sensor.charge": -1,
            }
            assert body["history"] == []
            assert {entity["entity_id"] for entity in body["entities"]} >= {
                "sensor.charge",
                "sensor.discharge",
                "sensor.soc",
                "sensor.battery",
            }
            HACatalogue().receive(body, dt_util.utcnow())

    asyncio.run(scenario())


@pytest.mark.parametrize("upload_stage", ["observations", "appliance_history"])
def test_delayed_observations_or_appliance_history_sync_cannot_overwrite_newer_user_resume_intent(
    monkeypatch, upload_stage
):
    """Delay either upload across explicit resume and preserve the newer intent despite its stale response."""
    from custom_components.open_energy_planner.const import RELEASE

    async def scenario():
        """Suspend a real coordinator upload across user resume and reject stale intent from its eventual reply."""
        async with running_chain() as (hass, entry, _url, _root):
            coordinator = entry.runtime_data
            coordinator.schedule.pause(dt_util.utcnow())
            hass.states.async_set("sensor.grid", "0", {"unit_of_measurement": "W"})
            data = {
                "release": RELEASE,
                "enabled": False,
                "config_revision": "selected-1",
                "plan_id": None,
                "measurements_required": True,
                "measurement_config": {
                    "revision": "selected-1",
                    "bindings": [
                        {
                            "key": "grid.power",
                            "entity_id": "sensor.grid",
                            "quantity": "power",
                            "required": True,
                            "multiplier": 1,
                            "maximum_age_s": 300,
                            "timestamp_attribute": None,
                        }
                    ],
                },
            }
            started, finish = asyncio.Event(), asyncio.Event()

            async def snapshot():
                """Return the fixed pre-upload snapshot without changing user intent."""
                return data

            async def upload(_report):
                """Hold synchronization open until explicit resume, then return its stale intent."""
                started.set()
                await finish.wait()
                return {"accepted": True, "config_revision": "stale-observation-revision"}

            monkeypatch.setattr(coordinator.client, "plan_status", snapshot)
            monkeypatch.setattr(
                coordinator.client, "measurement_config", lambda _revision: snapshot()
            )
            if upload_stage == "observations":
                monkeypatch.setattr(coordinator.client, "observations", upload)
            else:

                async def observations(_report):
                    """Allow control decisions to publish before delaying only optional cycle history."""
                    return data

                monkeypatch.setattr(coordinator.client, "observations", observations)
                monkeypatch.setattr(
                    "custom_components.open_energy_planner.appliance_history.process", upload
                )
            if upload_stage == "appliance_history":
                from custom_components.open_energy_planner.appliance_history import synchronize

                if coordinator.appliance_history_task:
                    await coordinator.appliance_history_task
                await synchronize(coordinator)
            task = asyncio.create_task(coordinator.sync())
            await asyncio.wait_for(started.wait(), 5)
            if upload_stage == "appliance_history":
                await task
            requested = dt_util.utcnow()
            coordinator.schedule.resume(requested)
            coordinator.pending_enabled = True
            finish.set()
            if upload_stage == "appliance_history":
                await coordinator.appliance_history_task
            await task
            assert coordinator.schedule.enabled is True
            assert coordinator.schedule.resume_after == requested
            assert coordinator.pending_enabled is True

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "unit,factor,mode",
    [
        ("Wh", 1000, "complete"),
        ("kWh", 1, "complete"),
        ("MWh", 0.001, "complete"),
        ("kWh", 1, "gap"),
        ("kWh", 1, "negative_difference"),
        ("kWh", 1, "missing_metadata"),
        ("kWh", 1, "missing_recorder"),
        ("kWh", 1, "multiple"),
        ("kWh", 1, "sum_only"),
        ("kWh", 1, "physical_reset"),
        ("kWh", 1, "late"),
        ("kWh", 1, "empty"),
    ],
)
def test_recorder_history_automatically_establishes_app_bonus_counter(
    unit, factor, mode, monkeypatch
):
    """Derive 2 kWh/hour per Recorder meter, or zero for a negative period difference. Missing evidence cannot be replaced with a physical manual seed."""
    from custom_components.open_energy_planner import observation_push

    monkeypatch.setattr(observation_push, "COALESCE_SECONDS", 0.01)
    monkeypatch.setattr(observation_push, "MIN_PUSH_INTERVAL_SECONDS", 0.01)

    async def scenario():
        async with running_chain(live=True, recorder=mode != "missing_recorder") as (
            hass,
            entry,
            url,
            root,
        ):
            now = dt_util.utcnow()
            start = (now - timedelta(days=2)).replace(hour=0, minute=0, second=0, microsecond=0)
            end = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
            count = int((end - start).total_seconds() / 3600)
            await energy_evidence.seed_bonus_statistics(hass, unit, factor, mode, start, end, count)
            async with ClientSession(headers={"Authorization": f"Bearer {TOKEN}"}) as session:
                await energy_evidence.configure_bonus_sources(hass, session, url, unit, mode, count)
                await energy_evidence.configure_bonus_contract(session, url, start)
                coordinator = entry.runtime_data
                await coordinator.sync()
                async with session.get(url + "/v1/bonus-counters") as response:
                    saved = await response.json()
                if mode in (
                    "complete",
                    "multiple",
                    "sum_only",
                    "physical_reset",
                    "late",
                    "gap",
                    "negative_difference",
                ):
                    await energy_evidence.assert_accepted_bonus_evidence(
                        coordinator, session, url, root, mode, saved, start, end, count
                    )
                else:
                    await energy_evidence.assert_unavailable_bonus_evidence(
                        hass, coordinator, session, url, root, mode, saved
                    )

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "reason", ["unsupported_statistics", "history_unavailable", "recorder_unavailable"]
)
def test_demand_history_fault_notifies_sensor_names_and_clears_after_recovery(reason):
    """Surface each household history fault with sorted sensor names. Preserve forecast-fault priority and dismiss the notification after recovery."""
    from unittest.mock import patch

    from homeassistant.components import persistent_notification

    async def scenario():
        """Inject app diagnostics into real HA synchronization without using production sensors or Recorder credentials."""
        async with running_chain() as (hass, entry, _url, _root):
            coordinator = entry.runtime_data
            snapshot = coordinator.client.service_requests
            demand = {"history_issues": {"sensor.z_home": reason, "sensor.a_home": reason}}

            async def with_diagnostics():
                """Keep the real authenticated snapshot while adding the app-owned history status under test."""
                data = await snapshot()
                data["demand"] = demand
                return data

            with (
                patch.object(coordinator.client, "service_requests", with_diagnostics),
                patch.object(
                    persistent_notification,
                    "async_create",
                    wraps=persistent_notification.async_create,
                ) as notify,
                patch.object(
                    persistent_notification,
                    "async_dismiss",
                    wraps=persistent_notification.async_dismiss,
                ) as dismiss,
            ):
                await coordinator.sync()
                assert coordinator.issue == "demand_history_unavailable"
                assert "sensor.a_home, sensor.z_home" in notify.call_args.args[1]
                assert "startup estimate" in notify.call_args.args[1]
                count = notify.call_count
                await coordinator.sync()
                assert notify.call_count == count
                demand["issue"] = "demand_configuration_unreadable"
                await coordinator.sync()
                assert coordinator.issue == "demand_forecast_unusable"
                assert (
                    "saved household energy configuration cannot be read"
                    in notify.call_args.args[1]
                )
                count = notify.call_count
                demand["issue"] = "demand_forecast_update_failed"
                await coordinator.sync()
                assert coordinator.issue == "demand_forecast_unusable"
                assert notify.call_count == count + 1
                assert "update retries automatically" in notify.call_args.args[1]
                assert "settings backup" not in notify.call_args.args[1]
                count = notify.call_count
                await coordinator.sync()
                assert notify.call_count == count
                demand.clear()
                demand.update(
                    {
                        "issue": "demand_boundary_inconsistent",
                        "configuration": {
                            "terms": [{"entity_id": "sensor.z_home", "sign": 1}],
                            "exclusions": [{"entity_id": "sensor.a_device", "device_id": "device"}],
                        },
                        "history_quality": {
                            "usable_hours": 0,
                            "corrected_hours": 0,
                            "rejected_hours": 24,
                        },
                    }
                )
                await coordinator.sync()
                assert coordinator.issue == "demand_boundary_inconsistent"
                message = notify.call_args.args[1]
                assert "sensor.a_device, sensor.z_home" in message
                assert "negative balances" in message
                assert "excluded from forecast training" in message
                assert "overlapping sources" in message
                assert "backup restore is not required" in message
                assert "Usable hours, when available, are retained" in message
                count = notify.call_count
                await coordinator.sync()
                assert notify.call_count == count
                demand["configuration"]["terms"] = [{"entity_id": "sensor.new_home", "sign": 1}]
                await coordinator.sync()
                assert coordinator.issue == "demand_boundary_inconsistent"
                assert notify.call_count == count + 1
                assert "sensor.new_home" in notify.call_args.args[1]
                assert "sensor.z_home" not in notify.call_args.args[1]
                count = notify.call_count
                await coordinator.sync()
                assert notify.call_count == count
                demand.clear()
                demand["history_quality"] = {
                    "usable_hours": 240,
                    "corrected_hours": 1,
                    "rejected_hours": 1,
                }
                await coordinator.sync()
                assert coordinator.issue is None
                assert coordinator.notification_message is None
                dismiss.assert_called_with(hass, f"{DOMAIN}.{entry.entry_id}")
                assert notify.call_count == count

    asyncio.run(scenario())


@pytest.mark.parametrize("power_shape", ["flat", "legacy", "transformed"])
def test_energy_configuration_leads_without_current_states_or_history(power_shape):
    """Configured grid/PV stay detected without states/history, configured power wins over inference, and no battery is invented."""
    from copy import deepcopy

    from homeassistant.auth import auth_manager_from_config
    from homeassistant.components.energy.data import async_get_manager

    from custom_components.open_energy_planner.catalogue import setup_catalogue
    from open_energy_planner.home_assistant.catalogue import HACatalogue

    async def scenario():
        """Read genuine HA Energy settings and pass the resulting catalogue through the app's wire validator."""
        async with running_chain(live=True, recorder=True) as (hass, _entry, _url, _root):
            hass.auth = await auth_manager_from_config(hass, [], [])
            assert await setup_energy(hass)
            grid = {
                "type": "grid",
                "stat_energy_from": "sensor.import_configured",
                "stat_energy_to": "sensor.export_configured",
                "stat_rate": "sensor.grid_configured",
            }
            if power_shape == "legacy":
                grid.pop("stat_rate")
                grid["power"] = [{"stat_rate": "sensor.grid_configured"}]
            if power_shape == "transformed":
                grid["power_config"] = {"stat_rate_inverted": "sensor.raw_inverted"}
            manager = await async_get_manager(hass)
            sources = [grid, {"type": "solar", "stat_energy_from": "sensor.pv_configured"}]
            await manager.async_update({"energy_sources": sources, "device_consumption": []})
            configured_sources = deepcopy(manager.data["energy_sources"])
            body = await setup_catalogue(hass)
            hints = body["suggestions"]
            assert hints["energy_status"] == "ready"
            expected_power = (
                "sensor.raw_inverted_inverted"
                if power_shape == "transformed"
                else "sensor.grid_configured"
            )
            assert hints["grid_power"] == expected_power
            assert hints["solar_sources"] == ["sensor.pv_configured"]
            assert hints["batteries"] == []
            assert hints["soc"] == []
            assert body["history"] == []
            assert {entity_item["entity_id"] for entity_item in body["entities"]} >= {
                "sensor.import_configured",
                "sensor.export_configured",
                "sensor.pv_configured",
                expected_power,
            }
            HACatalogue().receive(body, dt_util.utcnow())
            assert manager.data["energy_sources"] == configured_sources

    asyncio.run(scenario())


@pytest.mark.parametrize("history_days,second_history_days", [(7, None), (365, None), (30, 10)])
def test_setup_reuses_actual_energy_preferences_and_recorder_history(
    history_days, second_history_days, monkeypatch
):
    """Real Recorder endpoints preserve a week/year total and align differently aged meters to one common period."""

    async def scenario():
        async with running_chain(live=True, recorder=True) as (hass, entry, url, _root):
            manager, channels, sources, start, end = await energy_evidence.configure_setup_meters(
                hass, history_days, second_history_days
            )
            await energy_evidence.seed_setup_meter_statistics(hass, channels, end)
            expected_days = second_history_days or history_days
            body = await energy_evidence.assert_setup_recorder_windows(
                monkeypatch, hass, channels, start, end, history_days, expected_days
            )
            await energy_evidence.assert_setup_annual_estimate(
                url, body, history_days, second_history_days, expected_days
            )
            assert manager.data["energy_sources"] == sources
            assert not entry.options

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "delta,accepted",
    [(-4.7e-10, True), (-1e-7, False), (0.25, True), (float("nan"), False), (4_000_001, False)],
)
@pytest.mark.parametrize("period", ["5minute", "hour"])
def test_settlement_bridge_counter_roundoff_never_admits_resets(
    monkeypatch, delta, accepted, caplog, period
):
    """Sub-micro-Wh noise becomes zero. Real decreases and nonfinite sums remain uncovered."""
    from custom_components.open_energy_planner import settlement as bridge_module

    caplog.set_level(logging.DEBUG, logger=bridge_module.__name__)

    async def scenario():
        """Read large cumulative kWh endpoints through the real Recorder executor, with independent supplied deltas."""
        async with running_chain(live=True, recorder=True) as (hass, _entry, _url, _root):
            start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=2)
            entity = "sensor.settlement_import"
            monkeypatch.setattr(
                bridge_module,
                "get_metadata",
                lambda *_args, **_kwargs: {
                    entity: (1, {"has_sum": True, "unit_of_measurement": "kWh"})
                },
            )

            def statistics(*_args):
                """Supply precise quarter endpoints with a deliberately nonmonotone or invalid second sum."""
                if _args[4] != period:
                    return {entity: []}
                return {
                    entity: [
                        {
                            "start": (start + timedelta(minutes=offset)).timestamp()
                            - (3600 if period == "hour" else 300),
                            "sum": total,
                            "state": total,
                        }
                        for offset, total in [
                            (0, 55771.70358119747),
                            (60 if period == "hour" else 15, 55771.70358119747 + delta),
                        ]
                    ]
                }

            monkeypatch.setattr(bridge_module, "statistics_during_period", statistics)
            report = await bridge_module.SettlementBridge(hass).capture(
                {
                    "version": "roundoff",
                    "start": start.isoformat(),
                    "end": (start + timedelta(minutes=15)).isoformat(),
                    "bindings": {
                        "terms": [{"entity_id": entity, "sign": 1}],
                        "solar": [],
                        "batteries": [],
                        "imports": [entity],
                        "exports": [],
                    },
                }
            )
            if accepted:
                assert report["frames"][0]["channels"][entity] == pytest.approx(
                    max(0, delta) / (4 if period == "hour" else 1), abs=1e-10
                )
                assert report["frames"][0]["quality"] == (
                    "estimated_hourly" if period == "hour" else "recorded"
                )
            else:
                assert report["frames"] == []
                assert report["scanned_until"] == (start + timedelta(minutes=15)).isoformat()
                expected = (
                    "Settlement statistics have a gap: sensor.settlement_import"
                    if period == "hour" and delta != 4_000_001
                    else "Invalid settlement sum: sensor.settlement_import"
                )
                assert any(
                    record.levelno == logging.DEBUG and expected in record.getMessage()
                    for record in caplog.records
                )

    asyncio.run(scenario())


@pytest.mark.parametrize("soc", ["unavailable", "nan", "90"])
def test_settlement_bridge_captures_ac_energy_without_historical_soc(monkeypatch, soc):
    """Missing or invalid SoC cannot block two measured AC quarters or label their energy as estimated."""
    from custom_components.open_energy_planner import settlement as bridge_module

    async def scenario():
        """Read independent five-minute cumulative energy through Recorder ownership, without any SoC history."""
        async with running_chain(live=True, recorder=True) as (hass, _entry, _url, _root):
            start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=2)
            entities = ["sensor.import", "sensor.charge", "sensor.discharge"]
            monkeypatch.setattr(
                bridge_module,
                "get_metadata",
                lambda *_args, **_kwargs: {
                    entity: (index, {"has_sum": True, "unit_of_measurement": "kWh"})
                    for index, entity in enumerate(entities)
                },
            )

            def statistics(*arguments):
                """Each channel rises .10 kWh per five minutes, making a measured quarter .30 kWh."""
                return {
                    entity: [
                        {
                            "start": (start + timedelta(minutes=offset - 5)).timestamp(),
                            "sum": 100 + offset / 50,
                            "state": 100 + offset / 50,
                        }
                        for offset in range(0, 35, 5)
                    ]
                    for entity in entities
                }

            monkeypatch.setattr(bridge_module, "statistics_during_period", statistics)
            hass.states.async_set("sensor.soc", soc, {"unit_of_measurement": "%"})
            request = {
                "version": "measured-ac-without-soc",
                "start": start.isoformat(),
                "end": (start + timedelta(minutes=30)).isoformat(),
                "bindings": {
                    "terms": [
                        {"entity_id": entity, "sign": -1 if entity == "sensor.charge" else 1}
                        for entity in entities
                    ],
                    "solar": [],
                    "imports": ["sensor.import"],
                    "exports": [],
                    "batteries": [
                        {
                            "device_id": "battery",
                            "soc_entity": "sensor.soc",
                            "energy_entity": "sensor.discharge",
                            "charge_energy_entity": "sensor.charge",
                        }
                    ],
                },
            }
            report = await bridge_module.SettlementBridge(hass).capture(request)
            assert len(report["frames"]) == 2
            assert report["scanned_until"] == (start + timedelta(minutes=30)).isoformat()
            for row in report["frames"]:
                assert row["battery_start"] == row["battery_end"] == {}
                assert row["quality"] == "recorded"
                assert row["channels"] == pytest.approx({entity: 0.30 for entity in entities})

            first_only = {
                **report,
                "frames": report["frames"][:1],
                "scanned_until": (start + timedelta(minutes=15)).isoformat(),
            }
            monkeypatch.setattr(
                bridge_module, "MAX_SETTLEMENT_REPORT_BYTES", len(json.dumps(first_only).encode())
            )
            limited = await bridge_module.SettlementBridge(hass).capture(request)
            assert limited == first_only

    asyncio.run(scenario())


@pytest.mark.parametrize("minute", [0, 15, 30, 45])
def test_settlement_bridge_reads_native_recorder_and_labels_hourly_reconstruction(minute):
    """Real Recorder hourly sums produce two 1-kWh quarters, explicitly estimated, without touching Energy or physical devices."""
    from homeassistant.auth import auth_manager_from_config
    from homeassistant.components.energy.data import async_get_manager
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.models import StatisticMeanType
    from homeassistant.components.recorder.statistics import async_import_statistics

    from custom_components.open_energy_planner.settlement import SettlementBridge

    async def scenario():
        """Use the pinned HA Recorder API and an installation without storage, so no SoC is invented."""
        async with running_chain(live=True, recorder=True) as (hass, _entry, _url, _root):
            hass.auth = await auth_manager_from_config(hass, [], [])
            assert await setup_energy(hass)
            manager = await async_get_manager(hass)
            await manager.async_update(
                {
                    "energy_sources": [
                        {
                            "type": "grid",
                            "flow_from": [{"stat_energy_from": "sensor.settlement_import"}],
                            "flow_to": [],
                        }
                    ],
                    "device_consumption": [],
                }
            )
            hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=3)
            start = hour + timedelta(minutes=minute)
            async_import_statistics(
                hass,
                {
                    "statistic_id": "sensor.settlement_import",
                    "source": "recorder",
                    "name": None,
                    "has_sum": True,
                    "mean_type": StatisticMeanType.NONE,
                    "unit_of_measurement": "kWh",
                    "unit_class": "energy",
                },
                [
                    {
                        "start": hour - timedelta(hours=1) + timedelta(hours=index_item),
                        "sum": 100 + 4 * index_item,
                        "state": 100 + 4 * index_item,
                    }
                    for index_item in range(3)
                ],
            )
            await get_instance(hass).async_block_till_done()
            before = list(manager.data["energy_sources"])
            bridge = SettlementBridge(hass)
            capture_request = {
                "version": "capture-1",
                "start": start.isoformat(),
                "end": (start + timedelta(minutes=30)).isoformat(),
                "bindings": {
                    "terms": [{"entity_id": "sensor.settlement_import", "sign": 1}],
                    "solar": [],
                    "batteries": [],
                },
            }
            report = await bridge.capture(capture_request)
            assert report is not None
            assert await bridge.capture(capture_request) is None
            retried = await bridge.capture({**capture_request, "version": "capture-2"})
            assert retried is not None
            assert retried["request_version"] == "capture-2"
            assert await bridge.capture(capture_request) is None
            assert report["imports"] == ["sensor.settlement_import"]
            assert len(report["frames"]) == 2
            assert [flow["channels"]["sensor.settlement_import"] for flow in report["frames"]] == [
                1,
                1,
            ]
            assert all(flow["quality"] == "estimated_hourly" for flow in report["frames"])
            assert all(
                flow["battery_start"] == flow["battery_end"] == {} for flow in report["frames"]
            )
            assert manager.data["energy_sources"] == before

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "request_key,bridge_attribute",
    [
        ("settlement_request", "settlement_bridge"),
        ("forecast_quality_request", "forecast_history_bridge"),
        ("monthly_peak_request", "monthly_peak_bridge"),
    ],
)
@pytest.mark.parametrize("failure", [ValueError, TimeoutError])
def test_optional_history_failure_does_not_interrupt_command_synchronization(
    monkeypatch, failure, request_key, bridge_attribute
):
    """Malformed or timed-out optional history capture leaves the valid control plan accepted and synchronization healthy."""

    async def scenario():
        """Inject only an optional history-read failure into the real HA coordinator."""
        from unittest.mock import Mock

        async with running_chain() as (_hass, entry, _url, _root):
            coordinator = entry.runtime_data
            snapshot = coordinator.client.service_requests
            original = coordinator.schedule.plan.plan_id
            attempted = asyncio.Event()
            install = Mock(wraps=coordinator.schedule.install_candidate)
            monkeypatch.setattr(coordinator.schedule, "install_candidate", install)

            async def pending_snapshot():
                """Keep the real plan response while requesting a faulty optional settlement transfer."""
                data = await snapshot()
                data[request_key] = {"version": "unusable-capture"}
                return data

            async def failed_capture(_request):
                """Emulate an independent history-read problem, not a planner or authentication failure."""
                attempted.set()
                assert coordinator.schedule.plan.plan_id == original
                raise failure("Settlement fixture failure")

            monkeypatch.setattr(coordinator.client, "service_requests", pending_snapshot)
            monkeypatch.setattr(getattr(coordinator, bridge_attribute), "capture", failed_capture)
            await coordinator.sync()
            assert attempted.is_set()
            install.assert_not_called()
            assert coordinator.issue is None
            assert coordinator.schedule.plan.plan_id == original

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "request_key,bridge_attribute",
    [
        ("settlement_request", "settlement_bridge"),
        ("forecast_quality_request", "forecast_history_bridge"),
    ],
)
def test_optional_history_wait_cannot_override_newer_resume_intent(
    monkeypatch, request_key, bridge_attribute
):
    """Finishing optional history capture after explicit resume never reapplies or acknowledges an older control response."""

    from unittest.mock import AsyncMock, Mock

    async def scenario():
        """Change user intent during only the optional history await, keeping the actual HA/app chain."""
        async with running_chain() as (_hass, entry, _url, _root):
            coordinator = entry.runtime_data
            coordinator.schedule.pause(dt_util.utcnow())
            snapshot = coordinator.client.service_requests
            started, finish = asyncio.Event(), asyncio.Event()

            async def pending_snapshot():
                """Expose a pending optional capture on a valid but pre-resume snapshot."""
                data = await snapshot()
                data[request_key] = {"version": "delayed-history"}
                return data

            async def capture(_request):
                """Wait while a user resumes without providing a fake history batch."""
                started.set()
                await finish.wait()

            monkeypatch.setattr(coordinator.client, "service_requests", pending_snapshot)
            monkeypatch.setattr(getattr(coordinator, bridge_attribute), "capture", capture)
            task = asyncio.create_task(coordinator.sync())
            await asyncio.wait_for(started.wait(), 5)
            installed = Mock(wraps=coordinator.schedule.install_candidate)
            acknowledged = AsyncMock(wraps=coordinator.client.acknowledge)
            monkeypatch.setattr(coordinator.schedule, "install_candidate", installed)
            monkeypatch.setattr(coordinator.client, "acknowledge", acknowledged)
            requested = dt_util.utcnow()
            coordinator.schedule.resume(requested)
            coordinator.pending_enabled = True
            finish.set()
            await task
            assert coordinator.schedule.resume_after == requested
            assert coordinator.pending_enabled is True
            installed.assert_not_called()
            acknowledged.assert_not_awaited()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "domain,endpoint",
    [
        ("forecast_quality_request", "/v1/forecast-quality/history"),
        ("bonus_history", "/v1/history"),
    ],
)
def test_unload_prevents_post_after_recorder_history_capture(monkeypatch, domain, endpoint):
    """Unload drains the Recorder read without starting a history upload in either loop."""

    async def scenario():
        """Hold a real capture result until the entry has begun to unload."""
        async with running_chain(recorder=True) as (hass, entry, _url, _root):
            coordinator = entry.runtime_data
            request = coordinator.client.request
            bridge = (
                coordinator.forecast_history_bridge
                if domain == "forecast_quality_request"
                else coordinator.history_bridge
            )
            capture = bridge.capture
            captured, release = asyncio.Event(), asyncio.Event()
            uploads = []
            end = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
            history = {
                "version": "unload-recorder-history",
                "entity_id": "sensor.unload_history_missing_statistics",
                "start": (end - timedelta(hours=2)).isoformat(),
                "end": end.isoformat(),
            }

            async def pending(method, path, body=None):
                """Request a real Recorder read and record any attempted history upload."""
                if path == endpoint:
                    uploads.append(body)
                response = await request(method, path, body)
                if path == "/v1/ha/requests":
                    response[domain] = (
                        history if domain == "forecast_quality_request" else {"request": history}
                    )
                return response

            async def gated_capture(body):
                """Keep the upload caller waiting after Recorder returns a sendable report."""
                report = await capture(body)
                assert report == {
                    "request_version": history["version"],
                    "error": "unsupported_statistics",
                }
                captured.set()
                await release.wait()
                return report

            monkeypatch.setattr(coordinator.client, "request", pending)
            monkeypatch.setattr(bridge, "capture", gated_capture)
            synchronizing = asyncio.create_task(coordinator.sync_services())
            unloading = None
            try:
                await asyncio.wait_for(captured.wait(), timeout=10)
                unloading = asyncio.create_task(hass.config_entries.async_unload(entry.entry_id))
                async with asyncio.timeout(10):
                    while not coordinator.closed:
                        await asyncio.sleep(0)
                assert not unloading.done()
            finally:
                release.set()
                await synchronizing
                if unloading is not None:
                    assert await unloading
            assert uploads == []

    asyncio.run(scenario())


async def _select_quality_reader(client, entity):
    """Select one physical source through the ordinary HA catalogue and app settings."""
    from tests.ha_contract.support.metadata import setup_metadata

    catalogue = setup_metadata()
    catalogue["entities"].append(
        {
            "entity_id": entity,
            "name": "Recorder quality input",
            "device_id": "quality-test-device",
            "unit": "kWh",
            "device_class": "energy",
            "state_class": "total_increasing",
        }
    )
    catalogue["suggestions"]["consumers"] = [{"entity_id": entity, "upstream": None}]
    await client.request("POST", "/v1/ha/catalogue", catalogue)
    consumers = await client.request("GET", "/v1/consumers")
    await client.request(
        "PUT",
        "/v1/consumers",
        {
            "selected": [{"entity_id": entity, "weather_sensitive": False}],
            "expected_version": consumers["version"],
        },
    )


async def _seed_quality_hours(hass, entity, start):
    """Write four original hourly Recorder endpoints, each exactly two kWh apart."""
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.models import StatisticMeanType
    from homeassistant.components.recorder.statistics import async_import_statistics

    hass.states.async_set(
        entity,
        "36",
        {"unit_of_measurement": "kWh", "device_class": "energy", "state_class": "total_increasing"},
    )
    await hass.async_block_till_done()
    async_import_statistics(
        hass,
        {
            "statistic_id": entity,
            "source": "recorder",
            "name": None,
            "has_sum": True,
            "mean_type": StatisticMeanType.NONE,
            "unit_of_measurement": "kWh",
            "unit_class": "energy",
        },
        [
            {
                "start": start + timedelta(hours=index),
                "sum": 10 + 2 * index,
                "state": 30 + 2 * index,
            }
            for index in range(4)
        ],
    )
    await get_instance(hass).async_block_till_done()


def test_forecast_quality_receipt_keeps_recorder_source_and_original_hours():
    """Accept real HA Recorder endpoints over HTTP and restore their source-bound deltas."""
    from custom_components.open_energy_planner.history import HistoryBridge
    from open_energy_planner.forecast_quality.history import HistoryArchive
    from open_energy_planner.storage.adapters.documents import SqlDocuments
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import archive_engine

    async def scenario():
        """Read the actual current request, upload its evidence and reopen the same archive."""
        async with running_chain(live=True, recorder=True, fixture_devices=False) as (
            hass,
            entry,
            _url,
            root,
        ):
            coordinator = entry.runtime_data
            coordinator.plan_watch_task.cancel()
            client = coordinator.client
            entity = "sensor.forecast_quality_recorder"
            await _select_quality_reader(client, entity)
            services = await client.request("GET", "/v1/ha/requests")
            pending = services["forecast_quality_request"]
            assert pending["entity_id"] == entity
            end = datetime.fromisoformat(pending["end"])
            start = end - timedelta(hours=4)
            await _seed_quality_hours(hass, entity, start)
            report = await HistoryBridge(hass).capture(pending)
            assert "hours" in report, report
            assert report["hours"][-1] == [(end - timedelta(hours=1)).timestamp(), 16, 36]
            assert await client.request("POST", "/v1/forecast-quality/history", report) == {
                "accepted": True
            }
            engine = archive_engine(root / "app")
            try:
                restored = HistoryArchive(SqlDocuments(engine, "demand"))
                binding = {"entity_id": entity, "version": pending["configuration_version"]}
                actual, received = restored.read(binding, start + timedelta(hours=1), end)
            finally:
                engine.dispose()
            assert actual == {start + timedelta(hours=index): 2 for index in range(1, 4)}
            assert received is not None

    asyncio.run(scenario())


def test_appliance_learning_reads_real_recorder_power_and_energy_units(monkeypatch):
    """Recorder statistics convert kW/Wh to W/kWh, keeping negative power and missing energy unknown."""
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.db_schema import StatisticsShortTerm
    from homeassistant.components.recorder.models import StatisticMeanType

    from custom_components.open_energy_planner import appliance_history
    from custom_components.open_energy_planner.appliance_history import capture

    async def scenario():
        """Preserve positive power after a negative mean and retain missing readings as None, never zero."""
        async with running_chain(recorder=True, fixture_devices=False) as (
            hass,
            _,
            _,
            _,
        ):
            start = (dt_util.utcnow() - timedelta(days=1)).replace(
                hour=9, minute=0, second=0, microsecond=0
            )
            recorder = get_instance(hass)
            energy_entity, power_entity = "sensor.cycle_energy", "sensor.cycle_power"
            recorder.async_import_statistics(
                {
                    "statistic_id": energy_entity,
                    "name": "Energy",
                    "source": "recorder",
                    "unit_of_measurement": "Wh",
                    "unit_class": "energy",
                    "has_sum": True,
                    "mean_type": StatisticMeanType.NONE,
                },
                [
                    {"start": start, "sum": 1000, "state": 1000},
                    {"start": start + timedelta(minutes=5), "sum": 1100, "state": 1100},
                ],
                StatisticsShortTerm,
            )
            recorder.async_import_statistics(
                {
                    "statistic_id": power_entity,
                    "name": "Power",
                    "source": "recorder",
                    "unit_of_measurement": "kW",
                    "unit_class": "power",
                    "has_sum": False,
                    "mean_type": StatisticMeanType.ARITHMETIC,
                },
                [
                    {
                        "start": start + timedelta(minutes=interval_index * 5),
                        "mean": mean_power,
                        "min": mean_power,
                        "max": mean_power,
                    }
                    for interval_index, mean_power in enumerate((1.2, -0.01, 1.2, 1.2))
                ],
                StatisticsShortTerm,
            )
            await recorder.async_block_till_done()
            rows = await capture(hass, energy_entity, power_entity, dt_util.utcnow())
            assert len(rows) == 4
            assert [row["power_w"] for row in rows] == [1200, None, 1200, 1200]
            assert [row["kwh"] for row in rows] == [1, 1.1, None, None]
            assert rows[0]["at"] == start.isoformat()
            original_statistics = appliance_history.statistics_during_period

            def faulted_statistics(*arguments, **keywords):
                """Inject a numeric source fault after the real Recorder query and unit conversion."""
                result = original_statistics(*arguments, **keywords)
                result[energy_entity][1]["sum"] = float("inf")
                result[power_entity][0]["mean"] = float("nan")
                return result

            monkeypatch.setattr(appliance_history, "statistics_during_period", faulted_statistics)
            faulted = await capture(hass, energy_entity, power_entity, dt_util.utcnow())
            assert faulted[0]["power_w"] is None and faulted[1]["kwh"] is None
            assert faulted[2]["power_w"] == 1200
            json.dumps(faulted, allow_nan=False)

    asyncio.run(scenario())


@pytest.mark.parametrize("fine_fault", [None, "timeout", "upload"])
def test_hourly_recorder_backlog_automatically_admits_provisional_planning_profile(
    monkeypatch, fine_fault
):
    """Real hourly Recorder history supplies a provisional model even when fine capture or ingestion fails."""
    from custom_components.open_energy_planner import appliance_history

    reads, original_capture = [], appliance_history.capture_range

    async def measured_capture(hass, pair, window, **keywords):
        """Retain real Recorder execution while observing its independent discovery/read budgets."""
        reads.append((window.period, keywords.get("timeout_seconds", 20)))
        if window.period == "5minute":
            if fine_fault == "timeout":
                raise TimeoutError("Fixture fine-history read timed out")
            if fine_fault == "upload":
                return [{"at": window.start.isoformat()}]
        return await original_capture(hass, pair, window, **keywords)

    monkeypatch.setattr(appliance_history, "capture_range", measured_capture)

    async def scenario():
        async with running_chain(live=True, recorder=True, fixture_devices=False) as (
            hass,
            entry,
            _url,
            _root,
        ):
            entity, power = "sensor.old_washer_energy", "sensor.old_washer_power"
            await appliance_evidence.configure_hourly_washer(hass, entry, entity, power)
            await appliance_evidence.seed_hourly_washer_history(hass, entity, power)
            coordinator = entry.runtime_data
            await appliance_evidence.select_hourly_washer(hass, coordinator, entity, power)
            await appliance_evidence.assert_specialist_ownership_excludes_washer(
                monkeypatch, coordinator, entity, power, reads
            )
            await appliance_evidence.assert_hourly_backlog_admitted(coordinator, fine_fault, reads)

    asyncio.run(scenario())


def test_background_appliance_scan_does_not_hold_sync_open_and_is_cancelled_on_close(monkeypatch):
    """A slow historical reader never blocks scheduling or creates duplicate workers, and unload cancels it."""
    from unittest.mock import AsyncMock

    from custom_components.open_energy_planner import appliance_history

    original_process = appliance_history.process

    async def scenario():
        """Pause the optional worker while genuine coordinator state and lifecycle remain responsive."""
        async with running_chain(fixture_devices=False) as (_, entry, _, _):
            coordinator = entry.runtime_data
            if coordinator.appliance_history_task:
                await coordinator.appliance_history_task
            entered, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

            async def delayed(_coordinator):
                """Keep the worker busy until unload, recording cancellation rather than swallowing it."""
                entered.set()
                try:
                    await release.wait()
                finally:
                    cancelled.set()

            monkeypatch.setattr(appliance_history, "process", delayed)
            await asyncio.wait_for(appliance_history.synchronize(coordinator), 0.5)
            await entered.wait()
            task = coordinator.appliance_history_task
            await appliance_history.synchronize(coordinator)
            assert coordinator.appliance_history_task is task
            await coordinator.close()
            assert cancelled.is_set() and task.cancelled()
            await appliance_history.synchronize(coordinator)
            assert coordinator.appliance_history_task is task
            coordinator.consumer_forecasts = {
                "selected": [{"entity_id": "sensor.old_energy"}],
                "options": [{"entity_id": "sensor.old_energy", "power_entity": "sensor.old_power"}],
            }
            reader = AsyncMock()
            monkeypatch.setattr(coordinator.client, "request", reader)
            await original_process(coordinator)
            reader.assert_not_awaited()

    asyncio.run(scenario())


def test_appliance_history_timer_runs_when_command_synchronization_fails(monkeypatch):
    """A failed plan exchange cannot starve the independently registered history timer."""
    from custom_components.open_energy_planner import appliance_history
    from custom_components.open_energy_planner import coordinator as coordinator_module
    from custom_components.open_energy_planner.client import AuthenticationError

    callbacks = []
    original_track = coordinator_module.async_track_time_interval

    def track(hass, action, interval):
        """Retain actual timer registration and expose the callback for a deterministic tick."""
        callbacks.append((action, interval))
        return original_track(hass, action, interval)

    monkeypatch.setattr(coordinator_module, "async_track_time_interval", track)

    async def scenario():
        """Fire real HA time listeners after an unrelated rejected plan request, without manually starting history."""
        async with running_chain(fixture_devices=False) as (_, entry, _, _):
            coordinator = entry.runtime_data
            if coordinator.appliance_history_task:
                await coordinator.appliance_history_task
            entered = asyncio.Event()

            async def read_history(_coordinator):
                """Observe the timer-owned worker without accessing devices or changing control state."""
                entered.set()

            async def failed_snapshot():
                """Represent the independent command path rejecting the current connection."""
                raise AuthenticationError("Synthetic command exchange failure")

            monkeypatch.setattr(appliance_history, "process", read_history)
            monkeypatch.setattr(coordinator.client, "plan_status", failed_snapshot)
            await coordinator.sync()
            assert not entered.is_set()
            ticks = [action for action, interval in callbacks if interval == timedelta(seconds=60)]
            assert ticks, "History owns a separate one-minute timer"
            for action in ticks:
                await action(dt_util.utcnow() + timedelta(seconds=61))
            await asyncio.wait_for(entered.wait(), 5)
            await coordinator.appliance_history_task
            assert coordinator.issue is not None

    asyncio.run(scenario())


def test_native_appliance_sensors_keep_the_measured_partial_phase():
    """Native HA entities show 35 minutes and 7/12 kWh, while a legacy three-quarter profile remains 45 minutes."""
    from types import SimpleNamespace

    from custom_components.open_energy_planner.appliances import ApplianceSensor, profile_duration

    start = dt_util.utcnow()
    profile = {"power_w": [1000, 1000, 1000], "measured_duration_seconds": 2100}
    coordinator = SimpleNamespace(
        entry=SimpleNamespace(entry_id="test-entry", data={"url": "http://127.0.0.1:8100"}),
        appliances={
            "devices": [
                {
                    "entity_id": "sensor.example_energy",
                    "profile": profile,
                    "task": {"scheduled_start": start.isoformat()},
                }
            ]
        },
    )
    duration = ApplianceSensor(
        coordinator, "sensor.example_energy", "Example washer", "cycle_duration"
    )
    energy = ApplianceSensor(coordinator, "sensor.example_energy", "Example washer", "cycle_energy")
    completion = ApplianceSensor(
        coordinator, "sensor.example_energy", "Example washer", "planned_completion"
    )
    assert duration.native_value == 35
    assert energy.native_value == pytest.approx(7 / 12)
    assert completion.native_value == start + timedelta(minutes=35)
    profile.pop("measured_duration_seconds")
    assert duration.native_value == 45
    assert energy.native_value == pytest.approx(0.75)
    for invalid in (True, float("nan"), 1800, 2701):
        with pytest.raises(ValueError, match="Invalid measured cycle duration"):
            profile_duration({**profile, "measured_duration_seconds": invalid})
    profile.update(power_w=[1000] * 7, phase_seconds=300)
    assert duration.native_value == 35
    assert energy.native_value == pytest.approx(7 / 12)
    assert completion.native_value == start + timedelta(minutes=35)
    for invalid in (True, 0, 60, 600, 3600):
        with pytest.raises(ValueError, match="Invalid cycle phase duration"):
            profile_duration({**profile, "phase_seconds": invalid})


@pytest.mark.parametrize("fault", ["authentication", "release"])
@pytest.mark.parametrize("completion", ["synchronize", "unload"])
def test_background_connection_fault_is_consumed_once_without_poisoning_recovery(
    monkeypatch, fault, completion
):
    """Known connection faults reach existing recovery once. They cannot prevent unload or poison later jobs."""
    from custom_components.open_energy_planner import appliance_history
    from custom_components.open_energy_planner.client import (
        AuthenticationError,
        ReleaseMismatchError,
    )

    async def scenario():
        """Fail only the optional appliance read of a genuine coordinator, leaving its lifecycle requests intact."""
        async with running_chain(fixture_devices=False) as (_, entry, _, _):
            coordinator = entry.runtime_data
            if coordinator.appliance_history_task:
                await coordinator.appliance_history_task
            coordinator.consumer_forecasts = {
                "selected": [{"entity_id": "sensor.old_energy"}],
                "options": [{"entity_id": "sensor.old_energy", "power_entity": "sensor.old_power"}],
            }
            original = coordinator.client.request
            error = AuthenticationError if fault == "authentication" else ReleaseMismatchError

            async def failed_read(method, path, body=None):
                """Represent an authenticated optional endpoint rejecting this peer or release identity."""
                if path == "/v1/appliances":
                    raise error("Fixture connection requires recovery")
                return await original(method, path, body)

            monkeypatch.setattr(coordinator.client, "request", failed_read)
            await appliance_history.synchronize(coordinator)
            with pytest.raises(error):
                await coordinator.appliance_history_task
            if completion == "unload":
                await coordinator.close()
                return
            with pytest.raises(error):
                await appliance_history.synchronize(coordinator)
            assert coordinator.appliance_history_task is None
            monkeypatch.setattr(coordinator.client, "request", original)
            await appliance_history.synchronize(coordinator)
            await coordinator.appliance_history_task

    asyncio.run(scenario())


def test_malformed_appliance_history_response_does_not_block_integration_unload(monkeypatch):
    """Unload a real config entry after the optional history task receives an invalid reply."""
    from homeassistant.config_entries import ConfigEntryState

    from custom_components.open_energy_planner import appliance_history, client

    async def scenario():
        """Limit the response fault to the appliance history task."""
        async with running_chain(fixture_devices=False) as (hass, entry, _, _):
            coordinator = entry.runtime_data
            if coordinator.appliance_history_task:
                await coordinator.appliance_history_task
            read_response = client._read_response_object

            async def invalid_history_response(response, path):
                """Reject only the same response type the normal client decoder validates."""
                if path == "/v1/appliances":
                    raise ValueError("Invalid app response")
                return await read_response(response, path)

            monkeypatch.setattr(client, "_read_response_object", invalid_history_response)
            await appliance_history.synchronize(coordinator)
            await asyncio.wait([coordinator.appliance_history_task])

            assert await hass.config_entries.async_unload(entry.entry_id)
            assert entry.state is ConfigEntryState.NOT_LOADED

    asyncio.run(scenario())
