"""Audit and explicitly repair missing simulated device energy through Recorder."""

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import voluptuous as vol
from homeassistant.components.energy.data import async_get_manager
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.core import Recorder
from homeassistant.components.recorder.db_schema import Statistics, StatisticsShortTerm
from homeassistant.components.recorder.statistics import get_metadata, statistics_during_period
from homeassistant.core import HomeAssistant, SupportsResponse
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter

from .calculation.recorder.balance import ENERGY_TOLERANCE_KWH, FINE_SECONDS, repair_documents

AUDIT_DAYS = 32
SERVICE = "repair_energy_balance"
REPAIR_BOUNDARY_MARGIN_SECONDS = 20
SOURCE_OWNERSHIP_KEY = "oep_test_fixture.balance_sources"


def _matches_entity_rows(actual, expected):
    """Check that the requested sums and states were recorded at their original timestamps."""
    by_start = {row["start"]: row for row in actual}
    for row in expected:
        current = by_start.get(row["start"], {})
        if any(
            abs(current.get(field, float("inf")) - row[field]) > ENERGY_TOLERANCE_KWH
            for field in ("sum", "state")
            if row.get(field) is not None
        ):
            return False
    return True


def _matches_repair_rows(before, expected):
    """Compare each journalled counter against the Recorder readback."""
    return bool(expected) and all(
        _matches_entity_rows(before[period].get(entity, []), rows)
        for period, entities in expected.items()
        for entity, rows in entities.items()
    )


async def _resolve_interrupted_repair(store, journal, before, resolution, *, apply):
    """Close a proven interrupted outcome without queuing any Recorder changes."""
    if (
        apply
        or journal.get("status") != "applying"
        or resolution != journal.get("proposal", {}).get("revision")
    ):
        raise ValueError("Recovery requires the exact interrupted revision and a separate call")
    if _matches_repair_rows(before, journal.get("after")):
        status = "completed"
    elif _matches_repair_rows(before, journal.get("before")):
        status = "aborted"
    else:
        raise ValueError(
            "Recorder has a mixed or unverifiable outcome. No automatic recovery is permitted"
        )
    await store.async_save({**journal, "status": status})
    return {"revision": resolution, "journal_status": status, "applied": False}


def _statistics_payload(row, unit):
    """Convert one kWh repair row to the Recorder counter's native units."""
    converted = {"start": datetime.fromtimestamp(row["start"], UTC)}
    for field in ("sum", "state"):
        if row.get(field) is not None:
            converted[field] = EnergyConverter.convert(row[field], "kWh", unit)
    if row.get("last_reset") is not None:
        converted["last_reset"] = datetime.fromtimestamp(row["last_reset"], UTC)
    return converted


def _prepare_repair_payloads(before, writes, metadata):
    """Retain original rows and convert replacements into Recorder units before journaling."""
    originals = {}
    for period, entities in writes.items():
        originals[period] = {}
        for entity, rows in entities.items():
            stamps = {row["start"] for row in rows}
            originals[period][entity] = [
                row for row in before[period][entity] if row["start"] in stamps
            ]
    payloads = []
    for period, table in (("hour", Statistics), ("5minute", StatisticsShortTerm)):
        for entity, rows in writes[period].items():
            original_metadata = metadata[entity][1]
            unit = original_metadata["unit_of_measurement"]
            normalized = [_statistics_payload(row, unit) for row in rows]
            payloads.append((original_metadata, normalized, table))
    return originals, payloads


def _repair_write_requested(data, journal, result):
    """Validate an exact preview and enforce a quiet Recorder compilation window."""
    if not data.get("apply"):
        return False
    if journal.get("status") == "applying":
        raise ValueError(
            "Previous correction outcome is ambiguous. Inspect Recorder before retrying"
        )
    if not result["repairs"]:
        return False
    if data.get("expected_revision") != result["revision"]:
        raise ValueError("Preview changed. Inspect the current repair proposal first")
    position = dt_util.utcnow().timestamp() % FINE_SECONDS
    if min(position, FINE_SECONDS - position) < REPAIR_BOUNDARY_MARGIN_SECONDS:
        raise ValueError(
            "Close to Recorder compilation boundary. Retry the preview after twenty seconds"
        )
    return True


def _check_replacement_sums(after, writes):
    """Require each queued cumulative sum to appear in the Recorder readback."""
    for period, entities in writes.items():
        for entity, rows in entities.items():
            actual = {row["start"]: row["sum"] for row in after[period][entity]}
            if any(
                abs(actual.get(row["start"], float("inf")) - row["sum"]) > ENERGY_TOLERANCE_KWH
                for row in rows
            ):
                raise ValueError("Repair readback differs from the queued replacement")


def declare_sources(hass, entry, roles, sample):
    """Bind repair authority and the mode's canonical quarter-kWh sampler to this fixture entry."""
    owners = hass.data.setdefault(SOURCE_OWNERSHIP_KEY, {})
    owners[entry.entry_id] = {"roles": dict(roles), "sample": sample}
    entry.async_on_unload(lambda: owners.pop(entry.entry_id, None))


@dataclass(frozen=True)
class _OwnedRepairEvidence:
    """Bind the simulated source sampler and controlled meters to one repair."""

    roles: dict
    consumers: list
    controlled: set
    sample: Callable

    @property
    def sources(self):
        """Return the allowed Recorder counters for the repair read."""
        return {*self.roles, *self.consumers}

    def repair(self, history):
        """Calculate replacements from both native Recorder resolutions."""
        return repair_documents(
            history["hour"],
            history["5minute"],
            self.roles,
            sorted(self.controlled),
            self.controlled,
            sample=self.sample,
        )


def _owned_consumer_meters(hass, entry, preferences):
    """Keep repair read scope limited to this fixture's registered consumers."""
    from . import DOMAIN

    registry = er.async_get(hass)
    return [
        row["stat_consumption"]
        for row in (preferences or {}).get("device_consumption", [])
        if (registered := registry.async_get(row["stat_consumption"]))
        and registered.platform == DOMAIN
        and registered.config_entry_id == entry.entry_id
    ]


async def _owned_repair_evidence(hass, entry):
    """Validate current Energy preferences against live fixture ownership."""
    from .dishwasher import DATA_KEY as DISHWASHER_KEY
    from .ev import DATA_KEY as EV_KEY
    from .existing import channels

    manager = await async_get_manager(hass)
    roles = channels((manager.data or {}).get("energy_sources", []))
    owner = hass.data.get(SOURCE_OWNERSHIP_KEY, {}).get(entry.entry_id, {})
    if owner.get("roles") != roles:
        raise ValueError("Energy sources must match this fixture's actively simulated channels")
    consumers = _owned_consumer_meters(hass, entry, manager.data)
    dishwasher = hass.data[DISHWASHER_KEY]["ids"]["energy"]
    controlled = {dishwasher, *(point["energy"] for point in hass.data[EV_KEY]["points"])}
    if not controlled <= set(consumers):
        raise ValueError("Controlled fixture meters must remain in the Energy dashboard")

    return _OwnedRepairEvidence(roles, consumers, controlled, owner["sample"])


async def _read_history(hass, recorder, sources):
    """Read both native resolutions in kWh without fabricating missing fine endpoints."""
    result = {}
    for period in ("hour", "5minute"):
        result[period] = await recorder.async_add_executor_job(
            statistics_during_period,
            hass,
            dt_util.utcnow() - timedelta(days=AUDIT_DAYS),
            None,
            sources,
            period,
            {"energy": "kWh"},
            {"sum", "state", "last_reset"},
        )
    return result


def _preview_repair(evidence, before, journal):
    """Bind the proposal revision to the exact set of native replacements."""
    repairs, writes = evidence.repair(before)
    revision = sha256(json.dumps(writes, sort_keys=True).encode()).hexdigest()
    result = {
        "revision": revision,
        "repairs": repairs,
        "applied": False,
        "journal_status": journal.get("status"),
    }
    return result, writes


@dataclass(frozen=True)
class _RecorderRepair:
    """Keep the native write, readback and recovery journal within the service lock."""

    hass: HomeAssistant
    recorder: Recorder
    store: Store
    evidence: _OwnedRepairEvidence

    async def read(self):
        """Read the same owned meters at both Recorder resolutions."""
        return await _read_history(self.hass, self.recorder, self.evidence.sources)

    async def apply(self, before, writes, result):
        """Journal the authorized writes, then complete after proven readback."""
        metadata = await self.recorder.async_add_executor_job(
            lambda: get_metadata(
                self.hass, statistic_ids={entity for rows in writes.values() for entity in rows}
            )
        )
        originals, payloads = _prepare_repair_payloads(before, writes, metadata)
        journal = {
            "status": "applying",
            "proposal": result,
            "before": originals,
            "after": writes,
        }
        await self.store.async_save(journal)
        for original_metadata, normalized, table in payloads:
            self.recorder.async_import_statistics(original_metadata, normalized, table)
        await self.recorder.async_block_till_done()
        after = await self.read()
        remaining, _ = self.evidence.repair(after)
        if remaining:
            raise ValueError("Repair readback failed. No automatic replay is permitted")
        _check_replacement_sums(after, writes)
        result["applied"] = True
        result["journal_status"] = "completed"
        await self.store.async_save({**journal, "status": "completed", "proposal": result})
        return result


async def setup_balance(hass, entry):
    """Expose a lab-only preview/apply action with a durable no-replay journal."""
    from . import DOMAIN

    lock = asyncio.Lock()
    store = Store(hass, 1, "oep_test_balance_repairs." + entry.entry_id)

    async def action(call):
        """Read first, require the exact preview and never replay an ambiguous queued correction."""
        async with lock:
            evidence = await _owned_repair_evidence(hass, entry)
            repair = _RecorderRepair(hass, get_instance(hass), store, evidence)
            before = await repair.read()
            journal = await store.async_load() or {}
            if resolution := call.data.get("resolve_ambiguous_revision"):
                return await _resolve_interrupted_repair(
                    store, journal, before, resolution, apply=call.data.get("apply")
                )
            result, writes = _preview_repair(evidence, before, journal)
            if not _repair_write_requested(call.data, journal, result):
                return result
            return await repair.apply(before, writes, result)

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE,
        action,
        schema=vol.Schema(
            {
                vol.Optional("apply", default=False): bool,
                vol.Optional("expected_revision"): str,
                vol.Optional("resolve_ambiguous_revision"): str,
            }
        ),
        supports_response=SupportsResponse.ONLY,
    )
    entry.async_on_unload(lambda: hass.services.async_remove(DOMAIN, SERVICE))
