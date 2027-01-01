"""Transport bounded Energy-owned Recorder statistics without cycle or planning decisions."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import isfinite
from uuid import uuid4

from aiohttp import ClientError
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import get_metadata, statistics_during_period
from homeassistant.util import dt as dt_util

from .appliance_raw_history import recorder_result
from .client import AuthenticationError, InstallationMismatchError, ReleaseMismatchError

HISTORY_DAYS = 7
SAMPLE_MINUTES = 5
SAMPLE_SECONDS = SAMPLE_MINUTES * 60
DAILY_INTERVAL = timedelta(days=1)
DAILY_READ_OVERLAP = timedelta(hours=26)
FAILED_LEARNING_RETRY = timedelta(hours=6)
RETRY_SECONDS = 60
HISTORY_TIMEOUT_SECONDS = 20
HISTORY_DISCOVERY_TIMEOUT_SECONDS = 60
HISTORY_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
HOUR_SECONDS = 3600
HOURLY_COMPILATION_DELAY_HOURS = 1
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class RecorderWindow:
    """Hold the requested UTC bounds and Recorder resolution for one history query."""

    start: datetime
    end: datetime
    period: str


@dataclass(frozen=True)
class HistorySource:
    """Bind the Energy source pair and provenance to the completed Recorder boundary."""

    pair: tuple[str, str]
    synthetic: bool
    available_end: datetime


@dataclass(frozen=True)
class ScanPass:
    """Describe the two independent scan progress and upload contracts."""

    resolution: str
    request_field: str
    operation: str


HISTORY_SCAN_PASSES = (
    ScanPass("hour", "history_request", "hourly_history"),
    ScanPass("5minute", "fine_history_request", "fine_history"),
)
SCAN_PROGRESS = {"hour": "history_import", "5minute": "fine_import"}


async def capture(hass, entity, power_entity, now):
    """Return paired fine statistics in kWh/W, keeping missing readings explicitly null."""
    end = now.replace(minute=now.minute // SAMPLE_MINUTES * SAMPLE_MINUTES, second=0, microsecond=0)
    start = end - timedelta(days=HISTORY_DAYS)
    return await capture_range(hass, (entity, power_entity), RecorderWindow(start, end, "5minute"))


def _paired_metadata(metadata, entity, power_entity):
    """Require cumulative energy and convertible units on both Recorder statistics."""
    return (
        entity in metadata
        and power_entity in metadata
        and metadata[entity][1]["has_sum"]
        and metadata[entity][1]["unit_of_measurement"] in ("Wh", "kWh", "MWh")
        and metadata[power_entity][1]["unit_of_measurement"] in ("W", "kW")
    )


def _finite_statistics(rows, field, *, signed):
    """Preserve Recorder gaps and reject nonfinite or invalidly signed statistics."""
    values = {}
    for row in rows:
        value = _statistic_value(row.get(field), signed)
        values[row["start"]] = value
    return values


def _statistic_value(value, signed):
    """Keep only an available finite value at its supported measurement boundary."""
    if value is None or not isfinite(value):
        return None
    if not signed and value < 0:
        return None
    return value


def _paired_rows(energy_rows, power_rows, end, sample_seconds):
    """Join original timestamps and drop every unfinished sample."""
    energy = _finite_statistics(energy_rows, "sum", signed=True)
    power = _finite_statistics(power_rows, "mean", signed=False)
    return [
        {
            "at": dt_util.utc_from_timestamp(stamp).isoformat(),
            "power_w": power.get(stamp),
            "kwh": energy.get(stamp),
        }
        for stamp in sorted(energy.keys() | power.keys())
        if stamp < end and stamp + sample_seconds <= end
    ]


async def capture_range(hass, pair, window, *, timeout_seconds=HISTORY_TIMEOUT_SECONDS):
    """Read one bounded range through Recorder, keeping missing and signed-power faults unknown."""
    if "recorder" not in hass.config.components:
        return []
    entity, power_entity = pair
    # Daily discovery retains the Recorder bucket that starts before its target.
    sample_seconds = {"5minute": SAMPLE_SECONDS, "hour": HOUR_SECONDS, "day": 0}[window.period]

    def read():
        """Query Recorder's public statistics API with its own unit conversion."""
        metadata = get_metadata(hass, statistic_ids={entity, power_entity})
        if not _paired_metadata(metadata, entity, power_entity):
            return []
        history = statistics_during_period(
            hass,
            window.start,
            window.end,
            {entity, power_entity},
            window.period,
            {"energy": "kWh", "power": "W"},
            {"mean", "sum"},
        )
        return _paired_rows(
            history.get(entity, []),
            history.get(power_entity, []),
            window.end.timestamp(),
            sample_seconds,
        )

    return await recorder_result(
        asyncio.wait_for(get_instance(hass).async_add_executor_job(read), timeout_seconds)
    )


async def synchronize(coordinator, _now=None):
    """Run independently of command synchronization and drain the previous bounded reader."""
    previous = coordinator.appliance_history_task
    if coordinator.closed or (previous and not previous.done()):
        return
    coordinator.appliance_history_task = None
    if previous and not previous.cancelled():
        try:
            previous.result()
        except (AuthenticationError, InstallationMismatchError, ReleaseMismatchError):
            raise
        except (ClientError, OSError, ValueError, RuntimeError):
            _LOGGER.warning("Appliance history refresh failed. Retained profiles remain available.")
    coordinator.appliance_history_task = coordinator.hass.async_create_background_task(
        process(coordinator), "OEP appliance history learning"
    )


async def process(coordinator):
    """Run one sequential learning round and report its per-source outcomes."""
    if coordinator.closed:
        return
    now = dt_util.utcnow()
    if not await _send_learning_summary(coordinator):
        return
    consumers = await coordinator.client.request("GET", "/v1/consumers?view=settings")
    state = await coordinator.client.request("GET", "/v1/appliances")
    if state.get("background_paused"):
        return
    due = _due_sources(coordinator, consumers, state, now)
    results = {}
    try:
        await _learn_due_sources(coordinator, due, now, results)
    finally:
        if results and not coordinator.closed:
            coordinator.pending_appliance_learning = {"id": uuid4().hex, "results": results}
    await _send_learning_summary(coordinator)


async def _send_learning_summary(coordinator):
    """Keep the original report until the app acknowledges its stable activity identity."""
    pending = getattr(coordinator, "pending_appliance_learning", None)
    if pending is None:
        return True
    try:
        await coordinator.client.request("POST", "/v1/appliances/learning_round", pending)
    except (AuthenticationError, InstallationMismatchError, ReleaseMismatchError):
        raise
    except (ClientError, OSError, ValueError, RuntimeError):
        return False
    coordinator.pending_appliance_learning = None
    return True


async def _learn_due_sources(coordinator, due, now, results):
    """Allow other work between durable per-device history writes."""
    for index, (key, device) in enumerate(due):
        if index:
            current = await coordinator.client.request("GET", "/v1/appliances")
            if coordinator.closed or current.get("background_paused"):
                break
        results[key[0]] = await _refresh_source(coordinator, key, device, now)


def _due_sources(coordinator, consumers, state, now):
    """Evaluate each selected meter's eligibility after the preceding meter's refresh."""
    devices = {row["entity_id"]: row for row in state["devices"]}
    for entity, power in _selected_source_pairs(consumers):
        if coordinator.closed:
            return
        key = (entity, power)
        attempts = coordinator.appliance_history_attempts
        if now < attempts.get(key, now):
            continue
        device = devices.get(entity, {})
        if device and device.get("power_entity") != power:
            continue
        if _daily_windows(device, now) or _historical_failed(device):
            yield key, device


def _selected_source_pairs(consumers):
    """Yield only Energy sensor pairs eligible for general appliance learning."""
    specialized = set(consumers.get("charging_meters", [])) | set(
        consumers.get("thermal_meters", [])
    )
    options = {row["entity_id"]: row for row in consumers.get("options", [])}
    for selected in consumers.get("selected", []):
        entity = selected["entity_id"]
        if entity in specialized or selected.get("weather_sensitive"):
            continue
        if power := options.get(entity, {}).get("power_entity"):
            yield entity, power


async def _refresh_source(coordinator, key, device, now):
    """Advance the daily read and one resumable historical batch per resolution."""
    entity, power = key
    states = (coordinator.hass.states.get(entity), coordinator.hass.states.get(power))
    synthetic = any(
        item is not None and item.attributes.get("synthetic") is True for item in states
    )
    results = []
    for window in _daily_windows(device, now):
        results.append(
            await _learning_step(_refresh_statistics(coordinator, key, synthetic, window))
        )
    source = HistorySource(key, synthetic, _hourly_end(now))
    results.append(await _learning_step(historical(coordinator, device, source, daily=True)))
    completed = None not in results
    coordinator.appliance_history_attempts[key] = now + (
        DAILY_INTERVAL if completed else FAILED_LEARNING_RETRY
    )
    if not completed:
        _LOGGER.warning(
            "Appliance history import failed for %s. Retained profiles remain available.", entity
        )
        return "failed"
    return "completed" if any(results) else "skipped"


def _historical_failed(device):
    """Keep durable backfill failures eligible when the recent checkpoints are current."""
    return any(
        device.get(field, {}).get("phase") == "failed"
        for field in ("history_import", "fine_import")
    )


async def _learning_step(operation):
    """Continue other reads after one transient Recorder or app write failure."""
    try:
        return bool(await operation)
    except (AuthenticationError, InstallationMismatchError, ReleaseMismatchError):
        raise
    except (ClientError, OSError, ValueError, RuntimeError):
        return None


def _daily_windows(device, now):
    """Derive due windows from durable per-resolution coverage including a cycle-length overlap."""
    progress = device.get("daily_learning", {})
    windows = []
    for period, step in (("hour", HOUR_SECONDS), ("5minute", SAMPLE_SECONDS)):
        end = datetime.fromtimestamp(int(now.timestamp()) // step * step, UTC)
        previous = progress.get(str(step))
        last = datetime.fromisoformat(previous) if previous else None
        if last is not None and end - last < DAILY_INTERVAL:
            continue
        earliest = end - timedelta(days=HISTORY_DAYS)
        start = earliest if last is None else max(earliest, last - DAILY_READ_OVERLAP)
        windows.append(RecorderWindow(start, end, period))
    return windows


async def _refresh_statistics(coordinator, key, synthetic, window):
    """Store the completed query and its cycle evidence under the selected sensor pair."""
    rows = await capture_range(coordinator.hass, key, window)
    response = await coordinator.client.request(
        "POST",
        "/v1/appliances/history",
        {
            "entity_id": key[0],
            "power_entity": key[1],
            "rows": rows,
            "synthetic": synthetic,
            "resolution": window.period,
            "daily_until": window.end.isoformat(),
        },
    )
    return bool(response.get("result"))


def _hourly_end(now):
    """Align the Recorder ceiling to the last completed hour."""
    return now.replace(minute=0, second=0, microsecond=0)


async def historical(coordinator, device, source, *, daily=False):
    """Discover paired coverage and scan hourly forward and fine backward without assuming retention."""
    progress = device.get("history_import") or {}
    target = source.available_end - timedelta(hours=HOURLY_COMPILATION_DELAY_HOURS)
    first = progress.get("start") or await _discover_scan_start(coordinator, source, target)
    if not first:
        return False
    pending_work, usable, failed = False, False, False
    for scan in HISTORY_SCAN_PASSES:
        if coordinator.closed:
            break
        pending, evidence, scan_failed = await _historical_pass(
            coordinator, source, scan, (first, target.isoformat()), daily=daily
        )
        pending_work |= pending
        usable |= evidence
        failed |= scan_failed
    if not daily:
        return pending_work
    if failed:
        raise RuntimeError("Appliance historical batch failed")
    return usable


async def _discover_scan_start(coordinator, source, target):
    """Find the initial paired coverage and publish only verified discovery outcomes."""
    await _report_history_scan(coordinator.client, source.pair, "discovering")
    try:
        first = await _first_paired_hour(coordinator.hass, *source.pair, target)
    except (OSError, ValueError, RuntimeError):
        await _report_history_scan(coordinator.client, source.pair, "failed")
        raise
    if first is None:
        await _report_history_scan(coordinator.client, source.pair, "unavailable")
    return first


async def _historical_pass(coordinator, source, scan, bounds, *, daily):
    """Keep transient failures local to one Recorder resolution."""
    start, end = bounds
    try:
        response = await _report_history_scan(
            coordinator.client,
            source.pair,
            "processing",
            start=start,
            end=end,
            resolution=scan.resolution,
        )
        return await _scan_batches(coordinator, source, scan, response, daily=daily)
    except (AuthenticationError, InstallationMismatchError, ReleaseMismatchError):
        raise
    except (ClientError, OSError, ValueError, RuntimeError):
        if not daily:
            raise
        return True, False, True


async def _report_history_scan(client, pair, phase, **progress):
    """Report one source-bound checkpoint through the authenticated appliance API."""
    entity, power = pair
    return await client.request(
        "POST",
        "/v1/appliances/history_scan",
        {
            "entity_id": entity,
            "power_entity": power,
            "phase": phase,
            "start": None,
            "end": None,
            "resolution": "hour",
            **progress,
        },
    )


async def _scan_batches(coordinator, source, scan, response, *, daily):
    """Reserve a second fine batch so forward catch-up cannot starve the older cursor."""
    usable = False
    pending = _device_pending_request(response, source.pair[0], scan)
    for _ in range(2 if daily and scan.resolution == "5minute" else 1):
        if not pending or coordinator.closed:
            break
        response = await _scan_pending_range(coordinator, source, scan, pending, daily=daily)
        if response is None:
            return True, usable, True
        device = _response_device(response, source.pair[0])
        batch = device.get(SCAN_PROGRESS[scan.resolution], {}).get("last_batch", {})
        usable |= batch.get("usable_intervals", 0) > 0
        pending = device.get(scan.request_field)
    return bool(pending), usable, False


async def _scan_pending_range(coordinator, source, scan, pending, *, daily):
    """Submit one valid pending range and mark a transient Recorder or upload failure."""
    entity, power = source.pair
    start, end = (datetime.fromisoformat(pending[name]) for name in ("read_start", "read_end"))
    window = RecorderWindow(start, min(end, source.available_end), scan.resolution)
    try:
        rows = await capture_range(coordinator.hass, source.pair, window)
        return await coordinator.client.request(
            "POST",
            "/v1/appliances/" + scan.operation,
            {
                "entity_id": entity,
                "power_entity": power,
                "rows": rows,
                "synthetic": source.synthetic,
                **({"daily": True} if daily else {}),
                **pending,
            },
        )
    except (AuthenticationError, InstallationMismatchError, ReleaseMismatchError):
        raise
    except (ClientError, OSError, ValueError, RuntimeError):
        await _report_history_scan(
            coordinator.client, source.pair, "failed", resolution=scan.resolution
        )
        return None


def _device_pending_request(response, entity, scan):
    """Use only the current Energy source's server-owned scan request."""
    return _response_device(response, entity).get(scan.request_field)


def _response_device(response, entity):
    """Look up the source's newly committed scan checkpoint in the app response."""
    return next(
        (row for row in response["appliances"]["devices"] if row["entity_id"] == entity), {}
    )


async def _first_paired_hour(hass, entity, power, target):
    """Find the first paired Recorder coverage hour strictly before the scan target."""
    available = await capture_range(
        hass,
        (entity, power),
        RecorderWindow(HISTORY_EPOCH, target, "day"),
        timeout_seconds=HISTORY_DISCOVERY_TIMEOUT_SECONDS,
    )
    paired = [row for row in available if row["power_w"] is not None and row["kwh"] is not None]
    if not paired:
        return None
    earliest = datetime.fromisoformat(paired[0]["at"])
    first = datetime.fromtimestamp(
        int(earliest.timestamp()) // HOUR_SECONDS * HOUR_SECONDS, UTC
    ).isoformat()
    if datetime.fromisoformat(first) >= target:
        return None
    return first
