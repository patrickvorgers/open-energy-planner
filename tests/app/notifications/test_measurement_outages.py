"""Exercise durable sensor outage acknowledgement and recovery."""

import asyncio
from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from open_energy_planner.app import create_app
from open_energy_planner.notifications.api import register
from open_energy_planner.notifications.collection import NotificationCenter
from open_energy_planner.runtime.diagnostics import measurement_outages as outage_runtime
from open_energy_planner.runtime.diagnostics.measurement_outages import (
    OUTAGE_DOCUMENT,
    MeasurementOutages,
    configured_availability_sources,
    measurement_groups,
    register_outages,
)
from open_energy_planner.runtime.observation_ingress import ObservationIngress
from open_energy_planner.storage.adapters.documents import SqlDocuments

START = datetime(2026, 8, 1, tzinfo=UTC)
GRID = "sensor.test_grid"
IMPORT = "sensor.test_import"


def _test_documents():
    """Model a detached document read and a synchronous committed write."""
    state = {}
    return SimpleNamespace(
        state=state,
        read_many=lambda _keys: state.copy(),
        write=Mock(side_effect=state.__setitem__),
    )


class MeasurementOutagesTest(IsolatedAsyncioTestCase):
    """Exercise outage episodes through asynchronous persistence calls."""

    async def test_unseen_recovery_survives_restart_until_seen(self):
        """Retain the original unread incident across restart, recovery and acknowledgement."""
        repository = _test_documents()
        outage = MeasurementOutages(repository)
        await outage.observe({"grid": {GRID: True}}, START)
        await outage.observe({"grid": {GRID: True}}, START + timedelta(seconds=119))
        assert outage.notices() == ()
        repository.write.assert_not_called()

        await outage.observe(
            {"grid": {GRID: True}}, START + timedelta(minutes=2), blocking={"grid"}
        )
        (active,) = outage.notices()
        assert active.since == START
        assert active.blocks == ("planning",)
        await outage.observe(
            {"grid": {GRID: True}}, START + timedelta(minutes=3), blocking={"grid"}
        )
        repository.write.assert_called_once()

        reopened = MeasurementOutages(repository)
        end = START + timedelta(days=2)
        await reopened.observe({"grid": {GRID: False}}, end)
        (recovered,) = reopened.notices()
        assert recovered.key == active.key
        assert recovered.state == "recovered"
        assert recovered.blocks == ()
        assert recovered.recovered_at == end
        await reopened.seen(recovered.key)
        assert reopened.notices() == ()
        assert repository.state[OUTAGE_DOCUMENT]["recovered"] == []

    async def test_seen_active_warning_remains_until_confirmed_recovery(self):
        """Keep active incidents visible even after they have been seen."""
        outage = MeasurementOutages(_test_documents())
        await outage.observe({"grid": {GRID: True}}, START)
        await outage.observe({"grid": {GRID: True}}, START + timedelta(minutes=2))
        (active,) = outage.notices()
        await outage.seen(active.key)
        assert outage.notices()[0].acknowledged
        await outage.observe({}, START + timedelta(minutes=3))
        assert outage.notices()[0].state == "active"
        await outage.observe({"grid": {GRID: False}}, START + timedelta(minutes=4))
        assert outage.notices() == ()
        assert outage.documents.state[OUTAGE_DOCUMENT]["recovered"] == []

    async def test_short_outage_and_connection_gap_do_not_confirm_a_new_warning(self):
        """Require recurring sensor evidence rather than elapsed offline time."""
        outage = MeasurementOutages(_test_documents())
        await outage.observe({"grid": {GRID: True}}, START)
        await outage.observe({"grid": {GRID: False}}, START + timedelta(minutes=1))
        await outage.observe({"grid": {GRID: True}}, START + timedelta(minutes=2))
        await outage.observe({"grid": {GRID: True}}, START + timedelta(hours=1))
        await outage.observe(
            {"grid": {GRID: True}}, START + timedelta(hours=1, minutes=2), suppress_active=True
        )
        assert outage.notices() == ()

    async def test_core_startup_defers_new_incidents_and_preserves_existing_ones(self):
        """Keep observing during startup without recording temporary sensor failures."""
        repository = _test_documents()
        outage = MeasurementOutages(repository)
        existing = {"battery.old": {GRID: True}}
        await outage.observe(existing, START - timedelta(minutes=3))
        await outage.observe(existing, START - timedelta(minutes=1))
        (previous,) = outage.notices()
        repository.write.reset_mock()

        for minute in (0, 2, 4):
            await outage.observe(
                {
                    **existing,
                    "grid": {GRID: True},
                    "battery.new": {IMPORT: minute != 4},
                },
                START + timedelta(minutes=minute),
                defer_confirmation=True,
            )
            assert outage.notices() == (previous,)
        repository.write.assert_not_called()

        await outage.observe(
            {**existing, "grid": {GRID: True}, "battery.new": {IMPORT: False}},
            START + timedelta(minutes=5),
            blocking={"grid"},
        )
        assert len(outage.notices()) == 2
        old, new = outage.notices()
        assert old == previous
        assert new.since == START
        assert new.blocks == ("planning",)
        assert new.state == "active"

    async def test_replaced_sensor_starts_its_own_confirmation_window(self):
        """A missing grid sensor cannot lend its unconfirmed time to another entity."""
        outage = MeasurementOutages(_test_documents())
        await outage.observe({"grid": {GRID: True}}, START)
        replacement = START + timedelta(seconds=96)
        await outage.observe({"grid": {IMPORT: True}}, replacement)
        await outage.observe({"grid": {IMPORT: True}}, START + timedelta(minutes=2))
        assert not outage.notices()
        await outage.observe({"grid": {IMPORT: True}}, replacement + timedelta(minutes=2))
        assert outage.notices()[0].since == replacement

    async def test_flapping_sibling_does_not_hide_continuous_outage(self):
        """Confirm each sensor independently, including additions to a seen episode."""
        outage = MeasurementOutages(_test_documents())
        await outage.observe({"grid": {GRID: True, IMPORT: False}}, START)
        await outage.observe({"grid": {GRID: True, IMPORT: True}}, START + timedelta(minutes=1))
        await outage.observe({"grid": {GRID: True, IMPORT: False}}, START + timedelta(minutes=2))
        (active,) = outage.notices()
        assert active.since == START
        assert outage.documents.state[OUTAGE_DOCUMENT]["active"]["grid"]["entities"] == [GRID]
        await outage.seen(active.key)

        for minute in (3, 4):
            await outage.observe(
                {"grid": {GRID: True, IMPORT: True}}, START + timedelta(minutes=minute)
            )
        assert outage.notices()[0].acknowledged
        await outage.observe({"grid": {GRID: True, IMPORT: True}}, START + timedelta(minutes=5))
        (expanded,) = outage.notices()
        assert not expanded.acknowledged
        assert expanded.key != active.key
        assert outage.documents.state[OUTAGE_DOCUMENT]["active"]["grid"]["entities"] == sorted(
            (GRID, IMPORT)
        )

    async def test_installed_capture_is_recorded_before_preparation_cancellation(self):
        """Keep staged diagnostics if preparation cancels after accepting a live capture."""
        live = SimpleNamespace(report=None)
        report = SimpleNamespace(location=None)

        async def receive(accepted):
            """Install the capture then reproduce deferred cancellation."""
            live.report = accepted
            raise asyncio.CancelledError

        live.receive_async = receive
        record = Mock()
        ingress = ObservationIngress(
            live=live,
            installation=SimpleNamespace(current=None),
            repository=None,
            demand=SimpleNamespace(set_weather_location=Mock()),
            lock=None,
            persist=None,
            snapshot=None,
            record_calibration=AsyncMock(return_value=None),
            record_outages=record,
        )
        with self.assertRaises(asyncio.CancelledError):
            await ingress._install_report(report)
        record.assert_called_once_with(report, None)

    async def test_old_clock_cannot_close_a_retained_outage(self):
        """A corrected wall clock can precede the persisted incident after restart."""
        repository = _test_documents()
        outage = MeasurementOutages(repository)
        await outage.observe({"grid": {GRID: True}}, START)
        await outage.observe({"grid": {GRID: True}}, START + timedelta(minutes=2))
        reopened = MeasurementOutages(repository)
        await reopened.observe({"grid": {GRID: False}}, START - timedelta(minutes=1))
        assert reopened.notices()[0].state == "active"
        await reopened.observe({"grid": {GRID: False}}, START + timedelta(minutes=3))
        assert reopened.notices()[0].recovered_at == START + timedelta(minutes=3)

    async def test_acknowledged_recoveries_do_not_accumulate(self):
        """Leave only the original unread recovery while processing later Seen actions."""
        outage = MeasurementOutages(_test_documents())
        for index in range(102):
            started = START + timedelta(minutes=index * 4)
            await outage.observe({"grid": {GRID: True}}, started)
            await outage.observe({"grid": {GRID: True}}, started + timedelta(minutes=2))
            await outage.observe({"grid": {GRID: False}}, started + timedelta(minutes=3))
            if index:
                await outage.seen(outage.notices()[-1].key)
        (unseen,) = outage.notices()
        assert unseen.since == START
        assert len(outage.documents.state[OUTAGE_DOCUMENT]["recovered"]) == 1
        await outage.seen(unseen.key)
        assert not outage.notices() and outage.documents.state[OUTAGE_DOCUMENT]["recovered"] == []

    async def test_new_sensor_needs_its_own_acknowledgement_and_removed_binding_is_pruned(self):
        """Reject a stale Seen request and never record configuration removal as recovery."""
        outage = MeasurementOutages(_test_documents())
        await outage.observe({"grid": {GRID: True}}, START)
        await outage.observe({"grid": {GRID: True}}, START + timedelta(minutes=2))
        (previous,) = outage.notices()
        await outage.seen(previous.key)
        await outage.observe({"grid": {GRID: True, IMPORT: True}}, START + timedelta(minutes=3))
        await outage.observe({"grid": {GRID: True, IMPORT: True}}, START + timedelta(minutes=5))
        (expanded,) = outage.notices()
        assert not expanded.acknowledged and expanded.key != previous.key
        with self.assertRaises(web.HTTPConflict):
            await outage.seen(previous.key)
        await outage.observe(
            {"grid": {IMPORT: True}}, START + timedelta(minutes=6), configured={"grid": {IMPORT}}
        )
        assert GRID not in outage.notices()[0].text.message
        await outage.observe({}, START + timedelta(minutes=7), configured={})
        assert not outage.notices() and outage.documents.state[OUTAGE_DOCUMENT]["recovered"] == []

    async def test_failed_save_retains_recovery_across_a_second_dropout(self):
        """Retry the original timestamp after storage recovers even if the sensor failed again."""
        ledger = _test_documents()
        fail = False

        def save(key, state):
            """Reject a transient write without modifying the committed document."""
            if fail:
                raise OSError("Temporary storage failure")
            ledger.state[key] = state

        ledger.write = save
        outage = MeasurementOutages(ledger)
        await outage.observe({"grid": {GRID: True}}, START)
        await outage.observe({"grid": {GRID: True}}, START + timedelta(minutes=2))
        recovered_at = START + timedelta(minutes=3)
        fail = True
        with self.assertRaises(OSError):
            await outage.observe({"grid": {GRID: False}}, recovered_at)
        assert outage.notices()[0].state == "active"
        fail = False
        await outage.observe({"grid": {GRID: True}}, START + timedelta(minutes=4))
        (recovered,) = outage.notices()
        assert recovered.recovered_at == recovered_at

    async def test_unavailable_catalogue_preserves_confirmed_accounting_outage(self):
        """A missing catalogue after restart is not removal of a selected energy meter."""
        repository = _test_documents()
        outage = MeasurementOutages(repository)
        options = {"catalogue_sources": {"grid": {IMPORT}}}
        await outage.observe({"grid": {IMPORT: True}}, START, **options)
        await outage.observe({"grid": {IMPORT: True}}, START + timedelta(minutes=2), **options)
        (original,) = outage.notices()
        await outage.seen(original.key)
        reopened = MeasurementOutages(repository)
        stamp = START + timedelta(minutes=3)
        await reopened.observe({"grid": {GRID: False}}, stamp, configured={"grid": {GRID}})
        (retained,) = reopened.notices()
        assert retained.key == original.key and retained.acknowledged
        await reopened.observe(
            {"grid": {GRID: False}}, stamp, configured={"grid": {GRID}}, catalogue_sources={}
        )
        assert not reopened.notices() and repository.state[OUTAGE_DOCUMENT]["recovered"] == []


def test_receipts_continue_during_a_blocked_outage_write():
    """Reports can install under the ingress lock while the diagnostic document waits."""

    async def scenario():
        """Serve the observations and read only committed notice evidence."""
        app = web.Application()
        lock, saving, release = asyncio.Lock(), Event(), Event()
        documents = _test_documents()
        originals = documents.write

        def save(key, value):
            """Delay the independent write across a subsequent received observation."""
            saving.set()
            assert release.wait(5)
            originals(key, value)

        documents.write = save
        center = NotificationCenter()
        register(app, center)
        submit = register_outages(app, center, documents, reports_current=lambda: True)
        stamp = [START]
        admitted = []

        async def observation(_request):
            """Install the next observation before scheduling diagnostic persistence."""
            async with lock:
                admitted.append(stamp[0])
                submit({"grid": {GRID: len(admitted) < 3}}, stamp[0])
            return web.json_response({"accepted": True})

        app.router.add_post("/observation-receipt", observation)
        async with TestClient(TestServer(app)) as client:
            try:
                assert (await client.post("/observation-receipt")).ok
                stamp[0] += timedelta(minutes=2)
                async with asyncio.timeout(3):
                    assert (await client.post("/observation-receipt")).ok
                    assert await asyncio.to_thread(saving.wait, 2)
                    stamp[0] += timedelta(minutes=1)
                    assert (await client.post("/observation-receipt")).ok
                    assert admitted[-1] == stamp[0] and len(admitted) == 3
                    payload = await (await client.get("/v1/notifications")).json()
                    assert payload["notifications"] == [] and not documents.state
            finally:
                release.set()
        document = documents.state[OUTAGE_DOCUMENT]
        assert not document["active"]
        assert document["recovered"][0]["recovered_at"] == stamp[0].isoformat()

    asyncio.run(scenario())


def test_live_outage_and_seen_use_real_routes_and_committed_repository(tmp_path, monkeypatch):
    """Prove capture, recovery and acknowledgement through authenticated HTTP and restart."""
    monkeypatch.setattr(outage_runtime, "OUTAGE_DELAY", timedelta(seconds=2))
    token = "test-sensor-outage-dummy-token"
    headers = {"Authorization": f"Bearer {token}"}
    saving, release = Event(), Event()
    write = SqlDocuments.write

    def pause_first_outage_write(documents, name, value):
        """Hold the real outage write while the second admitted peer report completes."""
        if name == OUTAGE_DOCUMENT and not saving.is_set():
            saving.set()
            assert release.wait(5)
        return write(documents, name, value)

    monkeypatch.setattr(SqlDocuments, "write", pause_first_outage_write)

    def new_app():
        """Use one real temporary database and a deterministic unavailable forecast."""
        return create_app(
            tmp_path,
            token,
            source="home_assistant",
            basis_source=SimpleNamespace(current=lambda *args, **kwargs: None),
        )

    async def notices(client):
        """Read the real notification source collections."""
        response = await client.get("/v1/notifications")
        assert response.ok
        result = await response.json()
        assert "history" not in result
        return [row for row in result["notifications"] if row["code"] == "measurement_outage"]

    async def wait_for_outage(client, *, recovered=False):
        """Wait for the requested transition rather than a still-visible previous notice."""
        async with asyncio.timeout(5):
            while True:
                result = await notices(client)
                if any(bool(row.get("recovered_at")) is recovered for row in result):
                    return result
                await asyncio.sleep(0.01)

    async def capture(client, revision, when, *, healthy=False):
        """Post a complete normalized capture for the configured grid meter."""
        stamp = when.isoformat()
        source = {"key": "grid.power", "entity_id": GRID}
        reading = {
            **source,
            "value": 0,
            "unit": "W",
            "observed_at": stamp,
            "reported_at": stamp,
            "timestamp_kind": "ha_report",
        }
        response = await client.post(
            "/v1/observations",
            json={
                "config_revision": revision,
                "captured_at": stamp,
                "readings": [reading] if healthy else [],
                "issues": [] if healthy else [{**source, "reason": "unavailable"}],
            },
        )
        assert response.ok, await response.text()

    async def scenario():
        """Confirm an unseen incident survives restart and disappears after Seen."""
        now = datetime.now(UTC) - timedelta(seconds=5)
        async with TestClient(TestServer(new_app()), headers=headers) as client:
            response = await client.put(
                "/v1/sources",
                json={"bindings": [{"key": "grid.power", "entity_id": GRID, "quantity": "power"}]},
            )
            assert response.ok
            revision = (await response.json())["measurement_config"]["revision"]
            await capture(client, revision, now)
            assert await notices(client) == []
            try:
                await capture(client, revision, now + timedelta(seconds=2))
                assert await asyncio.to_thread(saving.wait, 2)
                async with asyncio.timeout(2):
                    await capture(client, revision, now + timedelta(seconds=3))
                assert await notices(client) == []
            finally:
                release.set()
            current = await wait_for_outage(client)
            assert len(current) == 1
            key = current[0]["key"]
            assert current[0]["blocks"] == ["planning"]

        async with TestClient(TestServer(new_app()), headers=headers) as client:
            current = await notices(client)
            assert current == []
            await capture(client, revision, datetime.now(UTC), healthy=True)
            current = await wait_for_outage(client, recovered=True)
            assert current[0]["state"] == "active" and current[0]["recovered_at"]
            assert current[0]["key"] == key
            response = await client.post(
                "/v1/notifications/measurement-outage-seen", params={"key": key}
            )
            assert response.ok
            assert await notices(client) == []

    asyncio.run(scenario())


def test_health_sources_include_selected_grid_battery_solar_and_device_meters():
    """Only monitored dependencies are offered to Home Assistant."""
    battery = SimpleNamespace(
        device_id="one", energy_entity="sensor.discharge", charge_energy_entity="sensor.charge"
    )
    installation = SimpleNamespace(batteries=(battery,))
    solar = SimpleNamespace(sources=(SimpleNamespace(source_id="roof", entity_id="sensor.roof"),))
    demand = SimpleNamespace(
        consumers=SimpleNamespace(
            selected=(
                {"entity_id": "sensor.washer"},
                {"entity_id": "sensor.ev"},
                {"entity_id": "sensor.boiler_energy"},
            )
        )
    )
    catalogue = {
        "suggestions": {
            "settlement": {"imports": [IMPORT], "exports": ["sensor.export"]},
            "consumers": [
                {"entity_id": "sensor.washer", "power_entity": "sensor.washer_power"},
                {"entity_id": "sensor.ignored", "power_entity": "sensor.ignored_power"},
                {"entity_id": "sensor.ev", "power_entity": "sensor.ev_alternate_power"},
            ],
        }
    }
    ev = {
        "points": [{"energy_entity": "sensor.ev", "power_entity": "sensor.ev_power"}],
        "vehicles": [{"soc_entity": "sensor.car_soc"}],
    }
    thermal = {
        "stores": [
            {"enabled": False, "energy_entity": "sensor.disabled"},
            {"energy_entity": "sensor.boiler_energy", "temperature_entity": "water_heater.boiler"},
        ],
        "applications": [
            {
                "buffer": {
                    "temperature_entity": "sensor.buffer_temperature",
                    "direct_cop_entity": "sensor.buffer_cop",
                }
            }
        ],
    }
    assert configured_availability_sources(installation, solar, demand, catalogue, ev, thermal) == {
        "grid": ["sensor.export", IMPORT],
        "battery.one": ["sensor.charge", "sensor.discharge"],
        "solar.roof": ["sensor.roof"],
        "device.sensor.washer": ["sensor.washer", "sensor.washer_power"],
        "device.charger.sensor.ev": ["sensor.ev", "sensor.ev_alternate_power", "sensor.ev_power"],
        "device.thermal.sensor.boiler_energy": ["sensor.boiler_energy", "water_heater.boiler"],
        "device.thermal.sensor.buffer_temperature": [
            "sensor.buffer_cop",
            "sensor.buffer_temperature",
        ],
        "device.vehicle.sensor.car_soc": ["sensor.car_soc"],
    }


def test_group_current_grid_power_and_energy_without_reading_unconfigured_sources():
    """Group only active meter identities and keep a genuine zero power reading."""
    configuration = SimpleNamespace(bindings=(SimpleNamespace(key="grid.power", entity_id=GRID),))
    report = SimpleNamespace(
        readings=(SimpleNamespace(key="grid.power", value=0),),
        issues=(),
    )
    expected = {"grid": [IMPORT]}
    health = {IMPORT: False, "sensor.other": False}
    assert measurement_groups(configuration, report, expected, health) == {
        "grid": {GRID: False, IMPORT: True},
    }
    assert measurement_groups(configuration, report, expected, health, island_mode=True) == {}
