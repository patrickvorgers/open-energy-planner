"""Verify real integration identity, authenticated pairing and packaged independence."""

import asyncio
from contextlib import asynccontextmanager
from threading import get_ident
from uuid import uuid4

import pytest

pytest.importorskip(
    "homeassistant", reason="Real HA integration suite runs in the pinned container"
)

from aiohttp import ClientSession, web

from custom_components.open_energy_planner.const import DOMAIN
from tests.custom_component.integration.connection.pairing_test_support import discover_zeroconf
from tests.custom_component.support.chain import TOKEN, find, running_chain


def test_config_entry_only_schema_reports_yaml_setup():
    """Home Assistant accepts entry-only setup and reports an unsupported YAML entry."""
    from homeassistant import config, loader
    from homeassistant.helpers import issue_registry

    async def scenario():
        """Run configuration validation through the installed integration loader."""
        async with running_chain() as (hass, entry, _url, _root):
            integration = await loader.async_get_integration(hass, DOMAIN)
            registry = issue_registry.async_get(hass)
            issue_id = f"config_entry_only_{DOMAIN}"

            normal = await config.async_process_component_config(hass, {}, integration)
            assert normal.config == {}
            assert not normal.exception_info_list
            assert entry.state.value == "loaded"
            assert registry.async_get_issue("homeassistant", issue_id) is None

            yaml_config = {DOMAIN: {}}
            unsupported = await config.async_process_component_config(
                hass, yaml_config, integration
            )
            assert unsupported.config == yaml_config
            assert not unsupported.exception_info_list
            issue = registry.async_get_issue("homeassistant", issue_id)
            assert issue is not None
            assert issue.translation_key == "config_entry_only"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "explanation", [None, "", "missing", "Recorded savings evidence is invalid"]
)
def test_savings_warning_has_an_explanation_and_clears_after_recovery(explanation):
    """Real HA keeps unexplained failures visible with useful guidance and dismisses recovered warnings."""
    from unittest.mock import patch

    from homeassistant.components import persistent_notification

    async def scenario():
        """Exercise the authenticated snapshot and actual persistent-notification lifecycle."""
        async with running_chain() as (hass, entry, _url, _root):
            coordinator = entry.runtime_data
            snapshot = coordinator.client.service_requests
            status = {"action_required": True}
            if explanation != "missing":
                status["issue"] = explanation

            async def with_savings_status():
                """Keep the real snapshot and substitute only the business status under test."""
                data = await snapshot()
                data["savings_status"] = dict(status)
                return data

            with (
                patch.object(coordinator.client, "service_requests", with_savings_status),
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
                assert coordinator.issue == "savings_unavailable"
                message = notify.call_args.args[1]
                expected = (
                    explanation
                    if explanation not in (None, "", "missing")
                    else "No detailed settlement explanation is available"
                )
                assert expected in message
                assert "attention: None" not in message
                assert "Physical commands remain governed by their own plan validity" in message
                status.update(action_required=False, issue=None)
                await coordinator.sync()
                assert coordinator.issue is None
                dismiss.assert_called_with(hass, f"{DOMAIN}.{entry.entry_id}")

    asyncio.run(scenario())


def test_snapshot_notification_falls_through_in_priority_order():
    """Persistent advice switches to the next unresolved issue and clears only after recovery."""
    from unittest.mock import patch

    from homeassistant.components import persistent_notification

    async def scenario():
        """Exercise competing app diagnostics through the real HA notification service."""
        async with running_chain() as (hass, entry, _url, _root):
            coordinator = entry.runtime_data
            snapshot = coordinator.client.service_requests
            diagnostics = {
                "installation": {"issue": "broken", "warnings": ["fixed_pv_export_limit"]},
                "bonus_history": {"issue": "bonus_counter_cache_unreadable"},
                "demand": {"issue": "demand_forecast_update_failed"},
                "solar": {"history_issues": {"sensor.solar": "recorder_unavailable"}},
                "savings_status": {"action_required": True, "issue": "Settlement is incomplete"},
            }

            async def with_diagnostics():
                """Update only the selected diagnostics on an authenticated snapshot."""
                data = await snapshot()
                for domain, evidence in diagnostics.items():
                    data[domain] = {**data.get(domain, {}), **evidence}
                return data

            notification_id = f"{DOMAIN}.{entry.entry_id}"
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
                for domain, field, recovered, reason, message in (
                    (
                        "installation",
                        "issue",
                        None,
                        "installation_configuration_unreadable",
                        "Restore the installation settings backup",
                    ),
                    (
                        "bonus_history",
                        "issue",
                        None,
                        "bonus_counter_cache_unreadable",
                        "The saved bonus counter cannot be read",
                    ),
                    (
                        "demand",
                        "issue",
                        None,
                        "demand_forecast_unusable",
                        "The update retries automatically",
                    ),
                    (
                        "solar",
                        "history_issues",
                        {},
                        "solar_history_unavailable",
                        "sensor.solar",
                    ),
                    (
                        "installation",
                        "warnings",
                        [],
                        "fixed_pv_export_limit",
                        "The grid export limit is below",
                    ),
                    (
                        "savings_status",
                        "action_required",
                        False,
                        "savings_unavailable",
                        "Settlement is incomplete",
                    ),
                ):
                    previous_count = notify.call_count
                    await coordinator.sync()
                    assert coordinator.issue == reason
                    assert notify.call_count == previous_count + 1
                    assert message in notify.call_args.args[1]
                    assert notify.call_args.kwargs["notification_id"] == notification_id
                    dismiss.assert_not_called()
                    diagnostics[domain][field] = recovered

                await coordinator.sync()
                assert coordinator.issue is None
                assert coordinator.notification_message is None
                dismiss.assert_called_once_with(hass, notification_id)
                await coordinator.sync()
                dismiss.assert_called_once_with(hass, notification_id)

    asyncio.run(scenario())


def test_loaded_integration_reports_a_different_build_as_action_required(monkeypatch):
    """A real HA coordinator refuses a different app/integration build even when their release numbers agree."""
    from custom_components.open_energy_planner import client as client_module

    async def scenario():
        """Use the real app rejection and integration notification path instead of injecting a coordinator exception."""
        async with running_chain() as (_hass, entry, _url, _root):
            monkeypatch.setattr(
                client_module, "BUILD_INFO", {**client_module.BUILD_INFO, "build": "999.1"}
            )
            await entry.runtime_data.sync()
            assert entry.runtime_data.issue == "release_mismatch"
            message = entry.runtime_data.notification_message
            assert "Settings > Marketplace" in message
            assert "Refresh information" in message
            assert "original update channel" in message
            assert f"Install integration version {client_module.BUILD_INFO['version']}" in message
            assert entry.runtime_data.schedule.plan is None
            assert entry.runtime_data.projection.command is None

    asyncio.run(scenario())


def test_foreign_installation_snapshot_withdraws_previously_usable_commands():
    """An identity mismatch revokes existing commands instead of retaining another installation's plan."""

    async def scenario():
        """Keep real HTTP and change only the client's expected installation to represent an obsolete entry."""
        async with running_chain() as (_hass, entry, *_):
            coordinator = entry.runtime_data
            assert coordinator.schedule.plan is not None
            coordinator.client.expected_instance_id = "22222222-2222-4222-8222-222222222222"
            await coordinator.sync()
            assert coordinator.issue == "installation_identity_changed"
            assert coordinator.schedule.plan is None
            assert coordinator.projection.command is None

    asyncio.run(scenario())


def test_manual_connection_supersedes_ignored_discovery():
    """An ignored discovery does not prevent explicitly connecting to the same app."""
    from homeassistant.config_entries import ConfigEntryState

    async def scenario():
        """Replace an actual Home Assistant ignore record through the user config flow."""
        async with running_chain() as (hass, entry, url, _root):
            manager = hass.config_entries
            instance = entry.unique_id
            await manager.async_remove(entry.entry_id)
            ignored = await manager.flow.async_init(
                DOMAIN,
                context={"source": "ignore"},
                data={"unique_id": instance, "title": "Open Energy Planner"},
            )
            assert ignored["result"].source == "ignore"
            flow = await manager.flow.async_init(DOMAIN, context={"source": "user"})
            connected = await manager.flow.async_configure(
                flow["flow_id"], {"url": url, "token": TOKEN}
            )
            assert connected["type"] == "create_entry"
            assert manager.async_entries(DOMAIN) == [connected["result"]]
            assert connected["result"].state is ConfigEntryState.LOADED

    asyncio.run(scenario())


@asynccontextmanager
async def _mismatched_gateway(directory, advertised_instance):
    """Serve a different live identity with the advertised trusted certificate."""
    from open_energy_planner.discovery import certificate

    context, pin = certificate(directory, advertised_instance)
    received = []

    async def respond(request):
        """Record method and path without retaining submitted credentials."""
        received.append((request.method, request.path))
        return web.json_response(
            {"instance_id": str(uuid4()), "release": "0.2.0", "ui_url": "/setup"}
        )

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", respond)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0, ssl_context=context).start()
    try:
        yield runner.addresses[0][1], pin, received
    finally:
        await runner.cleanup()


async def _reject_mismatched_discovery(hass, instance, port, pin, automatic):
    """Wait for each native discovery path to reject the other app identity."""
    flow = hass.config_entries.flow
    if automatic:
        result = await flow.async_init(
            DOMAIN,
            context={"source": "integration_discovery"},
            data={
                "instance_id": instance,
                "fingerprint": pin,
                "release": "0.2.0",
                "host": "127.0.0.1",
                "port": port,
                "secret": "synthetic-authorized-bootstrap",
            },
        )
        assert result["reason"] == "pairing_failed"
        return

    result = await discover_zeroconf(hass, instance, port, pin)
    assert result["type"] == "progress"
    async with asyncio.timeout(10):
        while any(item["flow_id"] == result["flow_id"] for item in flow.async_progress()):
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("automatic", [False, True])
def test_discovery_with_wrong_live_identity_does_not_send_pairing_requests(tmp_path, automatic):
    """A pinned listener must verify the advertised app instance before either consent protocol."""

    async def scenario():
        """Keep existing integration ownership when only the live identity changes."""
        async with running_chain() as (hass, entry, _upstream, _root):
            original = dict(entry.data)
            async with _mismatched_gateway(tmp_path, entry.unique_id) as (port, pin, received):
                await _reject_mismatched_discovery(hass, entry.unique_id, port, pin, automatic)
                assert received == [("GET", "/pair/info")]
                assert hass.config_entries.async_entries(DOMAIN) == [entry]
                assert dict(entry.data) == original

    asyncio.run(scenario())


def test_authenticated_http_rejects_missing_token_and_wrong_ack():
    """Call without credentials or acknowledge the wrong plan. Require authentication/conflict rejection."""

    async def scenario():
        """Exercise real HTTP authentication and reject acknowledgement of a different plan identity."""
        async with running_chain() as (_hass, _entry, url, _root), ClientSession() as session:
            async with session.get(url + "/v1/snapshot") as response:
                assert response.status == 401
            async with session.post(
                url + "/v1/ack",
                json={"plan_id": "wrong"},
                headers={"Authorization": f"Bearer {TOKEN}"},
            ) as response:
                assert response.status == 409

    asyncio.run(scenario())


def test_changed_certificate_requests_attention_without_replacing_the_trusted_identity(monkeypatch):
    """A TLS pin mismatch is actionable, never treated as a new trusted peer or an ordinary transient outage."""
    from aiohttp import ServerFingerprintMismatch

    async def scenario():
        """Inject a real transport error at the client boundary while retaining the previously valid command."""
        async with running_chain() as (hass, entry, _url, _root):

            async def mismatch():
                """Represent a server presenting a different certificate, without connecting to external hosts."""
                raise ServerFingerprintMismatch(b"x" * 32, b"y" * 32, "127.0.0.1", 8098)

            monkeypatch.setattr(entry.runtime_data.client, "plan_status", mismatch)
            await entry.runtime_data.sync()
            assert entry.runtime_data.issue == "identity_changed"
            assert find(hass, "battery_power_target").state == "-1000"

    asyncio.run(scenario())


def test_wrong_token_requests_user_attention_without_invalidating_valid_plan():
    """Reject authentication during a valid plan. Notify the user while retaining commands only within ordinary validity."""

    async def scenario():
        """Reject the app token and inspect the notification while the accepted plan remains locally valid."""
        async with running_chain() as (hass, entry, _url, _root):
            coordinator_item = entry.runtime_data
            coordinator_item.client.token = "wrong-test-token"
            await coordinator_item.sync()
            assert coordinator_item.issue == "authentication_failed"
            assert find(hass, "battery_power_target").state == "-1000"
            coordinator_item.client.token = TOKEN
            await coordinator_item.sync()
            assert coordinator_item.issue is None

    asyncio.run(scenario())


def test_distributed_integration_imports_in_isolated_python_without_app_package(
    tmp_path, monkeypatch
):
    """Every runtime integration module imports from the generated ZIP with Python isolation and no app source on its path."""
    import subprocess
    import sys
    import zipfile

    from script.release import package_ha_app
    from script.release.package_release import build

    # The HA test image contains approved source files, without Git metadata.
    # Ignored-input admission is covered by the independent packaging tests.
    monkeypatch.setattr(package_ha_app, "reject_ignored", lambda root, paths: None)
    destination = tmp_path / "bundle"
    build(destination, revision="a" * 40)
    component = tmp_path / "ha/custom_components/open_energy_planner"
    component.mkdir(parents=True)
    with zipfile.ZipFile(destination / "open_energy_planner.zip") as archive:
        archive.extractall(component)
    code = """
import importlib, pathlib, pkgutil, sys
root = pathlib.Path(sys.argv[1]).resolve()
sys.path.insert(0, str(root))
package = importlib.import_module('custom_components.open_energy_planner')
for item in pkgutil.walk_packages(package.__path__, package.__name__ + '.'):
    module = importlib.import_module(item.name)
    assert pathlib.Path(module.__file__).resolve().is_relative_to(root)
assert importlib.util.find_spec('open_energy_planner') is None
print('Self-contained integration package imports passed')
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", code, str(tmp_path / "ha")],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_hassio_metadata_starts_authenticated_bootstrap_without_pairing(monkeypatch):
    """Untrusted Supervisor discovery metadata starts bootstrap and cannot itself authorize a connection."""
    from homeassistant.helpers.service_info.hassio import HassioServiceInfo

    async def scenario():
        """Run the real Hassio flow and observe delegation without submitting an administrator secret."""
        async with running_chain() as (hass, entry, _url, _root):
            registrations = []
            monkeypatch.setattr(
                "custom_components.open_energy_planner.supervisor.register",
                registrations.append,
            )
            result = await hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": "hassio"},
                data=HassioServiceInfo(
                    config={"host": "127.0.0.1", "port": 8098},
                    name="OEP test app",
                    slug="test_oep",
                    uuid=uuid4().hex,
                ),
            )
            assert result["type"] == "abort"
            assert result["reason"] == "supervisor_connecting"
            assert registrations == [hass]
            assert hass.config_entries.async_entries(DOMAIN) == [entry]

    asyncio.run(scenario())


def test_manual_form_explains_automatic_ha_os_connection_without_changing_fallback():
    """The actual HA form labels manual setup as advanced and explains the token-free HA OS route."""
    from homeassistant.helpers.translation import async_get_translations

    async def scenario():
        """Load native flow metadata and its frontend translations while preserving existing HA ownership."""
        async with running_chain(fixture_devices=False) as (hass, entry, _url, _root):
            before = dict(entry.data)
            result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
            assert result["type"] == "form" and result["step_id"] == "user"
            assert {str(field) for field in result["data_schema"].schema} == {"url", "token"}
            translations = await async_get_translations(hass, "en", "config", {DOMAIN})
            prefix = "component.open_energy_planner.config."
            assert translations[prefix + "step.user.title"] == "Advanced manual connection"
            description = translations[prefix + "step.user.description"]
            assert "cancel this dialog" in description
            assert "Settings > Apps" in description
            assert "without an app URL or API token" in description
            assert "advanced standalone connection" in description
            assert hass.config_entries.async_entries(DOMAIN) == [entry]
            assert entry.data == before
            hass.config_entries.flow.async_abort(result["flow_id"])

    asyncio.run(scenario())


def test_dutch_translations_are_loaded_from_the_integration():
    """Home Assistant can render the Dutch configuration form and sensor states."""
    from homeassistant.helpers.translation import async_get_translations

    async def scenario():
        """Read both native translation categories from a running test integration."""
        async with running_chain(fixture_devices=False) as (hass, _entry, _url, _root):
            config = await async_get_translations(hass, "nl", "config", {DOMAIN})
            entity = await async_get_translations(hass, "nl", "entity", {DOMAIN})
            assert (
                config[f"component.{DOMAIN}.config.step.user.title"]
                == "Geavanceerde handmatige verbinding"
            )
            assert entity[f"component.{DOMAIN}.entity.sensor.grid_mode.state.zero_grid"] == (
                "Nul op de meter"
            )
            assert (
                entity[f"component.{DOMAIN}.entity.sensor.appliance_planned_completion.name"]
                == "Geplande voltooiing"
            )
            assert (
                entity[f"component.{DOMAIN}.entity.sensor.appliance_cycle_duration.name"]
                == "Verwachte cyclusduur"
            )

    asyncio.run(scenario())


def test_transient_measurement_issue_is_quiet_during_core_startup(monkeypatch):
    """Suppress only the startup warning and restore it once the grace interval expires."""
    from types import SimpleNamespace
    from unittest.mock import Mock

    from custom_components.open_energy_planner import coordinator as integration

    peer = Mock(spec=integration.PlanCoordinator)
    peer.issue = None
    peer.observations = {
        "issues": [{"key": "grid.power", "entity_id": "sensor.grid", "reason": "missing_entity"}]
    }
    peer.observation_bridge = SimpleNamespace(
        bindings=[SimpleNamespace(key="grid.power", entity_id="sensor.grid", required=True)]
    )
    peer.planning_status = None
    peer.hass = Mock()
    peer.measurement_grace_until = 60.0
    now = [30.0]
    monkeypatch.setattr(integration, "monotonic", lambda: now[0])

    peer.hass.is_running = False
    integration.PlanCoordinator._update_snapshot_notification(peer, {})
    peer.hass.is_running = True
    integration.PlanCoordinator._update_snapshot_notification(peer, {})
    peer.action_required.assert_not_called()

    savings = {"savings_status": {"action_required": True, "issue": "Check Recorder"}}
    integration.PlanCoordinator._update_snapshot_notification(peer, savings)
    assert peer.action_required.call_args.args[0] == "savings_unavailable"
    peer.action_required.reset_mock()

    now[0] = 60.0
    integration.PlanCoordinator._update_snapshot_notification(peer, savings)
    peer.action_required.assert_called_once_with(
        "measurement_sources_unusable",
        "Check the selected sensors, device classes, units and timestamps in Home Assistant: sensor.grid",
    )


def test_persistent_history_failure_warns_once_without_a_traceback(monkeypatch, caplog):
    """Repeated transient refreshes stay quiet and one sustained episode becomes actionable."""
    from types import SimpleNamespace

    from custom_components.open_energy_planner import coordinator as integration

    peer = SimpleNamespace(history_failures={})
    now = [0.0]
    monkeypatch.setattr(integration, "monotonic", lambda: now[0])
    with caplog.at_level("WARNING", logger=integration.__name__):
        for elapsed in (0.0, 30.0, 299.0, 300.0, 600.0):
            now[0] = elapsed
            integration.PlanCoordinator._record_history_failure(
                peer, "/v1/settlement", "Settlement", "TimeoutError"
            )
    assert [(record.levelname, record.exc_info) for record in caplog.records] == [("WARNING", None)]
    assert "Settlement history is still unavailable" in caplog.text


def test_missing_history_requests_preserve_failure_episodes():
    """Forecast retry delays and settlement cache misses cannot confirm recovery."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from custom_components.open_energy_planner.coordinator import PlanCoordinator

    forecast = "/v1/forecast-quality/history"
    settlement = "/v1/settlement"
    peer = SimpleNamespace(
        forecast_history_bridge=object(),
        settlement_bridge=object(),
        monthly_peak_bridge=object(),
        history_failures={
            forecast: (0, True, "TimeoutError"),
            settlement: (0, True, "TimeoutError"),
        },
        _transfer_service_history=AsyncMock(),
        _record_history_failure=Mock(),
    )
    peer._sync_history_offer = PlanCoordinator._sync_history_offer.__get__(peer)
    assert asyncio.run(
        PlanCoordinator._sync_quality_and_settlement(
            peer, {"forecast_quality_request": None, "settlement_request": None}, None, 0
        )
    )
    assert set(peer.history_failures) == {forecast, settlement}
    assert [call.args[0] for call in peer._record_history_failure.call_args_list] == [
        forecast,
        settlement,
    ]
    peer._record_history_failure.reset_mock()
    assert asyncio.run(
        PlanCoordinator._sync_quality_and_settlement(
            peer, {"forecast_quality_history_pending": False}, None, 0
        )
    )
    assert set(peer.history_failures) == {settlement}
    peer._record_history_failure.assert_called_once_with(settlement, "Settlement")
    peer._record_history_failure.reset_mock()
    assert asyncio.run(
        PlanCoordinator._sync_quality_and_settlement(
            peer,
            {"forecast_quality_history_pending": False, "settlement_history_pending": False},
            None,
            0,
        )
    )
    assert peer.history_failures == {}
    peer._record_history_failure.assert_not_called()
    peer._transfer_service_history.assert_not_awaited()
    peer._same_service_intent = Mock(return_value=True)
    peer.history_failures[settlement] = (0, True, "TimeoutError")
    offer = {"version": "inventory", "battery_inventory": {}}
    assert asyncio.run(
        PlanCoordinator._sync_quality_and_settlement(
            peer, {"battery_inventory_request": offer, "settlement_history_pending": True}, None, 0
        )
    )
    peer._transfer_service_history.assert_awaited_once_with(
        peer.settlement_bridge,
        settlement,
        offer,
        "Battery inventory",
    )
    assert settlement in peer.history_failures


def test_history_transfer_warns_during_recorder_backoff(monkeypatch, caplog):
    """Keep the original failed transfer actionable while the bridge defers another read."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from custom_components.open_energy_planner import coordinator as integration

    async def scenario():
        """Fail one upload and serve subsequent polls from the bridge's backoff."""
        now = [0.0]
        monkeypatch.setattr(integration, "monotonic", lambda: now[0])
        peer = SimpleNamespace(
            closed=False,
            history_failures={},
            client=SimpleNamespace(request=AsyncMock(side_effect=TimeoutError)),
        )
        peer._record_history_failure = integration.PlanCoordinator._record_history_failure.__get__(
            peer
        )
        peer._finish_history_transfer = (
            integration.PlanCoordinator._finish_history_transfer.__get__(peer)
        )
        bridge = SimpleNamespace(capture=AsyncMock(side_effect=[{}, None, None, None]))
        for instant in (0.0, 299.0, 300.0, 600.0):
            now[0] = instant
            await integration.PlanCoordinator._transfer_service_history(
                peer, bridge, "/v1/settlement", {"version": "fixture"}, "Settlement"
            )
        peer.client.request.assert_awaited_once()

    asyncio.run(scenario())
    messages = [row.getMessage() for row in caplog.records if row.levelno == 30]
    assert len(messages) == 1
    assert "Settlement history is still unavailable (TimeoutError)" in messages[0]


def test_settlement_capture_failure_and_accepted_forecast_error_keep_failure_state():
    """Preserve unresolved forecast failures through error or unrelated successful receipts."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from custom_components.open_energy_planner.coordinator import PlanCoordinator
    from custom_components.open_energy_planner.settlement import SettlementCaptureError

    async def scenario():
        """Exercise a failed capture, reported forecast error, and later real evidence transfer."""
        peer = SimpleNamespace(
            closed=False,
            history_failures={"/v1/forecast-quality/history": (0, True, "TimeoutError")},
            client=SimpleNamespace(request=AsyncMock()),
            _record_history_failure=Mock(),
            settlement_history_start="earlier",
        )
        peer._finish_history_transfer = PlanCoordinator._finish_history_transfer.__get__(peer)
        settlement = SimpleNamespace(capture=AsyncMock(side_effect=SettlementCaptureError))
        await PlanCoordinator._transfer_service_history(
            peer, settlement, "/v1/settlement", {}, "Settlement"
        )
        peer._record_history_failure.assert_called_once_with(
            "/v1/settlement", "Settlement", "Recorder evidence unavailable"
        )
        peer.client.request.assert_not_awaited()
        forecast = SimpleNamespace(
            capture=AsyncMock(side_effect=[{"error": "history_unavailable"}, {"hours": []}])
        )
        endpoint = "/v1/forecast-quality/history"
        await PlanCoordinator._transfer_service_history(
            peer, forecast, endpoint, {}, "Forecast quality"
        )
        assert endpoint in peer.history_failures
        peer._record_history_failure.assert_called_with(
            endpoint, "Forecast quality", "Recorder evidence unavailable"
        )
        await PlanCoordinator._transfer_service_history(
            peer, forecast, endpoint, {}, "Forecast quality"
        )
        assert endpoint in peer.history_failures
        peer.history_failures["battery_inventory"] = (0, True, "TimeoutError")
        peer.history_failures["/v1/settlement"] = (0, True, "TimeoutError")
        stock = SimpleNamespace(capture=AsyncMock(return_value={"battery_inventory": {}}))
        await PlanCoordinator._transfer_service_history(
            peer,
            stock,
            "/v1/settlement",
            {"battery_inventory": {}},
            "Battery inventory",
        )
        assert "battery_inventory" not in peer.history_failures
        assert "/v1/settlement" in peer.history_failures
        PlanCoordinator._observe_settlement_start(peer, "/v1/settlement", {"start": "later"})
        assert "/v1/settlement" not in peer.history_failures

    asyncio.run(scenario())


def test_integration_bootstrap_imports_outside_the_event_loop(monkeypatch):
    """Real Home Assistant loads OEP bootstrap and config-entry implementation off-loop."""
    from homeassistant.core import HomeAssistant

    imported = []
    executor = HomeAssistant.async_add_executor_job

    def track_executor(hass, target, *args):
        """Record OEP module loading when the real executor actually runs it."""
        if not (
            getattr(target, "__module__", None) == "importlib"
            and args
            and isinstance(args[0], str)
            and args[0].startswith(f"custom_components.{DOMAIN}.")
        ):
            return executor(hass, target, *args)

        def track_import():
            """Invoke the actual module loader from the executor thread."""
            imported.append((args[0].rsplit(".", 1)[-1], get_ident()))
            return target(*args)

        return executor(hass, track_import)

    monkeypatch.setattr(HomeAssistant, "async_add_executor_job", track_executor)

    async def scenario():
        """Set up an authenticated entry using the installed Home Assistant."""
        owner = get_ident()
        async with running_chain() as (_hass, entry, _url, _root):
            assert entry.state.value == "loaded"
            assert {"supervisor", "mcp_https", "entry"} <= {name for name, _ in imported}
            assert all(thread != owner for _, thread in imported)

    asyncio.run(scenario())
