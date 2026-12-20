"""Authenticated thermal settings and paired Home Assistant observations."""

import logging
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime

from aiohttp import web

from open_energy_planner.appliances.sources import (
    SOURCE_ALREADY_ASSIGNED,
    SOURCE_OWNERSHIP_UNAVAILABLE,
    validate_new_assignments,
)
from open_energy_planner.appliances.thermal.applications import (
    DUPLICATE_AREA,
    INVALID_APPLICATION,
    MISSING_UPSTREAM,
    OVERLAPPING_METER,
    THERMOSTAT_REQUIRED,
    UNKNOWN_AREA,
    UNKNOWN_CLIMATE,
    UNKNOWN_METER,
    UNKNOWN_MODE,
)
from open_energy_planner.runtime.diagnostics.logging import request_error_message
from open_energy_planner.storage.writes import complete_write

THERMAL_STATUS = web.AppKey("thermal_status", Callable)

# Only these reviewed owned literals may cross the public error boundary.
PUBLIC_VALIDATION_MESSAGES = (
    SOURCE_ALREADY_ASSIGNED,
    SOURCE_OWNERSHIP_UNAVAILABLE,
    DUPLICATE_AREA,
    INVALID_APPLICATION,
    MISSING_UPSTREAM,
    OVERLAPPING_METER,
    THERMOSTAT_REQUIRED,
    UNKNOWN_AREA,
    UNKNOWN_CLIMATE,
    UNKNOWN_METER,
    UNKNOWN_MODE,
    "A thermal meter cannot also control an EV or appliance cycle",
    "A thermal operation must be an object",
    "Continuing heat requires a current state and immediate dispatch boundary",
    "Declare expected hot-water heat demand before enabling",
    "Enable heating scheduling and enter full-load power first",
    "Heater power requires whole watts",
    "Invalid Home Assistant entity",
    "Invalid buffer temperature limits",
    "Invalid thermal identity",
    "Invalid thermal observations",
    "Invalid thermal physical quantity",
    "Invalid thermal reading identity",
    "Invalid thermal readings",
    "Invalid thermal settings",
    "Invalid thermal store identity",
    "Select a Home Assistant entity",
    "Select a temperature sensor or water heater",
    "Select a unitless COP sensor",
    "Select the heater's electrical power sensor",
    "Specify 24 hourly thermal draw rates",
    "Specify thermal stores",
    "Thermal capture went backwards",
    "Thermal configuration unreadable. Restore the saved database before editing",
    "Thermal demand must be immutable",
    "Thermal devices and measurement bindings must be unique",
    "Thermal dispatch needs an aware timestamp",
    "Thermal enabled must be boolean",
    "Thermal heater ratings require whole watts",
    "Thermal heating evidence must be boolean",
    "Thermal observation expired",
    "Thermal report expired",
    "Thermal settings changed. Refresh before saving",
    "Thermal settings changed. Refresh observations",
    "Thermal state needs an aware initialization no later than dispatch",
    "Thermal temperatures exceed the supported planning maximum",
    "Thermal timestamps require a timezone",
    "Too many thermal stores",
    "Unknown thermal control",
    "Unsupported thermal operation or fields",
)


def _configuration_write(service, catalogue, body):
    """Prepare a versioned settings write and retain existing applications in legacy clients."""
    if body["expected_version"] != service.configuration_version:
        raise ValueError("Thermal settings changed. Refresh before saving")
    configuration = body["configuration"]
    if "applications" not in configuration and "applications" in service.state:
        configuration = {**configuration, "applications": service.state["applications"]}
    validate_new_assignments(
        configuration["stores"],
        service.state["stores"],
        service.consumers.selected,
        service.ev.state["points"],
    )
    choices = catalogue.choices.catalogue("thermal", catalogue.value, datetime.now(UTC))
    return service.configure, (configuration, choices)


def _intent_write(service, catalogue, body):
    """Update only a supported operational field without mutating the saved draft in place."""
    configuration = deepcopy(service.state)
    row = next((row for row in configuration["stores"] if row["id"] == body["device_id"]), None)
    if row is None or body["field"] not in ("enabled", "minimum_c"):
        raise ValueError("Unknown thermal control")
    row[body["field"]] = body["value"]
    return service.configure, (configuration, catalogue.value)


@dataclass(frozen=True)
class ThermalApiRequest:
    """Application components shared by thermal settings and paired observations."""

    app: object
    service: object
    catalogue: object
    repository: object
    live: object
    lock: object


def register(request):
    """Reuse app authorization, publication locking and cancellation-safe durable writes."""
    app = request.app
    service = request.service
    catalogue = request.catalogue
    repository = request.repository
    live = request.live
    lock = request.lock

    def document():
        """Expose original planned temperatures alongside current physical reports."""
        return service.document(datetime.now(UTC), catalogue.value, repository.state["plan"])

    async def read_status():
        """Read thermal evidence without attaching the Home Assistant source catalogue."""
        async with lock:
            return document()

    async def state(_request):
        """Return bounded source selectors without requiring a browser to know entity IDs."""
        async with lock:
            projection = document()
            return web.json_response(
                {
                    **projection,
                    "catalogue": catalogue.value,
                    "energy_consumers": list(service.consumers.options),
                    **(
                        {"island_mode_configured": True}
                        if live and live.island_mode_configured
                        else {}
                    ),
                    "occupied_meters": sorted(service.occupied_meters),
                    "mode_attribution": service.mode_attribution(
                        projection["shared_sources"], datetime.now(UTC)
                    ),
                }
            )

    def operation_write(operation, body):
        """Resolve the arguments for one closed, publication-affecting mutation."""
        if operation == "configuration" and set(body) == {"configuration", "expected_version"}:
            return _configuration_write(service, catalogue, body)
        if operation == "observations":
            return service.receive, (body, datetime.now(UTC), repository.state["plan"])
        if operation == "intent" and set(body) == {"device_id", "field", "value"}:
            return _intent_write(service, catalogue, body)
        raise ValueError("Unsupported thermal operation or fields")

    async def report_mode(body):
        """Persist current attribution without scheduling a planning refresh."""
        cancelled = await complete_write(
            service.report_mode, body["meter"], body["application_id"], datetime.now(UTC)
        )
        if cancelled:
            raise cancelled
        return web.json_response(document())

    async def mutate(request):
        """Reject partial or stale writes before they can change live planning intent."""
        try:
            body = await request.json()
            operation = request.match_info["operation"]
            if not isinstance(body, dict):
                raise TypeError("A thermal operation must be an object")
            async with lock:
                if operation == "mode" and set(body) == {"meter", "application_id"}:
                    return await report_mode(body)
                function, arguments = operation_write(operation, body)
                cancelled = await complete_write(function, *arguments)
                if live:
                    await live.refresh_async()
                if cancelled:
                    raise cancelled
                return web.json_response(document())
        except (ValueError, TypeError, KeyError, OverflowError) as error:
            raise web.HTTPBadRequest(
                text=request_error_message(
                    error,
                    logger=logging.getLogger(__name__),
                    operation="Thermal request",
                    safe_messages=PUBLIC_VALIDATION_MESSAGES,
                    fallback="Thermal request could not be completed. Refresh thermal device status before retrying.",
                )
            ) from None

    app[THERMAL_STATUS] = read_status
    app.router.add_get("/v1/thermal", state)
    app.router.add_post("/v1/thermal/{operation}", mutate)
