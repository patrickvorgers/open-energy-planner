"""Read compact settlement evidence through native Recorder APIs, never direct SQL."""

import asyncio
import json
import logging
from datetime import datetime, timedelta
from math import isfinite

from homeassistant.components.energy.data import async_get_manager
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import get_metadata, statistics_during_period
from homeassistant.util import dt as dt_util

from .history import usable_recorder_energy_sum
from .recorder_batches import channel_batches
from .settlement_inventory import read_inventory
from .settlement_timing import read_battery_timing

QUARTER_SECONDS = 900
STATISTIC_SECONDS = 300
HOUR_SECONDS = 3600
MAX_CAPTURE_DAYS = 1
MAX_CAPTURE_INTERVALS = 96
MAX_CAPTURE_REQUEST_BACKOFFS = MAX_CAPTURE_INTERVALS
MAX_SETTLEMENT_REPORT_BYTES = 192 * 1024
CAPTURE_TIMEOUT_SECONDS = 30
RETRY_MINUTES = 15
# One micro-Wh absorbs unit-conversion roundoff without admitting real counter resets.
COUNTER_ROUNDING_KWH = 1e-9
# Match the app's settlement wire bounds before accepting a frame into the batch.
MAX_SETTLEMENT_ENERGY_KWH = 1_000_000
MAX_SETTLEMENT_METER_KWH = 1_000_000_000
_LOGGER = logging.getLogger(__name__)


def _grid_meters(data):
    """Read legacy or grouped AC grid meters from current HA Energy sources."""
    imports, exports = [], []
    for source in (data or {}).get("energy_sources", []):
        if source.get("type") == "grid":
            imports.extend(
                [source["stat_energy_from"]]
                if source.get("stat_energy_from")
                else [row_item["stat_energy_from"] for row_item in source.get("flow_from", [])]
            )
            exports.extend(
                [source["stat_energy_to"]]
                if source.get("stat_energy_to")
                else [row_item["stat_energy_to"] for row_item in source.get("flow_to", [])]
            )
    return imports, exports


def _settlement_entities(bindings, imports, exports, start):
    """Collect the request's required meters and report the first unavailable battery binding."""
    entities = (
        {energy_term["entity_id"] for energy_term in bindings["terms"]}
        | set(imports)
        | set(exports)
    )
    entities.update(solar_flow["entity_id"] for solar_flow in bindings["solar"])
    for battery_item in bindings["batteries"]:
        if not battery_item.get("energy_entity"):
            _LOGGER.warning(
                "Settlement capture stopped at %s: Battery energy meter energy_entity "
                "is required for %s: %r",
                start.isoformat(),
                battery_item["soc_entity"],
                battery_item.get("energy_entity"),
            )
            return None
    entities.update(battery_item["energy_entity"] for battery_item in bindings["batteries"])
    return entities


def _recorder_endpoints(
    hass, entities, start, end, *, periods=(("5minute", STATISTIC_SECONDS), ("hour", HOUR_SECONDS))
):
    """Read normalized sums and states through bounded batches for each supported interval."""
    metadata = {}
    for batch in channel_batches(entities):
        metadata.update(get_metadata(hass, statistic_ids=set(batch)))
    usable = {
        entity_item
        for entity_item in entities
        if entity_item in metadata and usable_recorder_energy_sum(metadata[entity_item])
    }
    datasets = []
    for period, seconds in periods:
        rows = {}
        for batch in channel_batches(usable):
            rows.update(
                statistics_during_period(
                    hass,
                    datetime.fromtimestamp(
                        int(start.timestamp()) // seconds * seconds - HOUR_SECONDS,
                        start.tzinfo,
                    ),
                    end,
                    set(batch),
                    period,
                    {"energy": "kWh"},
                    {"sum", "state"},
                )
            )
        datasets.append(
            (
                {
                    entity_item: {
                        row["start"] + seconds: row
                        for row in rows.get(entity_item, ())
                        if row.get("sum") is not None
                    }
                    for entity_item in entities
                },
                seconds,
            )
        )
    return usable, datasets


def _read_battery_activity(hass, request, now):
    """Use the same HA cumulative statistics as Energy, separately from optional SoC."""
    report = read_inventory(hass, request, now)
    details = request["battery_inventory"]
    if "energy_meters" in details:
        report["battery_energy"] = _long_term_battery_energy(
            hass, request, details["energy_meters"]
        )
    return report


def _long_term_battery_energy(hass, request, meters):
    """Read the exact hourly sums at the day edges, with brackets for fractional-hour zones."""
    entities = {entity for pair in (meters or {}).values() for entity in pair if entity}
    if not entities:
        return {}
    start, end = (datetime.fromisoformat(request[key]) for key in ("start", "end"))
    rounded_end = end + timedelta(seconds=(-end.timestamp()) % HOUR_SECONDS)
    _, ((rows, _seconds),) = _recorder_endpoints(
        hass, sorted(entities), start, rounded_end, periods=(("hour", HOUR_SECONDS),)
    )
    return {
        entity: _daily_energy_delta(rows[entity], start.timestamp(), end.timestamp())
        for entity in sorted(entities)
    }


def _hour_sum(rows, target):
    """Require both statistics when the requested boundary falls between hours."""
    if target in rows:
        return rows[target]["sum"]
    bracket = _interpolated_endpoint(rows, target, HOUR_SECONDS)
    return bracket[0] if bracket else None


def _daily_energy_delta(rows, start, end):
    """Reject missing, decreasing or unbounded cumulative evidence."""
    opening, closing = _hour_sum(rows, start), _hour_sum(rows, end)
    if opening is None or closing is None:
        return None
    delta = closing - opening
    if isfinite(delta) and -COUNTER_ROUNDING_KWH <= delta <= MAX_SETTLEMENT_ENERGY_KWH:
        return max(0, delta)
    return None


def _interpolated_endpoint(rows, target, seconds):
    """Use a complete counter bracket without interpolating across a reset."""
    left = target // seconds * seconds
    start_counter_entry, end_counter_entry = rows.get(left), rows.get(left + seconds)
    if not (start_counter_entry and end_counter_entry):
        return None
    if start_counter_entry.get("state") is None or end_counter_entry.get("state") is None:
        return None
    if not end_counter_entry["sum"] >= start_counter_entry["sum"] - COUNTER_ROUNDING_KWH:
        return None
    part = (target - left) / seconds
    return (
        start_counter_entry["sum"] + (end_counter_entry["sum"] - start_counter_entry["sum"]) * part,
        start_counter_entry["state"]
        + (end_counter_entry["state"] - start_counter_entry["state"]) * part,
        "estimated_hourly" if seconds == HOUR_SECONDS else "estimated_boundary",
    )


class _RecorderSettlement:
    """Selected Recorder channels and their normalized endpoint datasets."""

    def __init__(self, hass, entities, window):
        """Load normalized Recorder endpoints once for the requested channels and window."""
        self.entities = sorted(entities)
        self.usable, self.datasets = _recorder_endpoints(hass, entities, *window)

    def _endpoint(self, entity, instant):
        """Prefer fine sums and their brackets before trying the hourly fallback."""
        if entity not in self.usable:
            raise ValueError(f"Energy statistics metadata is unusable: {entity}")
        target = instant.timestamp()
        for data, seconds in self.datasets:
            rows = data[entity]
            if target in rows:
                row = rows[target]
                return (
                    float(row["sum"]),
                    float(row["state"]) if row.get("state") is not None else None,
                    "estimated_hourly" if seconds == HOUR_SECONDS else "recorded",
                )
            estimated = _interpolated_endpoint(rows, target, seconds)
            if estimated is not None:
                return estimated
        raise ValueError(f"Settlement statistics have a gap: {entity} at {instant.isoformat()}")

    def _channel_values(self, entity, cursor, right):
        """Validate cumulative and physical counter evidence before retaining a channel."""
        start_counter, meter, start_quality = self._endpoint(entity, cursor)
        end_counter, _, end_quality = self._endpoint(entity, right)
        delta = end_counter - start_counter
        valid_delta = (
            isfinite(delta) and -COUNTER_ROUNDING_KWH <= delta <= MAX_SETTLEMENT_ENERGY_KWH
        )
        valid_meter = meter is None or 0 <= meter <= MAX_SETTLEMENT_METER_KWH
        if not (valid_delta and valid_meter):
            raise ValueError(f"Invalid settlement sum: {entity}")
        return delta, meter, start_quality, end_quality

    def frame(self, cursor, right):
        """Build one complete quarter fragment with the least precise channel quality."""
        channels, meters, quality = {}, {}, "recorded"
        for entity in self.entities:
            delta, meter, start_quality, end_quality = self._channel_values(entity, cursor, right)
            channels[entity] = max(0, delta)
            if meter is not None:
                meters[entity] = meter
            for candidate in (start_quality, end_quality):
                if candidate == "estimated_hourly" or (
                    candidate == "estimated_boundary" and quality == "recorded"
                ):
                    quality = candidate
        return {
            "start": cursor.isoformat(),
            "end": right.isoformat(),
            "channels": channels,
            "battery_start": {},
            "battery_end": {},
            "meter_start": meters,
            "quality": quality,
        }


def _read_settlement(hass, entities, window, report):
    """Scan bounded intervals and keep coverage open for missing or invalid evidence."""
    records = _RecorderSettlement(hass, entities, window)
    report_bytes = len(json.dumps(report).encode())
    frames, cursor = _scan_settlement_frames(records, window, report_bytes)
    if cursor <= window[0]:
        return None
    return {**report, "frames": frames, "scanned_until": cursor.isoformat()}


def _scan_settlement_frames(records, window, report_bytes):
    """Advance the scanned cursor only through intervals that fit the existing report budget."""
    start, end = window
    frames, cursor, unavailable = [], start, False
    for _ in range(MAX_CAPTURE_INTERVALS):
        if cursor >= end:
            break
        boundary = datetime.fromtimestamp(
            (int(cursor.timestamp()) // QUARTER_SECONDS + 1) * QUARTER_SECONDS,
            cursor.tzinfo,
        )
        right = min(end, boundary)
        try:
            frame = records.frame(cursor, right)
            added_bytes = len(json.dumps(frame, allow_nan=False).encode()) + (2 if frames else 0)
            if report_bytes + added_bytes > MAX_SETTLEMENT_REPORT_BYTES:
                break
            frames.append(frame)
            report_bytes += added_bytes
        except (ValueError, TypeError) as error:
            if not unavailable:
                _LOGGER.debug(
                    "Settlement interval unavailable at %s: %s. Later intervals continue. "
                    "Missing measurements remain uncovered and are retried during daily recovery.",
                    cursor.isoformat(),
                    error,
                )
            unavailable = True
        cursor = right
    return frames, cursor


def _capture_range(request, now):
    """Admit only aware Recorder windows within the completed bounded history."""
    start, end = (datetime.fromisoformat(request[key]) for key in ("start", "end"))
    if start.utcoffset() is None or end.utcoffset() is None:
        raise ValueError("Invalid settlement capture range")
    if not timedelta(0) < end - start <= timedelta(days=MAX_CAPTURE_DAYS) or end > now:
        raise ValueError("Invalid settlement capture range")
    return start, end


class SettlementCaptureError(ValueError):
    """Recorder or the configured settlement sources could not provide evidence."""


class SettlementBridge:
    """Transfer requested AC energy meters, with explicit reconstruction quality and no SoC dependency."""

    def __init__(self, hass):
        """Keep retry bookkeeping local. Financial arithmetic and persistence belong to the app."""
        self.hass, self.retry_after = hass, {}

    def _claim_request(self, request, now):
        """Reserve a bounded retry slot before validating or reading this version."""
        self.retry_after = {
            version: deadline for version, deadline in self.retry_after.items() if now < deadline
        }
        if request["version"] in self.retry_after:
            return False
        if len(self.retry_after) >= MAX_CAPTURE_REQUEST_BACKOFFS:
            self.retry_after.pop(next(iter(self.retry_after)))
        self.retry_after[request["version"]] = now + timedelta(minutes=RETRY_MINUTES)
        return True

    async def capture(self, request):
        """Read at most a day, labeling hourly interpolation when five-minute sums are absent.

        Return None during retry backoff. Missing sources or failed Recorder reads
        raise SettlementCaptureError and retain their existing retry reservation.
        """
        now = dt_util.utcnow()
        if not self._claim_request(request, now):
            return None
        if "battery_inventory" in request:
            return await self._read_inventory(request, now)
        start, end = _capture_range(request, now)
        manager = await async_get_manager(self.hass)
        imports, exports = _grid_meters(manager.data)
        bindings = request["bindings"]
        if "imports" in bindings and "exports" in bindings:
            imports, exports = bindings["imports"], bindings["exports"]
        entities = _settlement_entities(bindings, imports, exports, start)
        if entities is None or "recorder" not in self.hass.config.components:
            raise SettlementCaptureError("Settlement source or Recorder is unavailable")

        def read():
            """Read and build the bounded report inside Recorder's owned executor."""
            report = {
                "request_version": request["version"],
                "imports": imports,
                "exports": exports,
                "frames": [],
                "scanned_until": end.isoformat(),
            }
            if meters := request.get("battery_timing"):
                report["battery_timing"] = read_battery_timing(self.hass, meters, (start, end))
                return report
            return _read_settlement(self.hass, entities, (start, end), report)

        try:
            return await asyncio.wait_for(
                get_instance(self.hass).async_add_executor_job(read), CAPTURE_TIMEOUT_SECONDS
            )
        except Exception as error:
            raise SettlementCaptureError("Settlement history could not be read") from error

    async def _read_inventory(self, request, now):
        """Keep optional boundary reads in the Recorder executor and outside cash capture."""
        details = request["battery_inventory"]
        if not details["batteries"] and not any(
            entity for pair in (details.get("energy_meters") or {}).values() for entity in pair
        ):
            report = {"request_version": request["version"], "battery_inventory": {}}
            if "energy_meters" in details:
                report["battery_energy"] = {}
            return report
        if "recorder" not in self.hass.config.components:
            raise SettlementCaptureError("Battery inventory Recorder is unavailable")
        try:
            return await asyncio.wait_for(
                get_instance(self.hass).async_add_executor_job(
                    _read_battery_activity, self.hass, request, now
                ),
                CAPTURE_TIMEOUT_SECONDS,
            )
        except Exception as error:
            raise SettlementCaptureError("Battery inventory history could not be read") from error
