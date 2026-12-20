"""Validate, project and durably persist setup proposals without HTTP routing."""

from dataclasses import asdict
from datetime import UTC, datetime
from functools import partial

from aiohttp import web

from open_energy_planner.demand.wire import parse_configuration as parse_demand
from open_energy_planner.home_assistant.catalogue import (
    COUNTRY_BIDDING_AREA_HINTS,
    COUNTRY_BIDDING_AREA_OPTIONS,
)
from open_energy_planner.installation.api import catalogue as installation_catalogue
from open_energy_planner.installation.api import warnings
from open_energy_planner.installation.calculation.annual_estimate import annual_estimate
from open_energy_planner.installation.inverter_names import (
    inverter_name_state,
    next_inverter_name_state,
    write_inverter_names,
)
from open_energy_planner.installation.model import InstallationProblem, PVUnit, shared_inverter_ids
from open_energy_planner.installation.storage import document, parse_edit, sources
from open_energy_planner.optimization.domain import Interval
from open_energy_planner.solar.wire import document as solar_document
from open_energy_planner.solar.wire import parse_configuration as parse_solar
from open_energy_planner.solar.wire import validate_configuration_dates
from open_energy_planner.storage.writes import complete_write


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


class SetupWorkflow:
    """Own setup validation, projections, name revisions and durable configuration commits."""

    def __init__(self, *, installation, demand, solar, catalogue, live, persist):
        """Bind the setup workflow to its configuration owners and persistence callback."""
        self.installation = installation
        self.demand = demand
        self.solar = solar
        self.catalogue = catalogue
        self.live = live
        self.persist = persist

    def _stores(self):
        """Return the three configuration owners keyed by their setup document names."""
        return {
            "installation": self.installation,
            "solar": self.solar.store,
            "demand": self.demand.store,
        }

    def settings_view(self, discovery_handler):
        """Project definitions, current discovery metadata and bounded estimate under the setup lock."""
        data = self.catalogue.value
        now = datetime.now(UTC)
        country = data.get("country") if data else None
        return {
            "mode": "home_assistant" if self.live else "synthetic",
            "panel_settings": discovery_handler.panel_settings(),
            "island_mode_status": self.live.grid_mode_status() if self.live else None,
            **self.setup_definitions(),
            "catalogue": self.catalogue.current(now),
            "market_area_options": COUNTRY_BIDDING_AREA_OPTIONS.get(country, ()),
            "market_area_hint": COUNTRY_BIDDING_AREA_HINTS.get(country),
            "devices": self.catalogue.devices(
                installation_catalogue(
                    self.installation,
                    self.solar,
                    self.live.current_snapshot if self.live else None,
                )
            ),
            "annual_estimate": annual_estimate(data["suggestions"]["terms"], data["history"])
            if data
            else None,
        }

    def setup_definitions(self):
        """Project canonical settings without reading unrelated operational state."""
        return {
            "installation": document(self.installation.current),
            "inverter_names": inverter_name_state(self.installation.documents),
            "solar": {
                **solar_document(self.solar.store.current),
                "version": self.solar.store.current.version,
            }
            if self.solar.store.current
            else None,
            "demand": {
                **asdict(self.demand.store.current),
                "version": self.demand.store.current.version,
            }
            if self.demand.store.current
            else None,
        }

    def saved_view(self):
        """Project the saved setup response without reading planning or settlement state."""
        return {
            **self.setup_definitions(),
            "devices": self.catalogue.devices(
                installation_catalogue(self.installation, self.solar)
            ),
            "warnings": warnings(self.installation, self.solar),
        }

    def current_configurations(self):
        """Read the three settings owners under the application lock."""
        return {
            "installation": self.installation.current,
            "solar": self.solar.store.current,
            "demand": self.demand.store.current,
        }

    def check_versions(self, body, *, required):
        """Reject a stale form before changing any of its configuration owners."""
        for name, configuration in self.current_configurations().items():
            expected = configuration.version if configuration is not None else None
            definition = body[name]
            if not required and "expected_version" not in definition:
                continue
            if "expected_version" not in definition or definition["expected_version"] != expected:
                raise web.HTTPConflict(text="Installation settings changed. Reload before saving")

    def validated_setup(self, body, *, save=False):
        """Validate the complete proposal against one current source catalogue."""
        now = datetime.now(UTC)
        current = self.catalogue.current(now)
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
        self.check_versions(body, required=save)
        physical = parse_edit(body["installation"], self.installation.current)
        pv = parse_solar(body["solar"])
        validate_configuration_dates(pv, now)
        self.catalogue.validate_panel_settings(pv, self.solar.store.current, now)
        self.catalogue.validate_membership("installation", physical)
        self.catalogue.validate_membership("solar", pv)
        load = parse_demand(body["demand"])
        self.catalogue.validate_membership("demand", load)
        _validate_energy_membership(
            physical, pv, body["demand"]["terms"], current["data"]["suggestions"]
        )
        _validate_setup_sensors(physical, pv, load, current["data"]["entities"])
        _validate_setup_converters(physical, pv)
        return {"installation": physical, "solar": pv, "demand": load}

    def setup_name_changes(self, body, proposal):
        """Refuse stale or unrelated names without reinterpreting a device ID."""
        edit = body.get("inverter_names")
        if "inverter_names" not in body:
            return None
        if not isinstance(edit, dict) or set(edit) - {"generated"} != {"names", "expected_version"}:
            raise ValueError("Invalid inverter name revision")
        saved = inverter_name_state(self.installation.documents)
        if edit["expected_version"] != saved["version"]:
            raise web.HTTPConflict(text="Inverter names changed. Reload before saving")
        inverter_ids = {
            inverter.inverter_id
            for key in ("installation", "solar")
            for inverter in proposal[key].inverters
        }
        return next_inverter_name_state(edit, saved, inverter_ids)

    def configuration_changes(self, proposal):
        """Keep only proposals whose version differs from the current saved configuration."""
        previous = self.current_configurations()
        return {
            name: candidate
            for name, candidate in proposal.items()
            if previous[name] is None or candidate.version != previous[name].version
        }

    def write_setup_configuration(self, changes, names):
        """Persist the physical configuration and optional names in the same transaction."""
        stores = self._stores()
        document_owners = dict.fromkeys(changes)
        if names is not None:
            document_owners["installation"] = None
        documents = [stores[name].documents for name in document_owners if name != "solar"]
        transaction = (
            self.solar.store.transaction(*documents)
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
                write_inverter_names(self.installation.documents, names)
        return calibration

    def save_setup(self, changes, names=None):
        """Adopt only durably written configuration before restoring forecast owners."""
        stores = self._stores()
        calibration = self.write_setup_configuration(changes, names)
        if "installation" in changes:
            self.installation.install_configuration(changes["installation"], calibration)
        for name in ("demand", "solar"):
            if name in changes:
                # An incomplete runtime update must not admit a previous forecast.
                stores[name].current, stores[name].issue = (
                    changes[name],
                    f"{name}_configuration_unreadable",
                )

    def restore_forecast_settings(self, changes):
        """Restore changed forecast owners after durable storage and old-plan revocation."""
        if "demand" in changes:
            self.demand.restore_committed_configuration()
        if "solar" in changes:
            self.solar.restore_committed_configuration()

    async def commit_setup(self, changes, names=None):
        """Publish durable changes and revoke old commands before restoring updated forecasts."""
        measurement = sources(changes["installation"]) if "installation" in changes else None
        activated = False

        def activate(_changes):
            """Revoke obsolete commands before acknowledging the saved settings."""
            nonlocal activated
            if measurement is not None:
                self.live.install_configuration(measurement)
            else:
                self.live.invalidate(
                    "demand_forecast_pending"
                    if "demand" in changes
                    else "solar_forecast_unavailable"
                )
            activated = True

        try:
            await self.persist(
                partial(self.save_setup, names=names),
                changes,
                activate,
                contract_input=measurement is not None,
                force_replan=False,
                defer_refresh=True,
            )
        finally:
            if activated and ("solar" in changes or "demand" in changes):
                cancellation = await complete_write(self.restore_forecast_settings, changes)
                if cancellation is not None:
                    raise cancellation

    async def persist_setup_updates(self, changes, names):
        """Commit display names alone without invalidating the current energy plan."""
        if changes:
            await self.commit_setup(changes, names)
        elif names is not None:
            cancellation = await complete_write(self.save_setup, {}, names)
            if cancellation is not None:
                raise cancellation
