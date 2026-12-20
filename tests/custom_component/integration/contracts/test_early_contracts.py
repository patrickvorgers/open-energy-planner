"""Run early real HA contracts for setup, history conservation and command invalidation."""

import asyncio
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime, timedelta

import pytest

from tests.database.support.archive import list_documents

pytest.importorskip(
    "homeassistant", reason="Real HA integration suite runs in the pinned container"
)

from aiohttp import ClientSession
from homeassistant.util import dt as dt_util

from custom_components.open_energy_planner.const import DOMAIN
from tests.custom_component.support.chain import (
    TOKEN,
    app_write,
    configure_energy,
    find,
    running_chain,
    wait_for_active_command,
)


def test_changed_revision_in_observation_response_revokes_old_commands_immediately(monkeypatch):
    """Change revision during observation upload. Reject the reply and make old command entities unavailable immediately."""

    async def scenario():
        """Return a changed revision during observation upload and inspect immediate command revocation."""
        async with running_chain() as (hass, entry, _url, _root):
            coordinator = entry.runtime_data
            hass.states.async_set("sensor.grid", "0", {"unit_of_measurement": "W"})
            from custom_components.open_energy_planner.observation_bridge import ObservationBridge

            configuration = {
                "revision": "demo-1",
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
            }

            coordinator.observation_bridge = ObservationBridge(hass.states, configuration)

            async def upload(_report):
                """Simulate a changed configuration revision in the observation transport reply."""
                return {"accepted": True, "config_revision": "changed-while-uploading"}

            monkeypatch.setattr(coordinator.client, "observations", upload)
            assert not await coordinator.sync_observations()
            assert coordinator.schedule.plan is None
            assert find(hass, "battery_power_target").state == "unavailable"

    asyncio.run(scenario())


@pytest.mark.parametrize("intent_changed", [False, True])
def test_service_ev_reply_is_admitted_only_for_current_intent(monkeypatch, intent_changed):
    """A changed EV intent keeps the local revision and skips subsequent service updates."""
    from tests.app.ev.support.devices import settings

    async def scenario():
        """Return controlled EV transport data through a real synchronized coordinator."""
        async with running_chain() as (_hass, entry, _url, _root):
            coordinator = entry.runtime_data
            service_requests = coordinator.client.service_requests
            request = coordinator.client.request
            vehicle = {
                **settings()["vehicles"][0],
                "name": "Synthetic car",
                "next_departure": (dt_util.utcnow() + timedelta(hours=1)).isoformat(),
            }

            async def pending():
                """Provide a distinct service EV revision and invalid optional consumer data."""
                data = await service_requests()
                data["ev"] = {
                    "configuration_version": "configuration",
                    "revision": "received",
                    "vehicles": [vehicle],
                    "points": [],
                }
                data["consumers"] = {"result": {"status": True}}
                return data

            async def reply(method, path, body=None):
                """Change intent at the actual send boundary before returning the reply."""
                if path != "/v1/ev/observations":
                    return await request(method, path, body)
                assert body["configuration_version"] == "configuration"
                assert [reading["id"] for reading in body["vehicles"]] == [vehicle["id"]]
                if intent_changed:
                    coordinator.ev_intent_generation += 1
                return {
                    "configuration_version": "configuration",
                    "revision": "reply",
                    "vehicles": [vehicle],
                    "points": [],
                }

            monkeypatch.setattr(coordinator.client, "service_requests", pending)
            monkeypatch.setattr(coordinator.client, "request", reply)
            prior_forecast = {"options": [{"entity_id": "sensor.retained", "name": "Retained"}]}
            coordinator.consumer_forecasts = prior_forecast
            await coordinator.sync_services()
            assert coordinator.ev["revision"] == ("received" if intent_changed else "reply")
            assert coordinator.consumer_forecasts == (prior_forecast if intent_changed else {})

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "domain,bridge_name,endpoint,receipt,expected",
    [
        (
            "bonus_history",
            "history_bridge",
            "/v1/history",
            {"issue": "bonus-issue", "diagnostics": {"status": "ignored"}},
            {"issue": "bonus-issue"},
        ),
        (
            "demand",
            "demand_history_bridge",
            "/v1/demand/history",
            {"diagnostics": {"status": "complete"}},
            {"status": "complete"},
        ),
        (
            "solar",
            "solar_history_bridge",
            "/v1/solar/history",
            {"diagnostics": ["invalid"]},
            {"request": {"id": "pending"}},
        ),
    ],
)
def test_optional_history_updates_only_its_admitted_diagnostic(
    monkeypatch, domain, bridge_name, endpoint, receipt, expected
):
    """The three optional receipt paths retain their distinct diagnostic admission rules."""

    async def scenario():
        """Capture a single requested history through real service synchronization."""
        async with running_chain() as (_hass, entry, _url, _root):
            coordinator = entry.runtime_data
            service_requests = coordinator.client.service_requests
            request = coordinator.client.request
            sent = []

            async def pending():
                """Preserve the original service document and supply one optional history."""
                data = await service_requests()
                data[domain] = {"request": {"id": "pending"}}
                return data

            async def capture(request):
                """Return synthetic evidence for the single pending request."""
                assert request == {"id": "pending"}
                return {"observed": "synthetic"}

            async def reply(method, path, body=None):
                """Record the tested upload and leave the other routes untouched."""
                if path != endpoint:
                    return await request(method, path, body)
                sent.append((method, body))
                return receipt

            monkeypatch.setattr(coordinator.client, "service_requests", pending)
            monkeypatch.setattr(coordinator.client, "request", reply)
            monkeypatch.setattr(getattr(coordinator, bridge_name), "capture", capture)
            await wait_for_active_command(coordinator)
            command = coordinator.projection.command
            await coordinator.sync_services()
            assert sent == [("POST", {"observed": "synthetic"})]
            assert coordinator.service_diagnostics[domain] == expected
            assert coordinator.projection.command == command

    asyncio.run(scenario())


async def _seed_demand_evidence(hass, entry, url, start):
    """Configure the real Recorder series and the app-owned household source."""
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.models import StatisticMeanType
    from homeassistant.components.recorder.statistics import async_import_statistics

    async_import_statistics(
        hass,
        {
            "statistic_id": "sensor.home_energy",
            "source": "recorder",
            "name": None,
            "has_sum": True,
            "mean_type": StatisticMeanType.NONE,
            "unit_of_measurement": "kWh",
            "unit_class": "energy",
        },
        [
            {
                "start": start + timedelta(hours=index_item),
                "sum": 100 + index_item * 0.4,
                "state": 100 + index_item * 0.4,
            }
            for index_item in range(7 * 24 + 1)
        ],
    )
    await get_instance(hass).async_block_till_done()
    hass.states.async_set("sensor.home_energy", "200", {"unit_of_measurement": "kWh"})
    hass.states.async_set("sensor.grid", "0", {"unit_of_measurement": "W"})
    await configure_energy(
        hass,
        entry,
        [
            {
                "type": "grid",
                "stat_energy_from": "sensor.home_energy",
                "stat_rate": "sensor.grid",
            }
        ],
    )
    await app_write(
        url,
        "sources",
        {"bindings": [{"key": "grid.power", "entity_id": "sensor.grid", "quantity": "power"}]},
    )
    await app_write(
        url,
        "demand",
        {
            "timezone": hass.config.time_zone,
            "annual_kwh": 3650,
            "terms": [{"entity_id": "sensor.home_energy", "sign": 1}],
            "exclusions": [],
        },
    )


def _assert_demand_history_transfer(history_reports, start, target, timezone):
    """Verify each yearly receipt, overlapping boundary and original source measurement."""
    available_month = start.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    segments = [
        (
            year,
            max(available_month, datetime(year, 1, 1, tzinfo=timezone)) - timedelta(hours=1),
            min(datetime(year + 1, 1, 1, tzinfo=timezone), target),
        )
        for year in range(start.year, target.year + 1)
    ]
    assert [report["basis"] for _request, report in history_reports] == [
        "energy_history_range",
        *["energy_history_chunk"] * len(segments),
    ]
    assert history_reports[0][1]["available_start"] == available_month.isoformat()
    assert [
        (request["import_year"], request["start"], request["end"])
        for request, _report in history_reports[1:]
    ] == [
        (year, segment_start.isoformat(), segment_end.isoformat())
        for year, segment_start, segment_end in segments
    ]
    expected_hours = {
        (start + timedelta(hours=index)).timestamp(): (
            100 + index * 0.4,
            100 + index * 0.4,
        )
        for index in range(7 * 24 + 1)
    }
    received_hours = {}
    for (_request, report), (_year, segment_start, segment_end) in zip(
        history_reports[1:], segments, strict=True
    ):
        actual_hours = {stamp: (cumulative, meter) for stamp, cumulative, meter in report["hours"]}
        assert actual_hours == {
            stamp: values
            for stamp, values in expected_hours.items()
            if (segment_start - timedelta(hours=1)).timestamp()
            <= stamp
            < (segment_end + timedelta(hours=1)).timestamp()
        }
        assert all(
            stamp not in received_hours or received_hours[stamp] == values
            for stamp, values in actual_hours.items()
        )
        received_hours.update(actual_hours)
    assert received_hours == expected_hours


@asynccontextmanager
async def _recorder_demand_forecast(monkeypatch, *, source_end=None):
    """Import a real 169-endpoint Recorder source and retain its active HA/archive context for assertions."""

    from custom_components.open_energy_planner.history import HistoryBridge

    original_capture = HistoryBridge.capture
    history_reports = []

    async def capture(bridge, request):
        """Retain actual demand transfer evidence without replacing Recorder or changing admission."""
        report = await original_capture(bridge, request)
        if (
            report is not None
            and request["entity_id"] == "sensor.home_energy"
            and request.get("basis") in ("energy_history_range", "energy_history_chunk")
        ):
            history_reports.append((dict(request), report))
        return report

    monkeypatch.setattr(HistoryBridge, "capture", capture)

    async with running_chain(live=True, recorder=True) as (hass, entry, url, root):
        now = dt_util.utcnow()
        target = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=1)
        end = source_end if source_end is not None else target
        start = end - timedelta(days=7, hours=1)
        await _seed_demand_evidence(hass, entry, url, start)
        await entry.runtime_data.sync()
        async with ClientSession(headers={"Authorization": f"Bearer {TOKEN}"}) as session:
            for _ in range(120):
                async with session.get(url + "/v1/demand") as response:
                    demand = await response.json()
                if demand["forecast"] and demand["forecast"]["model"] == "weekday-hour-v2":
                    break
                if demand["request"] is not None:
                    await entry.runtime_data.sync()
                await asyncio.sleep(0.05)
            else:
                raise AssertionError(demand)
            _assert_demand_history_transfer(history_reports, start, target, now.tzinfo)
            assert demand["history_quality"]["usable_hours"] == 168
            yield hass, entry, root, demand


def test_app_demand_setup_reads_recorder_and_keeps_startup_without_history(monkeypatch):
    """Learn measured demand and retain recent Forecast Quality evidence through the real HA transport."""
    from open_energy_planner.storage.adapters.documents import SqlDocuments
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository

    async def scenario():
        """Check the original current forecast, source identities, quality archive and saved settings."""
        async with _recorder_demand_forecast(monkeypatch) as (hass, entry, root, demand):
            steps = demand["forecast"]["steps"]
            first = datetime.fromisoformat(steps[0]["start"])
            assert first.minute % 15 == 0 and first.second == 0
            assert len(steps) == 192
            assert sum(step["duration_h"] for step in steps) == 48
            assert demand["forecast"]["steps"][0]["kwh"] == pytest.approx(0.1)
            assert demand["configuration"]["timezone"] == hass.config.time_zone
            names = list_documents(root / "app", "demand")
            assert "current.json" in names
            assert not any(
                name.startswith(("history-import-", "quality-receipt-")) for name in names
            )
            assert any(name.startswith("history-source-binding-") for name in names)
            quality_names = [name for name in names if name.startswith("quality-history-")]
            assert quality_names, "The existing Recorder transport also archives quality evidence"
            with closing(SqlPlanRepository(root / "app")) as archive:
                documents = SqlDocuments(archive.engine, "demand")
                receipts = documents.read_many(quality_names)
                assert receipts.keys() == set(quality_names)
                block_names = {receipts[name]["block"] for name in quality_names}
                blocks = documents.read_many(sorted(block_names))
                assert blocks.keys() == block_names
            # A partial calendar day can contain one point. Check the retained history across days.
            quality_hours = {}
            for quality_name in quality_names:
                block = blocks[receipts[quality_name]["block"]]
                assert block["entity_id"] == "sensor.home_energy"
                quality_hours.update(
                    {hour_start: total_kwh for hour_start, total_kwh, _ in block["hours"]}
                )
            totals = [total_kwh for _, total_kwh in sorted(quality_hours.items())]
            assert len(totals) > 1
            assert totals[1] - totals[0] == pytest.approx(0.4)
            assert not entry.options

    asyncio.run(scenario())


def test_app_demand_history_preserves_utc_year_boundary_endpoints(monkeypatch):
    """Train on fixed historical New Year measurements while retaining every overlapping annual anchor."""

    async def scenario():
        """Use the same real import and model path without claiming recent quality evidence from old history."""
        async with _recorder_demand_forecast(
            monkeypatch, source_end=datetime(2026, 1, 4, 23, tzinfo=UTC)
        ) as (_hass, _entry, _root, demand):
            assert demand["forecast"]["model"] == "weekday-hour-v2"
            assert demand["history_quality"]["usable_hours"] == 168
            assert demand["forecast"]["steps"][0]["kwh"] == pytest.approx(0.1)
            assert sum(step["duration_h"] for step in demand["forecast"]["steps"]) == 48

    asyncio.run(scenario())


async def _seed_solar_evidence(hass, entry):
    """Attach the original two solar sources and a supported Recorder history for only the east meter."""
    from homeassistant.components.energy.data import async_get_manager
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.models import StatisticMeanType
    from homeassistant.components.recorder.statistics import async_import_statistics

    sources = [
        {
            "type": "solar",
            "stat_energy_from": f"sensor.roof_{name}",
            "config_entry_solar_forecast": None,
        }
        for name in ("east", "west")
    ]
    sources.insert(
        0,
        {
            "type": "grid",
            "stat_energy_from": "sensor.grid_import",
            "stat_energy_to": "sensor.grid_export",
            "stat_rate": "sensor.grid",
        },
    )
    await configure_energy(hass, entry, sources)
    manager = await async_get_manager(hass)
    for name in ("east", "west"):
        hass.states.async_set(f"sensor.roof_{name}", "12", {"unit_of_measurement": "kWh"})
    hass.states.async_set("sensor.grid", "0", {"unit_of_measurement": "W"})
    end = dt_util.utcnow().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=1)
    async_import_statistics(
        hass,
        {
            "statistic_id": "sensor.roof_east",
            "source": "recorder",
            "name": None,
            "has_sum": True,
            "mean_type": StatisticMeanType.NONE,
            "unit_of_measurement": "kWh",
            "unit_class": "energy",
        },
        [
            {
                "start": end - timedelta(hours=3 - index_item),
                "sum": 100 + index_item,
                "state": 100 + index_item,
            }
            for index_item in range(3)
        ],
    )
    await get_instance(hass).async_block_till_done()
    return sources, manager


async def _save_solar_evidence(url, shared):
    """Save the same site and distinct or shared inverter mapping through the public app routes."""
    await app_write(
        url,
        "sources",
        {"bindings": [{"key": "grid.power", "entity_id": "sensor.grid", "quantity": "power"}]},
    )
    await app_write(
        url,
        "solar",
        {
            "sources": [
                {
                    "source_id": name,
                    "entity_id": f"sensor.roof_{name}",
                    "inverter_id": "shared" if shared else name,
                    "capacity_w": capacity,
                    "orientation": name,
                }
                for name, capacity in (("east", 2000), ("west", 3000))
            ],
            "inverters": (
                [{"inverter_id": "shared", "ac_limit_w": 5000, "efficiency": 0.96}]
                if shared
                else [
                    {"inverter_id": name, "ac_limit_w": capacity, "efficiency": 0.96}
                    for name, capacity in (("east", 2000), ("west", 3000))
                ]
            ),
        },
    )


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("history_error", ["unsupported_statistics", "history_unavailable"])
def test_app_solar_configuration_prefills_energy_sources_and_reads_independent_history(
    shared, history_error, monkeypatch
):
    """Configure two app-owned PV sources with separate or shared converters. Real Recorder flags unsupported history only for roof_west."""
    from custom_components.open_energy_planner.history import HistoryBridge

    original_capture = HistoryBridge.capture

    async def capture(bridge, request):
        """Keep real Recorder reads while distinguishing unsupported sources from a transient outage."""
        result = await original_capture(bridge, request)
        if result and result.get("error") == "unsupported_statistics":
            result["error"] = history_error
        return result

    monkeypatch.setattr(HistoryBridge, "capture", capture)

    async def scenario():
        """Exercise actual Energy preferences, Recorder and authenticated app configuration in isolated HA."""
        async with running_chain(live=True, recorder=True) as (hass, entry, url, root):
            sources, manager = await _seed_solar_evidence(hass, entry)
            await _save_solar_evidence(url, shared)
            # East discovers monthly coverage, then imports its annual chunk.
            # The third independent request diagnoses unsupported west statistics.
            await entry.runtime_data.sync()
            await entry.runtime_data.sync()
            await entry.runtime_data.sync()
            async with (
                ClientSession(headers={"Authorization": f"Bearer {TOKEN}"}) as session,
                session.get(url + "/v1/solar") as response,
            ):
                saved = await response.json()
            assert len(saved["configuration"]["sources"]) == 2
            assert len(saved["configuration"]["inverters"]) == (1 if shared else 2)
            assert saved["configuration"]["sources"][0]["capacity_w"] == 2000
            assert saved["history_issues"] == {"sensor.roof_west": history_error}
            if history_error == "unsupported_statistics":
                assert entry.runtime_data.issue == "solar_history_unavailable"
            else:
                assert entry.runtime_data.issue is None
            assert saved["request"] is None
            assert "current.json" in list_documents(root / "app", "solar")
            assert manager.data["energy_sources"] == sources
            assert not entry.options
            assert not any(
                state_item.entity_id.startswith("input_number.")
                for state_item in hass.states.async_all()
            )

    asyncio.run(scenario())


async def _prepare_installation_sources(hass, entry, batteries):
    """Populate the original real HA Energy memberships and return the household terms."""
    for entity, value, unit in (
        ("sensor.grid", 0, "W"),
        ("sensor.house", 1234, "kWh"),
        ("sensor.export", 0, "kWh"),
        *((f"sensor.soc{index_item}", 50, "%") for index_item in range(batteries)),
        *((f"sensor.power{index_item}", 0, "W") for index_item in range(batteries)),
    ):
        hass.states.async_set(entity, str(value), {"unit_of_measurement": unit})
    return await configure_energy(
        hass,
        entry,
        [
            {
                "type": "grid",
                "stat_energy_from": "sensor.house",
                "stat_energy_to": "sensor.export",
                "stat_rate": "sensor.grid",
            },
            *[
                {
                    "type": "battery",
                    "stat_energy_from": f"sensor.discharge{index_item}",
                    "stat_energy_to": f"sensor.charge{index_item}",
                    "stat_soc": f"sensor.soc{index_item}",
                    "stat_rate": f"sensor.power{index_item}",
                    "capacity": 5,
                }
                for index_item in range(batteries)
            ],
        ],
    )


async def _save_installation_evidence(url, timezone, terms, batteries):
    """Persist the requested battery count without creating HA helper entities."""
    await app_write(
        url,
        "demand",
        {
            "timezone": timezone,
            "annual_kwh": 3500,
            "terms": terms,
            "exclusions": [],
        },
    )
    await app_write(url, "solar", {"sources": [], "inverters": []})
    await app_write(
        url,
        "installation",
        {
            "grid_power_entity": "sensor.grid",
            "import_limit_w": 5000,
            "export_limit_w": 3000,
            "grid_export_entity": "sensor.export",
            "batteries": [
                {
                    "device_id": f"battery{index_item}",
                    "inverter_id": f"inv{index_item}",
                    "energy_entity": f"sensor.discharge{index_item}",
                    "charge_energy_entity": f"sensor.charge{index_item}",
                    "soc_entity": f"sensor.soc{index_item}",
                    "power_entity": f"sensor.power{index_item}",
                    "capacity_kwh": 5,
                    "charge_limit_w": 2000,
                    "discharge_limit_w": 2000,
                }
                for index_item in range(batteries)
            ],
            "inverters": [
                {"inverter_id": f"inv{index_item}", "ac_limit_w": 2000, "efficiency": 0.96}
                for index_item in range(batteries)
            ],
        },
    )


@pytest.mark.parametrize("batteries", [0, 2])
def test_app_installation_saves_optional_batteries_without_helpers(batteries):
    """The app installation API persists zero/two independent batteries and grid limits, deriving only required roles and matching HA targets."""

    async def scenario():
        """Exercise real HA sensor capture and entity reconciliation from app settings without production devices."""
        async with running_chain(live=True, recorder=True) as (hass, entry, url, root):
            terms = await _prepare_installation_sources(hass, entry, batteries)
            await _save_installation_evidence(url, hass.config.time_zone, terms, batteries)
            await entry.runtime_data.sync()
            await hass.async_block_till_done()
            async with (
                ClientSession(headers={"Authorization": f"Bearer {TOKEN}"}) as session,
                session.get(url + "/v1/snapshot") as response,
            ):
                saved = await response.json()
            assert len(saved["installation"]["configuration"]["batteries"]) == batteries
            assert len(saved["measurement_config"]["bindings"]) == 2 + 2 * batteries
            from homeassistant.helpers import device_registry as dr
            from homeassistant.helpers import entity_registry as er

            registry = er.async_get(hass)
            targets = [
                entity_item
                for entity_item in er.async_entries_for_config_entry(registry, entry.entry_id)
                if "_unit_" in entity_item.unique_id and entity_item.unique_id.endswith("_power")
            ]
            assert len(targets) == batteries
            assert (
                dr.async_get(hass).async_get_device_by_identifier(
                    (DOMAIN, f"{entry.entry_id}_battery"), entry.entry_id
                )
                is None
            )
            assert saved["installation"]["configuration"]["import_limit_w"] == 5000
            grid_details = find(hass, "grid_maximum_grid_import")
            assert grid_details.state == "5000.0"
            assert grid_details.attributes["unit_of_measurement"] == "W"
            assert find(hass, "grid_maximum_grid_export").state == "3000.0"
            assert "current.json" in list_documents(root / "app", "installation")
            assert not entry.options
            assert not any(
                state_item.entity_id.startswith("input_number.")
                for state_item in hass.states.async_all()
            )
            result = await hass.config_entries.options.async_init(entry.entry_id)
            assert result["step_id"] == "init"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "request_key,bridge_attribute",
    [
        ("settlement_request", "settlement_bridge"),
        ("forecast_quality_request", "forecast_history_bridge"),
    ],
)
@pytest.mark.parametrize("decision", ["pause", "revocation"])
def test_received_stop_is_projected_before_optional_history_wait(
    monkeypatch, decision, request_key, bridge_attribute
):
    """A received pause or revoked plan removes HA commands before an optional history read can block."""

    async def scenario():
        """Hold Recorder capture open while checking the actual coordinator projection and HA command entities."""
        async with running_chain() as (hass, entry, _url, _root):
            coordinator = entry.runtime_data
            status = coordinator.client.plan_status
            requests = coordinator.client.service_requests
            started, finish = asyncio.Event(), asyncio.Event()
            await wait_for_active_command(coordinator)

            async def stopped_status():
                """Return a paused installation or a plan revocation."""
                data = await status()
                return {**data, "enabled": decision != "pause", "plan_id": None}

            async def pending_history():
                """Return one optional history request independently of plan status."""
                return {**await requests(), request_key: {"version": "delayed-history"}}

            async def capture(_request):
                """Keep optional history work pending until the control-path assertions are complete."""
                started.set()
                await finish.wait()

            monkeypatch.setattr(coordinator.client, "plan_status", stopped_status)
            monkeypatch.setattr(coordinator.client, "service_requests", pending_history)
            monkeypatch.setattr(getattr(coordinator, bridge_attribute), "capture", capture)
            task = asyncio.create_task(coordinator.sync_services())
            try:
                await asyncio.wait_for(started.wait(), 5)
                async with asyncio.timeout(1):
                    assert await coordinator.sync_plan()
                assert not task.done()
                assert coordinator.projection.command is None
                assert find(hass, "battery_power_target").state == "unavailable"
                if decision == "pause":
                    assert coordinator.schedule.enabled is False
                    assert find(hass, "open_energy_planner_status").state == "paused"
                else:
                    assert coordinator.schedule.plan is None
            finally:
                finish.set()
                await task

    asyncio.run(scenario())
