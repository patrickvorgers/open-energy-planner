"""Bind existing OEP blueprints only to development simulators through native HA APIs."""

import asyncio

from aiohttp import ClientResponseError, ClientWSTimeout

from script.provisioning.automations import automations
from script.provisioning.device_examples import (
    ExampleJournal,
    boiler_configuration,
    unchanged_ev_configuration,
)

ENTITY_WAIT_ATTEMPTS = 60
ENTITY_WAIT_SECONDS = 2
WEBSOCKET_TIMEOUT_SECONDS = 15
WEBSOCKET_CLOSE_TIMEOUT_SECONDS = 10
PRE_DISPATCH_ERRORS = frozenset({"unauthorized", "invalid_format", "unknown_command"})


class CommandNotApplied(RuntimeError):
    """Identify a command not sent or rejected before dispatch, allowing a safe corrected retry."""


async def native_command(session, url, command):
    """Execute an authenticated native HA command without proxying unsupported HTTP paths."""
    dispatch_started = False
    try:
        async with session.ws_connect(
            url + "/api/websocket",
            timeout=ClientWSTimeout(
                ws_receive=WEBSOCKET_TIMEOUT_SECONDS, ws_close=WEBSOCKET_CLOSE_TIMEOUT_SECONDS
            ),
        ) as websocket:
            await _authenticate_native(websocket, session.headers)
            dispatch_started = True
            await websocket.send_json({"id": 1, **command})
            return _confirmed_native_result(await websocket.receive_json())
    except CommandNotApplied:
        raise
    except Exception as error:
        if not dispatch_started:
            raise CommandNotApplied("Home Assistant command was not sent") from error
        raise


async def _authenticate_native(websocket, headers):
    """Authenticate before marking any native command as dispatched."""
    if (await websocket.receive_json())["type"] != "auth_required":
        raise CommandNotApplied("Unexpected Home Assistant WebSocket handshake")
    await websocket.send_json(
        {"type": "auth", "access_token": headers["Authorization"].removeprefix("Bearer ")}
    )
    if (await websocket.receive_json())["type"] != "auth_ok":
        raise CommandNotApplied("Home Assistant WebSocket authentication failed")


def _confirmed_native_result(response):
    """Separate rejected commands from commands whose effects may already exist."""
    if response.get("id") != 1:
        raise RuntimeError("Unexpected Home Assistant native response identity")
    if response.get("success") is True:
        return response["result"]
    if (
        response.get("success") is False
        and response.get("error", {}).get("code") in PRE_DISPATCH_ERRORS
    ):
        raise CommandNotApplied("Home Assistant rejected the command before dispatch")
    # Supervisor timeouts also become unknown_error, possibly after an applied write.
    raise RuntimeError("Home Assistant native command outcome is unconfirmed")


async def entity_registry(session, url):
    """Read native registry identities without guessing generated entity names or editing storage."""
    return await native_command(session, url, {"type": "config/entity_registry/list"})


async def _provision_sidebar(session, url, journal):
    """Enable the sidebar once and distinguish rejected writes from uncertain outcomes."""
    if "sidebar" in journal.state["completed"]:
        return
    command = {
        "type": "supervisor/api",
        "endpoint": "/addons/local_open_energy_planner/info",
        "method": "get",
    }
    information = await native_command(session, url, command)
    if (
        not information.get("ingress_panel")
        and "attempted:sidebar" not in journal.state["completed"]
    ):
        journal.complete("attempted:sidebar")
        try:
            await native_command(
                session,
                url,
                {
                    **command,
                    "endpoint": "/addons/local_open_energy_planner/options",
                    "method": "post",
                    "data": {"ingress_panel": True},
                },
            )
        except CommandNotApplied:
            journal.discard("attempted:sidebar")
            raise
        information = await native_command(session, url, command)
        if not information.get("ingress_panel"):
            raise RuntimeError("Open Energy Planner sidebar panel was not enabled")
    journal.complete("sidebar")


async def _provision_automation(request, journal, key, body):
    """Create a missing laboratory automation and preserve its one-time receipt."""
    if not await _automation_exists(request, _automation_path(key)):
        await _write_new_automation(request, journal, key, body)
    journal.complete(key)


def _automation_path(key):
    """Use the same canonical native resource for the receipt's read and write."""
    automation_id = "oep_lab_" + key.removeprefix("automation:").replace("-", "_")
    return "/api/config/automation/config/" + automation_id


async def _automation_exists(request, path):
    """Only a confirmed 404 is permission to create a missing automation."""
    try:
        await request("GET", path)
    except ClientResponseError as error:
        if error.status != 404:
            raise
        return False
    return True


async def _write_new_automation(request, journal, key, body):
    """Leave uncertain attempts durable and allow a safe retry after a confirmed rejection."""
    receipt = "attempted:" + key
    if receipt in journal.state["completed"]:
        return
    journal.complete(receipt)
    try:
        await request("POST", _automation_path(key), json=body)
    except ClientResponseError as error:
        if 400 <= error.status < 500:
            journal.discard(receipt)
        raise


def _appliance_automation_keys(journal):
    """Map each owned example appliance to its stable automation receipt."""
    return {
        source: "automation:" + source.removeprefix("sensor.oep_test_").removesuffix("_energy")
        for source in journal.state["appliances"]
    }


async def _revalidate_appliances(app_request, journal, completed):
    """Preserve user changes to the selected or shiftable example appliances."""
    pending = {
        source: key
        for source, key in _appliance_automation_keys(journal).items()
        if key not in completed
    }
    if not pending:
        return
    selected = {
        selected_consumer["entity_id"]
        for selected_consumer in (await app_request("GET", "/v1/consumers"))["selected"]
    }
    devices = {
        appliance_device["entity_id"]: appliance_device
        for appliance_device in (await app_request("GET", "/v1/appliances"))["devices"]
    }
    for source, key in pending.items():
        if source not in selected or not devices.get(source, {}).get("shiftable"):
            journal.complete(key)


async def _revalidate_bindings(app_request, journal):
    """Check current product bindings again before materializing pending automations."""
    completed = journal.state["completed"]
    await _revalidate_appliances(app_request, journal, completed)
    if (
        "owns:ev" in completed
        and any(key not in completed for key in ("automation:wallbox-a", "automation:wallbox-b"))
        and not unchanged_ev_configuration(
            await app_request("GET", "/v1/ev"),
            journal.state.get("ev_configuration"),
            (await app_request("GET", "/v1/consumers"))["options"],
        )
    ):
        journal.discard("owns:ev")
    if "owns:thermal" in completed and "automation:boiler" not in completed:
        current = await app_request("GET", "/v1/thermal")
        if current["configuration"] != boiler_configuration():
            journal.discard("owns:thermal")


async def provision(session, url, request, journal_path, *, app_request):
    """Wait for normal virtual-device discovery and create missing automation instances once."""
    journal = ExampleJournal(journal_path)
    await _provision_sidebar(session, url, journal)
    expected = set(_appliance_automation_keys(journal).values())
    if "owns:ev" in journal.state["completed"]:
        expected.update(("automation:wallbox-a", "automation:wallbox-b"))
    if "owns:thermal" in journal.state["completed"]:
        expected.add("automation:boiler")
    if expected <= set(journal.state["completed"]):
        return
    for attempt in range(ENTITY_WAIT_ATTEMPTS):
        registry = await entity_registry(session, url)
        states = await request("GET", "/api/states")
        await _revalidate_bindings(app_request, journal)
        try:
            definitions = automations(registry, states, journal)
            break
        except LookupError:
            if attempt == ENTITY_WAIT_ATTEMPTS - 1:
                raise RuntimeError("Virtual example devices did not become available") from None
            await asyncio.sleep(ENTITY_WAIT_SECONDS)
    for key, body in definitions:
        await _provision_automation(request, journal, key, body)
