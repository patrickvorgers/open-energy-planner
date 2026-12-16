"""App-owned setup interface and bounded HA discovery metadata. No HA or device drivers."""

import logging
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from functools import partial

from aiohttp import web

from open_energy_planner.demand.wire import parse_configuration as parse_demand
from open_energy_planner.home_assistant.catalogue import (
    COUNTRY_BIDDING_AREA_HINTS,
    COUNTRY_BIDDING_AREA_OPTIONS,
    MAX_CATALOGUE_REQUEST_BYTES,
    HACatalogue,
)
from open_energy_planner.home_assistant.setup_catalogue import SetupDiscovery
from open_energy_planner.installation.api import catalogue as installation_catalogue
from open_energy_planner.installation.api import places, warnings
from open_energy_planner.installation.calculation.annual_estimate import annual_estimate
from open_energy_planner.installation.inverter_names import (
    inverter_name_state,
    next_inverter_name_state,
    write_inverter_names,
)
from open_energy_planner.installation.model import InstallationProblem, PVUnit, shared_inverter_ids
from open_energy_planner.installation.storage import document, parse_edit, sources
from open_energy_planner.notifications.api import NOTIFICATIONS
from open_energy_planner.optimization.domain import Interval
from open_energy_planner.runtime.diagnostics.logging import request_error_message
from open_energy_planner.solar.wire import document as solar_document
from open_energy_planner.solar.wire import parse_configuration as parse_solar
from open_energy_planner.solar.wire import validate_configuration_dates
from open_energy_planner.storage.writes import complete_write

_LOGGER = logging.getLogger(__name__)


def _matches_energy_battery(battery, hint):
    """Prefer Energy's cumulative meter and fall back to SoC or power only for an unbound battery."""
    if battery.energy_entity == hint["energy_entity"]:
        return True
    if battery.energy_entity is not None:
        return False
    if hint["soc_entity"] and battery.soc_entity == hint["soc_entity"]:
        return True
    return bool(hint["power_entity"] and battery.power_entity == hint["power_entity"])


def _validate_energy_membership(physical, pv, terms, hints):
    """Keep every proposed solar source, battery and household term tied to Energy."""
    if {source.entity_id for source in pv.sources} != set(hints["solar_sources"]):
        raise ValueError("Solar sources must match the Energy dashboard")
    unmatched = list(physical.batteries)
    for hint in hints["batteries"]:
        match = next(
            (battery for battery in unmatched if _matches_energy_battery(battery, hint)), None
        )
        if match is None:
            raise ValueError("Battery sensors must match the Energy dashboard")
        unmatched.remove(match)
    if unmatched:
        raise ValueError("Remove or restore saved batteries absent from Energy")
    if terms != hints["terms"]:
        raise ValueError("Use the complete Energy dashboard household balance")


def _require_sensor(entities, entity, kind):
    """Require the selected sensor to have current HA metadata for its measurement role."""
    item = entities.get(entity, {})
    units = {"power": ("W", "kW"), "energy": ("Wh", "kWh", "MWh"), "battery": ("%",)}
    message = "Choose an available sensor of the required type"
    if item.get("unit") not in units[kind] or item.get("device_class") != kind:
        raise ValueError(message)
    if kind == "energy" and item.get("state_class") not in ("total", "total_increasing"):
        raise ValueError(message)


def _validate_setup_sensors(physical, pv, load, catalogue_entities):
    """Validate all proposed grid, demand, PV and battery sensors before publication."""
    entities = {item["entity_id"]: item for item in catalogue_entities}
    _require_sensor(entities, physical.grid_power_entity, "power")
    for entity in physical.additional_grid_power_entities:
        _require_sensor(entities, entity, "power")
    for term in load.terms:
        _require_sensor(entities, term.entity_id, "energy")
    if physical.grid_export_entity:
        _require_sensor(entities, physical.grid_export_entity, "energy")
    for entity in physical.additional_grid_export_entities:
        _require_sensor(entities, entity, "energy")
    for source in pv.sources:
        _require_sensor(entities, source.entity_id, "energy")
    for battery in physical.batteries:
        _require_sensor(entities, battery.soc_entity, "battery")
        _require_sensor(entities, battery.power_entity, "power")


def _validate_setup_converters(physical, pv):
    """Apply linked-device domain invariants without running a solver or inventing measured SoC."""
    converters = {inverter.inverter_id: inverter for inverter in pv.inverters}
    for converter in physical.inverters:
        if converter.inverter_id in converters and converters[converter.inverter_id] != converter:
            raise ValueError("Shared inverter definitions disagree")
        converters[converter.inverter_id] = converter
    ids = {source.source_id for source in pv.sources}
    if ids & {battery.device_id for battery in physical.batteries}:
        raise ValueError("Device identities collide")
    if any(
        not converters[inverter_id].hybrid
        for inverter_id in shared_inverter_ids(physical.batteries, pv.sources)
    ):
        raise ValueError("PV and storage sharing requires a hybrid converter")
    InstallationProblem(
        (
            Interval(
                datetime.now(UTC),
                1,
                0,
                0,
                0,
                0,
                pv_sources=tuple((source.source_id, 0) for source in pv.sources),
            ),
        ),
        tuple(converters.values()),
        (),
        tuple(
            PVUnit(source.source_id, source.inverter_id, source.can_curtail)
            for source in pv.sources
        ),
        physical.import_limit_w,
        physical.export_limit_w,
    )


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
    app[NOTIFICATIONS].register("solar-panels", discovery_handler.panel_notifications)

    async def settings(request):
        """Return app definitions and mandatory Energy discovery, requesting a refresh only when needed or explicit."""
        async with lock:
            if (
                catalogue.current(datetime.now(UTC))["stale"] or request.query.get("refresh") == "1"
            ) and catalogue.requested is None:
                catalogue.request_refresh()
            return web.json_response(settings_view())

    def settings_view():
        """Project definitions, current discovery metadata and bounded estimate under the setup lock."""
        data = catalogue.value
        now = datetime.now(UTC)
        country = data.get("country") if data else None
        return {
            "mode": "home_assistant" if live else "synthetic",
            "panel_settings": discovery_handler.panel_settings(),
            **setup_definitions(),
            "catalogue": catalogue.current(now),
            "market_area_options": COUNTRY_BIDDING_AREA_OPTIONS.get(country, ()),
            "market_area_hint": COUNTRY_BIDDING_AREA_HINTS.get(country),
            "devices": catalogue.devices(
                installation_catalogue(installation, solar, live.current_snapshot if live else None)
            ),
            "annual_estimate": annual_estimate(data["suggestions"]["terms"], data["history"])
            if data
            else None,
        }

    def setup_definitions():
        """Project canonical settings without reading unrelated operational state."""
        return {
            "installation": document(installation.current),
            "inverter_names": inverter_name_state(installation.documents),
            "solar": {**solar_document(solar.store.current), "version": solar.store.current.version}
            if solar.store.current
            else None,
            "demand": {**asdict(demand.store.current), "version": demand.store.current.version}
            if demand.store.current
            else None,
        }

    def current_configurations():
        """Read the three settings owners under the application lock."""
        return {
            "installation": installation.current,
            "solar": solar.store.current,
            "demand": demand.store.current,
        }

    def check_versions(body, *, required):
        """Reject a stale form before changing any of its configuration owners."""
        for name, configuration in current_configurations().items():
            expected = configuration.version if configuration is not None else None
            definition = body[name]
            if not required and "expected_version" not in definition:
                continue
            if "expected_version" not in definition or definition["expected_version"] != expected:
                raise web.HTTPConflict(text="Installation settings changed. Reload before saving")

    def validated_setup(body, *, save=False):
        """Validate the complete proposal against one current source catalogue."""
        now = datetime.now(UTC)
        current = catalogue.current(now)
        if (
            current["stale"]
            or not current["data"]
            or current["data"]["suggestions"]["energy_status"] != "ready"
        ):
            raise web.HTTPConflict(
                text="Connect Home Assistant and complete its Energy dashboard before setup"
            )
        if set(body) - {"inverter_names"} != {"installation", "solar", "demand"}:
            raise ValueError("Complete setup required")
        check_versions(body, required=save)
        physical = parse_edit(body["installation"], installation.current)
        pv = parse_solar(body["solar"])
        validate_configuration_dates(pv, now)
        catalogue.validate_panel_settings(pv, solar.store.current, now)
        catalogue.validate_membership("installation", physical)
        catalogue.validate_membership("solar", pv)
        load = parse_demand(body["demand"])
        catalogue.validate_membership("demand", load)
        _validate_energy_membership(
            physical, pv, body["demand"]["terms"], current["data"]["suggestions"]
        )
        _validate_setup_sensors(physical, pv, load, current["data"]["entities"])
        _validate_setup_converters(physical, pv)
        return {"installation": physical, "solar": pv, "demand": load}

    def setup_name_changes(body, proposal):
        """Refuse stale or unrelated names without reinterpreting a device ID."""
        edit = body.get("inverter_names")
        if "inverter_names" not in body:
            return None
        if not isinstance(edit, dict) or set(edit) - {"generated"} != {"names", "expected_version"}:
            raise ValueError("Invalid inverter name revision")
        saved = inverter_name_state(installation.documents)
        if edit["expected_version"] != saved["version"]:
            raise web.HTTPConflict(text="Inverter names changed. Reload before saving")
        inverter_ids = {
            inverter.inverter_id
            for key in ("installation", "solar")
            for inverter in proposal[key].inverters
        }
        return next_inverter_name_state(edit, saved, inverter_ids)

    def write_setup_configuration(stores, changes, names):
        """Persist the physical configuration and optional names in the same transaction."""
        document_owners = dict.fromkeys(changes)
        if names is not None:
            document_owners["installation"] = None
        documents = [stores[name].documents for name in document_owners if name != "solar"]
        transaction = (
            solar.store.transaction(*documents)
            if "solar" in changes
            else documents[0].transaction(*documents[1:])
        )
        calibration = None
        with transaction:
            for name, candidate in changes.items():
                progress = stores[name].write_configuration(candidate)
                if name == "installation":
                    calibration = progress
            if names is not None:
                write_inverter_names(installation.documents, names)
        return calibration

    def save_setup(changes, names=None):
        """Adopt only durably written configuration before restoring forecast owners."""
        stores = {"installation": installation, "solar": solar.store, "demand": demand.store}
        calibration = write_setup_configuration(stores, changes, names)
        if "installation" in changes:
            installation.install_configuration(changes["installation"], calibration)
        for name in ("demand", "solar"):
            if name in changes:
                # An incomplete runtime update must not admit a previous forecast.
                stores[name].current, stores[name].issue = (
                    changes[name],
                    f"{name}_configuration_unreadable",
                )

    def restore_forecast_settings(changes):
        """Restore changed forecast owners after durable storage and old-plan revocation."""
        if "demand" in changes:
            demand.restore_committed_configuration()
        if "solar" in changes:
            solar.restore_committed_configuration()

    async def commit_setup(changes, names=None):
        """Publish durable changes and revoke old commands before restoring updated forecasts."""
        measurement = sources(changes["installation"]) if "installation" in changes else None
        activated = False

        def activate(_changes):
            """Revoke obsolete commands before acknowledging the saved settings."""
            nonlocal activated
            if measurement is not None:
                live.install_configuration(measurement)
            else:
                live.invalidate(
                    "demand_forecast_pending"
                    if "demand" in changes
                    else "solar_forecast_unavailable"
                )
            activated = True

        try:
            await persist(
                partial(save_setup, names=names),
                changes,
                activate,
                contract_input=measurement is not None,
                force_replan=False,
                defer_refresh=True,
            )
        finally:
            if activated and ("solar" in changes or "demand" in changes):
                cancellation = await complete_write(restore_forecast_settings, changes)
                if cancellation is not None:
                    raise cancellation

    async def preview(request):
        """Check a prospective setup without writing definitions or running a solver."""
        if live is None:
            raise web.HTTPConflict(text="Setup requires Home Assistant mode")
        try:
            body = await request.json()
            async with lock:
                proposal = validated_setup(body)
            return web.json_response(
                {
                    "batteries": len(proposal["installation"].batteries),
                    "solar_sources": len(proposal["solar"].sources),
                    "annual_kwh": proposal["demand"].annual_kwh,
                }
            )
        except (ValueError, TypeError, KeyError, OverflowError):
            raise web.HTTPBadRequest(
                text="Invalid setup: check units, ratings and shared inverter links"
            ) from None

    async def persist_setup_updates(changes, names):
        """Commit display names alone without invalidating the current energy plan."""
        if changes:
            await commit_setup(changes, names)
        elif names is not None:
            cancellation = await complete_write(save_setup, {}, names)
            if cancellation is not None:
                raise cancellation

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
                    proposal = validated_setup(body, save=True)
                    names = setup_name_changes(body, proposal)
                except (ValueError, TypeError, KeyError, OverflowError):
                    raise web.HTTPBadRequest(
                        text="Invalid setup: check units, ratings and shared inverter links"
                    ) from None
                previous = current_configurations()
                changes = {
                    name: candidate
                    for name, candidate in proposal.items()
                    if previous[name] is None or candidate.version != previous[name].version
                }
                await persist_setup_updates(changes, names)
                return web.json_response(
                    {
                        **setup_definitions(),
                        "devices": catalogue.devices(installation_catalogue(installation, solar)),
                        "warnings": warnings(installation, solar),
                    }
                )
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
