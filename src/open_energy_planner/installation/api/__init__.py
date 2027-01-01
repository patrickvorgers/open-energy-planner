"""Authenticated native installation settings and capability catalogue, with app-owned persistence."""

from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

from aiohttp import web

from open_energy_planner.core.electrical import normalize_phase
from open_energy_planner.installation.model import shared_inverter_ids
from open_energy_planner.installation.storage import document, parse_edit, sources

INSTALLATION_SETTINGS = web.AppKey("installation_settings", Callable)


def warnings(store, solar):
    """Warn when fixed PV may exceed export capacity. A grid limit grants no equipment curtailment permission."""
    if store.current is None or solar.configuration is None:
        return []
    fixed = {source.inverter_id for source in solar.configuration.sources if not source.can_curtail}
    capacity = sum(
        inverter_item.ac_limit_w
        for inverter_item in solar.configuration.inverters
        if inverter_item.inverter_id in fixed
    )
    return ["fixed_pv_export_limit"] if store.current.export_limit_w < capacity else []


def _inverter_configuration(inverters, inverter_id):
    """Project the existing converter identified by the admitted device binding."""
    inverter = next(item for item in inverters if item.inverter_id == inverter_id)
    return {
        key: getattr(inverter, key) for key in ("inverter_id", "ac_limit_w", "efficiency", "hybrid")
    }


def _reserve_status(battery, measured):
    """Use valid stored-energy evidence without assuming an absent measurement is zero."""
    if battery.device_id not in measured:
        return "measurement_unavailable"
    observation = measured[battery.device_id]
    if observation.initial_kwh >= observation.minimum_kwh:
        return "reserve_satisfied"
    return "recovery_required" if battery.recover_reserve else "below_reserve"


def _battery_device(store, battery, measured):
    """Project an installed battery and its optional reserve and calibration evidence."""
    return {
        "id": battery.device_id,
        "kind": "battery",
        "name": battery.device_id,
        "can_follow_grid": battery.can_follow_grid,
        "energy_entity": battery.energy_entity,
        "configured": True,
        "calibration": store.calibration.document(battery, datetime.now(UTC))
        if battery.calibration_enabled
        else {"status": "disabled"},
        "reserve_status": _reserve_status(battery, measured),
        "soc_power_limits": {
            "charge": [asdict(point) for point in battery.charge_soc_limits],
            "discharge": [asdict(point) for point in battery.discharge_soc_limits],
        },
        "configuration": {
            **{
                key: value
                for key, value in asdict(battery).items()
                if key not in {"charge_soc_limits", "discharge_soc_limits"}
                and (key != "power_schedule" or value is not None)
            },
            "inverter": _inverter_configuration(store.current.inverters, battery.inverter_id),
        },
    }


def _solar_device(source, inverters):
    """Project exact solar capability without presenting legacy geometry for explicit panels."""
    return {
        "id": source.source_id,
        "kind": "solar",
        "name": source.source_id,
        "energy_entity": source.entity_id,
        "configured": True,
        "can_curtail": source.can_curtail,
        "configuration": {
            "source_id": source.source_id,
            "entity_id": source.entity_id,
            "inverter_id": source.inverter_id,
            "capacity_w": source.capacity_w,
            "orientation": None if source.panels else source.orientation,
            "tilt": None if source.panels else source.tilt,
            "measurement_boundary": source.measurement_boundary,
            "can_curtail": source.can_curtail,
            "inverter": _inverter_configuration(inverters, source.inverter_id),
        },
    }


def catalogue(store, solar, snapshot=None):
    """Project configured properties and reserve status independently of commands.

    The optional snapshot supplies measured battery energy. Ignore it when
    current_at(UTC now) rejects its freshness or validity window. An absent,
    rejected or battery-free snapshot yields measurement_unavailable. Confirmed
    configuration properties remain readable without an active plan.
    """
    if store.current is None:
        return None
    if snapshot is not None and not snapshot.current_at(datetime.now(UTC)):
        snapshot = None
    measured = {
        battery.device_id: battery.battery
        for battery in getattr(getattr(snapshot, "problem", None), "batteries", ())
    }
    devices = [_battery_device(store, battery, measured) for battery in store.current.batteries]
    if solar.configuration:
        devices.extend(
            _solar_device(source, solar.configuration.inverters)
            for source in solar.configuration.sources
        )
    return devices


@dataclass(frozen=True)
class InstallationApiRequest:
    """Application components shared by installation settings and catalogue routes."""

    app: object
    store: object
    solar: object
    live: object
    lock: object
    persist: object
    snapshot: object
    membership: object


def _validate_links(candidate, solar):
    """Reject contradictory converter copies or command identities before any settings are committed."""
    if solar.configuration:
        ids = {source.source_id for source in solar.configuration.sources}
        if ids & {battery.device_id for battery in candidate.batteries}:
            raise ValueError("PV and battery identities collide")
        converters = {
            inverter_item.inverter_id: inverter_item
            for inverter_item in solar.configuration.inverters
        }
        for inverter in converters.values():
            normalize_phase(inverter.phase, connection=candidate.effective_connection_phases)
        shared = shared_inverter_ids(candidate.batteries, solar.configuration.sources)
        for inverter in candidate.inverters:
            if inverter.inverter_id in converters and converters[inverter.inverter_id] != inverter:
                raise ValueError("Linked inverter definitions disagree")
            if not inverter.hybrid and inverter.inverter_id in shared:
                raise ValueError("PV and storage sharing requires hybrid connection")


def register(request):
    """Register bounded compare-and-set settings without provider access or physical control."""
    from .monthly_peak import register_peak_history

    register_peak_history(request)
    app = request.app
    store = request.store
    solar = request.solar
    live = request.live
    lock = request.lock
    persist = request.persist
    snapshot = request.snapshot
    membership = request.membership

    async def read_settings():
        """Return cached editable settings and explicit read faults."""
        async with lock:
            return {
                "configuration": document(store.current),
                "issue": store.issue,
                "devices": membership.devices(
                    catalogue(store, solar, live.current_snapshot if live else None)
                ),
                "warnings": warnings(store, solar),
            }

    async def get_settings(_request):
        """Return the installation settings document to the app UI."""
        return web.json_response(await read_settings())

    async def preview(request):
        """Validate a prospective installation without changing forecasting or current settings."""
        try:
            body = await request.json()
            async with lock:
                candidate = parse_edit(body, store.current)
                _validate_links(candidate, solar)
            return web.json_response({"configuration": document(candidate)})
        except (ValueError, TypeError, KeyError, OverflowError):
            raise web.HTTPBadRequest(
                text="Invalid installation settings or converter links"
            ) from None

    async def configure(request):
        """Install a fully persisted settings revision, then derive its matching measurement generation."""
        if live is None:
            raise web.HTTPConflict(text="Installation settings require Home Assistant mode")
        try:
            body = await request.json()
        except (ValueError, TypeError, KeyError, OverflowError):
            raise web.HTTPBadRequest(text="Invalid installation settings") from None
        async with lock:
            try:
                candidate = parse_edit(body, store.current)
                measurement = sources(candidate)
            except (ValueError, TypeError, KeyError, OverflowError):
                raise web.HTTPBadRequest(text="Invalid installation settings") from None
            try:
                membership.validate_membership("installation", candidate)
                _validate_links(candidate, solar)
            except ValueError:
                raise web.HTTPBadRequest(
                    text="Installation must match Energy sources and converter links"
                ) from None
            current = store.current.version if store.current else None
            if body.get("expected_version") != current:
                raise web.HTTPConflict(text="Installation changed. Reload before saving")
            if candidate.version != current:
                await persist(
                    store.save,
                    candidate,
                    lambda _value: live.install_configuration(measurement, installation_saved=True),
                    contract_input=True,
                )
        return await snapshot(request)

    app[INSTALLATION_SETTINGS] = read_settings
    app.router.add_get("/v1/installation", get_settings)
    app.router.add_post("/v1/installation/preview", preview)
    app.router.add_put("/v1/installation", configure)
