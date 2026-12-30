"""Track and acknowledge confirmed outages of configured Home Assistant measurements."""

import asyncio
import logging
from collections import defaultdict
from datetime import datetime, timedelta

from aiohttp import web

from open_energy_planner.appliances.thermal.buffer import BUFFER_COP_ENTITIES
from open_energy_planner.notifications.model import Lifecycle, NoticeText, Notification
from open_energy_planner.runtime.diagnostics.logging import BackgroundLog
from open_energy_planner.storage.writes import complete_write

OUTAGE_DELAY = timedelta(minutes=2)
MAX_CONFIRMATION_GAP = timedelta(minutes=5)
OUTAGE_DOCUMENT = "measurement-outages.json"
NOTICE_CODE = "measurement_outage"
_LOGGER = logging.getLogger(__name__)


def configured_availability_sources(installation, solar, demand, catalogue, ev, thermal):
    """Offer only selected statistics and appliance sources for current HA state checks."""
    suggestions = (catalogue or {}).get("suggestions", {})
    groups = {
        **_installation_meters(installation, suggestions),
        **(
            {f"solar.{source.source_id}": (source.entity_id,) for source in solar.sources}
            if solar is not None
            else {}
        ),
    }
    power_by_meter = {
        row["entity_id"]: row.get("power_entity") for row in suggestions.get("consumers", ())
    }
    equipment = _equipment_meters(ev, thermal)
    groups.update(equipment)
    equipment_by_meter = {entities[0]: group for group, entities in equipment.items()}
    for row in demand.consumers.selected:
        meter = row["entity_id"]
        group = equipment_by_meter.get(meter, f"device.{meter}")
        groups[group] = (*groups.get(group, (meter,)), power_by_meter.get(meter))
    return {
        group: sorted(
            {
                entity
                for entity in entities
                if entity and entity.startswith(("sensor.", "water_heater."))
            }
        )
        for group, entities in groups.items()
    }


def _installation_meters(installation, suggestions):
    """Project the installation and authoritative Energy grid accounting channels."""
    if installation is None:
        return {}
    grid = suggestions.get("settlement", {})
    return {
        "grid": (*grid.get("imports", ()), *grid.get("exports", ())),
        **{
            f"battery.{battery.device_id}": (battery.energy_entity, battery.charge_energy_entity)
            for battery in installation.batteries
        },
    }


def _equipment_meters(ev, thermal):
    """Keep distinct selected EV and thermal device groups."""
    groups = {}
    for kind, rows, fields in (
        ("charger", ev.get("points", ()), ("energy_entity", "power_entity")),
        ("vehicle", ev.get("vehicles", ()), ("soc_entity",)),
        (
            "thermal",
            thermal.get("stores", ()),
            ("energy_entity", "power_entity", "temperature_entity"),
        ),
    ):
        for row in rows:
            if row.get("enabled") is False:
                continue
            entities = tuple(row[field] for field in fields if row.get(field))
            if entities:
                groups[f"device.{kind}.{entities[0]}"] = entities
    for application in thermal.get("applications", ()):
        if application.get("enabled") is False:
            continue
        buffer = application.get("buffer") or {}
        entities = tuple(
            buffer[field]
            for field in ("temperature_entity", *sorted(BUFFER_COP_ENTITIES))
            if buffer.get(field)
        )
        if entities:
            groups[f"device.thermal.{entities[0]}"] = entities
    return groups


def measurement_groups(configuration, report, extra_sources, health, *, island_mode=False):
    """Project only configured, explicitly reported measurement states."""
    reported = {reading.key for reading in report.readings}
    failed = {issue.key for issue in report.issues}
    groups = defaultdict(dict)
    present = reported | failed
    for binding in configuration.bindings:
        group = _source_group(binding.key, island_mode)
        if group is not None and binding.key in present:
            groups[group][binding.entity_id] = binding.key in failed or groups[group].get(
                binding.entity_id, False
            )
    if isinstance(health, dict):
        _include_availability(groups, extra_sources, health, island_mode)
    return groups


def _include_availability(groups, extra_sources, health, island_mode):
    """Admit only booleans for currently selected diagnostic sources."""
    for group, entities in extra_sources.items():
        if island_mode and group == "grid":
            continue
        for entity in entities:
            available = health.get(entity)
            if type(available) is bool:
                groups[group][entity] = not available or groups[group].get(entity, False)


def configured_measurement_groups(configuration, extra_sources):
    """Distinguish a removed binding from a binding absent in this capture."""
    groups = {group: set(entities) for group, entities in extra_sources.items()}
    for binding in configuration.bindings:
        group = _source_group(binding.key, False)
        if group is not None:
            groups.setdefault(group, set()).add(binding.entity_id)
    return groups


def blocking_groups(configuration, report, island_mode):
    """Identify active required readings independently of the notification debounce."""
    failed = {issue.key for issue in report.issues}
    return {
        _source_group(binding.key, island_mode)
        for binding in configuration.bindings
        if binding.required and binding.key in failed
    }


def _source_group(key, island_mode):
    """Group readings from the grid and from each individually configured device."""
    parts = key.split(".")
    if parts[0] == "grid":
        return None if island_mode or key == "grid.island_mode" else "grid"
    if len(parts) >= 3 and parts[0] in {"battery", "solar", "device"}:
        return ".".join(parts[:2])
    if parts[0] in {"battery", "household", "pv"}:
        return parts[0]
    return None


class MeasurementOutages:
    """Persist confirmed episodes via the application's existing runtime state writer."""

    def __init__(self, documents):
        """Load the small per-installation document independently of the plan repository."""
        self.documents = documents
        self.committed = documents.read_many((OUTAGE_DOCUMENT,)).get(OUTAGE_DOCUMENT)
        self.write_lock = asyncio.Lock()
        self.pending = {}
        self.unsaved = None

    def _state(self):
        """Read the durable ledger independently of pending writes."""
        return self.committed or {"active": {}, "recovered": []}

    async def observe(self, groups, captured_at, **options):
        """Apply and flush an observation when the caller owns the write lifecycle."""
        self.stage(groups, captured_at, **options)
        await self.flush()

    def stage(
        self,
        groups,
        captured_at,
        *,
        configured=None,
        blocking=(),
        suppress_active=False,
        defer_confirmation=False,
        catalogue_sources=None,
    ):
        """Stage confirmed transitions without waiting on persistence."""
        if suppress_active:
            self.pending.clear()
            return
        previous = self.unsaved if self.unsaved is not None else self._state()
        active = _configured_episodes(previous["active"], configured, blocking, catalogue_sources)
        recovered = [row for row in previous["recovered"] if not row["seen"]]
        for group, sensors in groups.items():
            failed = sorted(entity for entity, broken in sensors.items() if broken)
            current = active.get(group)
            if failed:
                episode = self._confirm(
                    group, current, failed, captured_at, group in blocking, defer_confirmation
                )
                if episode is not None:
                    active[group] = _track_catalogue(episode, group, catalogue_sources)
            else:
                self.pending.pop(group, None)
                if _can_recover(current, sensors, captured_at):
                    closed = active.pop(group)
                    if not closed["seen"]:
                        recovered.append({**closed, "recovered_at": captured_at.isoformat()})
        self.pending = {group: start for group, start in self.pending.items() if group in groups}
        changed = {"active": active, "recovered": recovered}
        if changed != previous:
            self.unsaved = changed

    async def flush(self):
        """Serialize this document's writes while observations can stage newer transitions."""
        async with self.write_lock:
            while self.unsaved is not None:
                staged = self.unsaved
                cancellation = await complete_write(self.documents.write, OUTAGE_DOCUMENT, staged)
                self.committed = staged
                if self.unsaved is staged:
                    self.unsaved = None
                if cancellation is not None:
                    raise cancellation

    def _confirm(self, group, current, failed, captured_at, blocking, defer_confirmation):
        """Extend the group episode only with independently confirmed sensors."""
        existing = set(current["entities"]) if current is not None else set()
        confirmed = self._confirmed_failures(
            group, failed, existing, captured_at, defer_confirmation
        )
        if current is not None:
            return {
                **current,
                "key": f"measurement-outage:{group}:{current['since']}:{captured_at.isoformat()}"
                if confirmed
                else current["key"],
                "entities": sorted(existing | confirmed.keys()),
                "seen": current["seen"] and not confirmed,
                "blocking": blocking,
            }
        if not confirmed:
            return None
        first = min(confirmed.values())
        return {
            "key": f"measurement-outage:{group}:{first.isoformat()}",
            "since": first.isoformat(),
            "entities": sorted(confirmed),
            "seen": False,
            "blocking": blocking,
        }

    def _confirmed_failures(self, group, failed, existing, captured_at, defer_confirmation):
        """Keep a confirmation window per failing sensor across adjacent captures."""
        previous = self.pending.get(group, {})
        pending = {}
        confirmed = {}
        for entity in set(failed) - existing:
            first, last = previous.get(entity, (captured_at, captured_at))
            if not timedelta() <= captured_at - last <= MAX_CONFIRMATION_GAP:
                first = captured_at
            if not defer_confirmation and captured_at - first >= OUTAGE_DELAY:
                confirmed[entity] = first
            else:
                pending[entity] = first, captured_at
        self.pending[group] = pending
        return confirmed

    def notices(self):
        """Keep active warnings visible and show unread recovered episodes."""
        state = self._state()
        return tuple(
            _notice(row)
            for row in (*state["active"].values(), *state["recovered"])
            if "recovered_at" not in row or not row["seen"]
        )

    async def seen(self, key):
        """Acknowledge this exact episode even if recovery occurred during the click."""
        state = self.unsaved if self.unsaved is not None else self._state()
        active = {
            group: {**row, "seen": True} if row["key"] == key else row
            for group, row in state["active"].items()
        }
        if not any(row["key"] == key for row in (*active.values(), *state["recovered"])):
            raise web.HTTPConflict(text="The sensor outage has changed")
        recovered = [row for row in state["recovered"] if row["key"] != key and not row["seen"]]
        updated = {"active": active, "recovered": recovered}
        if updated != state or self.unsaved is not None:
            self.unsaved = updated
            await self.flush()


def _track_catalogue(row, group, catalogue_sources):
    """Retain the last authoritative membership for catalogue-only bindings."""
    if catalogue_sources is None:
        return row
    inferred = sorted(set(row["entities"]) & catalogue_sources.get(group, set()))
    return {**row, "catalogue_entities": inferred}


def _configured_episodes(previous, configured, blocking, catalogue_sources):
    """Forget known removals and retain catalogue-derived sources until discovery finishes."""
    active = {}
    for group, row in previous.items():
        entities = row["entities"]
        if configured is not None:
            selected = set(configured.get(group, ()))
            if catalogue_sources is None:
                selected.update(row.get("catalogue_entities", ()))
            entities = sorted(set(entities) & selected)
        if entities:
            active[group] = {**row, "entities": entities, "blocking": group in blocking}
    return active


def _can_recover(row, sensors, captured_at):
    """Require a complete healthy capture at or after the retained episode start."""
    return (
        row is not None
        and set(row["entities"]).issubset(sensors)
        and captured_at >= datetime.fromisoformat(row["since"])
    )


def _notice(row):
    """Describe the affected configured source and the actual recovery boundary."""
    entities = ", ".join(row["entities"])
    recovered_at = row.get("recovered_at")
    effect = (
        "A new plan cannot be calculated until this measurement returns."
        if row.get("blocking")
        else "Energy totals or graphs that use this measurement may have gaps."
    )
    return Notification(
        row["key"],
        NOTICE_CODE,
        NoticeText(
            "Sensor readings recovered" if recovered_at else "Sensor readings unavailable",
            (
                f"{entities}\n\nHome Assistant is reporting usable readings again. Data from the outage period may still be missing."
                if recovered_at
                else f"{entities}\n\nHome Assistant is not reporting a usable value. {effect}"
                "\n\nCheck the listed sensors in Home Assistant."
            ),
            "Check installation",
            "/setup",
            "info" if recovered_at else "warning",
        ),
        state=Lifecycle.RECOVERED if recovered_at else Lifecycle.ACTIVE,
        blocks=("planning",) if row.get("blocking") and not recovered_at else (),
        since=datetime.fromisoformat(row["since"]),
        recovered_at=datetime.fromisoformat(recovered_at) if recovered_at else None,
        acknowledged=row["seen"],
    )


def register_outages(app, center, documents, *, reports_current):
    """Connect the outage owner to the existing notification center."""
    outages = MeasurementOutages(documents)

    def current_notices():
        """Keep recovered events visible during a general Home Assistant disconnect."""
        notices = outages.notices()
        if reports_current():
            return notices
        return tuple(notice for notice in notices if notice.state is Lifecycle.RECOVERED)

    center.register("measurement-outages", current_notices)
    worker = None
    status = BackgroundLog(_LOGGER, "Sensor outage notification write")

    async def flush():
        """Serialize archive writes without extending the accepted observation response."""
        try:
            if outages.unsaved is None:
                return
            await outages.flush()
        except OSError:
            status.exception(
                "The transition will be retried on the next observation.", expected=True
            )
        else:
            status.success("Confirmed sensor incidents were saved.")

    def submit(groups, captured_at, **options):
        """Stage the admitted capture synchronously, then schedule its independent document write."""
        nonlocal worker
        outages.stage(groups, captured_at, **options)
        if outages.unsaved is not None and (worker is None or worker.done()):
            worker = asyncio.create_task(flush())

    async def drain(_app):
        """Give staged evidence its final write opportunity before the repository closes."""
        yield
        if worker is not None:
            await worker
        if outages.unsaved is not None:
            await flush()

    app.cleanup_ctx.append(drain)

    async def seen(request):
        """Acknowledge the exact displayed incident through the document writer."""
        await outages.seen(request.query.get("key"))
        return web.json_response({"acknowledged": True})

    app.router.add_post("/v1/notifications/measurement-outage-seen", seen)
    return submit
