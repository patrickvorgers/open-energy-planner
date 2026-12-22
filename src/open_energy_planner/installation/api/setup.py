"""App-owned setup interface and bounded HA discovery metadata. No HA or device drivers."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from aiohttp import web

from open_energy_planner.home_assistant.catalogue import MAX_CATALOGUE_REQUEST_BYTES, HACatalogue
from open_energy_planner.home_assistant.setup_catalogue import SetupDiscovery
from open_energy_planner.installation.api import places
from open_energy_planner.installation.api.setup_errors import SetupBlocker
from open_energy_planner.installation.api.setup_workflow import SetupWorkflow
from open_energy_planner.notifications.api import NOTIFICATIONS
from open_energy_planner.runtime.diagnostics.logging import request_error_message
from open_energy_planner.storage.writes import complete_write

_LOGGER = logging.getLogger(__name__)


def _blocked_setup(blocker):
    """Return bounded validation details and log the same reason for support."""
    _LOGGER.info("Installation blocked. Area=%s Reason=%s", blocker.area, blocker.code)
    return web.json_response({"blocker": blocker.document()}, status=blocker.status)


@dataclass(frozen=True)
class SetupApiRequest:
    """Application components and optional catalogue hooks for setup routes."""

    app: object
    installation: object
    demand: object
    solar: object
    lock: object
    live: object
    persist: object
    required: bool = False
    contracts: object = None
    catalogue: object = None
    appliances: object = None
    source_entities: object = None


def register(request):
    """Register public setup pages/metadata and authenticated configuration routes.

    Ready Energy discovery reconciles source membership, demand balance/timezone
    and, when contracts has a current revision, HA-owned bonus timezones. Changed
    bonus clocks persist a new revision and recorded_at. Original plans stay intact.
    source_entities supplies current persisted bindings for serialized metadata
    confirmation, using the same composition projection as command snapshots.
    """
    app = request.app
    installation = request.installation
    demand = request.demand
    solar = request.solar
    lock = request.lock
    live = request.live
    persist = request.persist
    required = request.required
    contracts = request.contracts
    catalogue = request.catalogue or HACatalogue()
    appliances = request.appliances
    source_entities = request.source_entities
    if live:
        if required:
            catalogue.request_refresh()
        live.configuration_issue = lambda: catalogue.configuration_issue(
            installation.current, solar.configuration, demand.configuration, required=required
        )

    discovery_handler = SetupDiscovery(
        catalogue=catalogue,
        installation=installation,
        demand=demand,
        solar=solar,
        lock=lock,
        live=live,
        persist=persist,
        required=required,
        contracts=contracts,
        appliances=appliances,
        source_entities=source_entities,
    )
    workflow = SetupWorkflow(
        installation=installation,
        demand=demand,
        solar=solar,
        catalogue=catalogue,
        live=live,
        persist=persist,
    )
    app[NOTIFICATIONS].register("solar-panels", discovery_handler.panel_notifications)
    app[NOTIFICATIONS].register("grid-phase-settings", installation.phase_settings_notifications)

    async def acknowledge_phase_settings(_request):
        """Persist the acknowledgement through the ordinary app state lock."""
        async with lock:
            cancellation = await complete_write(installation.acknowledge_phase_settings)
            if cancellation is not None:
                raise cancellation
        return web.json_response({"acknowledged": True})

    app.router.add_post("/v1/setup/phase-settings-seen", acknowledge_phase_settings)

    async def settings(request):
        """Return app definitions and mandatory Energy discovery, requesting a refresh only when needed or explicit."""
        async with lock:
            if (
                catalogue.current(datetime.now(UTC))["stale"] or request.query.get("refresh") == "1"
            ) and catalogue.requested is None:
                catalogue.request_refresh()
            return web.json_response(workflow.settings_view(discovery_handler))

    async def preview(request):
        """Check a prospective setup without writing definitions or running a solver."""
        if live is None:
            raise web.HTTPConflict(text="Setup requires Home Assistant mode")
        try:
            body = await request.json()
            async with lock:
                proposal = workflow.validated_setup(body)
            return web.json_response(
                {
                    "batteries": len(proposal["installation"].batteries),
                    "solar_sources": len(proposal["solar"].sources),
                    "annual_kwh": proposal["demand"].annual_kwh,
                }
            )
        except SetupBlocker as blocker:
            return _blocked_setup(blocker)
        except (ValueError, TypeError, KeyError, OverflowError):
            return _blocked_setup(SetupBlocker("draft_incomplete", "review"))

    async def configure(request):
        """Save only changed definitions and acknowledge without a planning or settlement read."""
        if live is None:
            raise web.HTTPConflict(text="Setup requires Home Assistant mode")
        try:
            body = await request.json()
        except (ValueError, TypeError):
            raise web.HTTPBadRequest(text="Invalid setup settings") from None
        try:
            async with lock:
                try:
                    proposal = workflow.validated_setup(body, save=True)
                    names = workflow.setup_name_changes(body, proposal)
                except SetupBlocker as blocker:
                    return _blocked_setup(blocker)
                except (ValueError, TypeError, KeyError, OverflowError):
                    return _blocked_setup(SetupBlocker("draft_incomplete", "review"))
                changes = workflow.configuration_changes(proposal)
                await workflow.persist_setup_updates(changes, names)
                return web.json_response(workflow.saved_view())
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, OverflowError) as error:
            raise web.HTTPServiceUnavailable(
                text=request_error_message(
                    error,
                    logger=_LOGGER,
                    operation="Installation settings save",
                    safe_messages=(),
                    fallback="Installation save could not be confirmed. Check the saved settings before retrying.",
                )
            ) from None

    async def source_refresh(request):
        """Request or observe a source-only refresh without loading or changing saved configuration."""
        if live is None:
            raise web.HTTPConflict(text="Source refresh requires Home Assistant mode")
        async with lock:
            if request.method == "POST":
                catalogue.request_refresh()
            return web.json_response(catalogue.refresh_status())

    async def source_choices(request):
        """Request finite editor scopes through admin authorization, retaining active membership."""
        try:
            if request.method == "POST" and await request.json() != {}:
                raise ValueError("Invalid source choice request")
            async with lock:
                scope = request.match_info["scope"]
                now = datetime.now(UTC)
                if request.method == "POST":
                    catalogue.choices.request(scope, now)
                return web.json_response(catalogue.choices.status(scope, catalogue.value, now))
        except (ValueError, TypeError, KeyError):
            raise web.HTTPBadRequest(
                text="Source choices could not be refreshed. Retry from the appliance settings."
            ) from None

    async def receive_choices(request):
        """Validate the requested bounded peer result without running source reconciliation."""
        try:
            body = await request.clone(client_max_size=MAX_CATALOGUE_REQUEST_BYTES).json()
            async with lock:
                accepted = catalogue.choices.receive(body, datetime.now(UTC))
                return web.json_response({"accepted": accepted})
        except (ValueError, TypeError, KeyError, OverflowError):
            raise web.HTTPBadRequest(text="Invalid source choice response") from None

    app.router.add_post("/v1/ha/source-choices", receive_choices)
    app.router.add_get("/v1/ha/source-choices/{scope}", source_choices)
    app.router.add_post("/v1/ha/source-choices/{scope}", source_choices)
    app.router.add_post("/v1/ha/catalogue", discovery_handler.discovery)
    app.router.add_get("/v1/ha/catalogue/refresh", source_refresh)
    app.router.add_post("/v1/ha/catalogue/refresh", source_refresh)
    places.register(app, catalogue)
    app.router.add_get("/v1/setup", settings)
    app.router.add_put("/v1/setup", configure)
    app.router.add_post("/v1/setup/preview", preview)
    return catalogue
