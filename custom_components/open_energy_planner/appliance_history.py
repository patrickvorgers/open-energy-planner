"""Transport bounded Energy-owned Recorder statistics without cycle or planning decisions."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import isfinite

from aiohttp import ClientError
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import get_metadata, statistics_during_period
from homeassistant.util import dt as dt_util

from .client import AuthenticationError, InstallationMismatchError, ReleaseMismatchError

HISTORY_DAYS = 7
SAMPLE_MINUTES = 5
SAMPLE_SECONDS = SAMPLE_MINUTES * 60
REFRESH_SECONDS = 300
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


async def capture(hass, entity, power_entity, now):
    """Return paired fine statistics in kWh/W, keeping missing readings explicitly null."""
    end = now.replace(minute=now.minute // SAMPLE_MINUTES * SAMPLE_MINUTES, second=0, microsecond=0)
    start = end - timedelta(days=HISTORY_DAYS)
    return await capture_range(hass, entity, power_entity, start, end, "5minute")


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


async def capture_range(
    hass, entity, power_entity, start, end, period, *, timeout_seconds=HISTORY_TIMEOUT_SECONDS
):
    """Read one bounded range through Recorder, keeping missing and signed-power faults unknown."""
    if "recorder" not in hass.config.components:
        return []
    # Daily discovery retains the Recorder bucket that starts before its target.
    sample_seconds = {"5minute": SAMPLE_SECONDS, "hour": HOUR_SECONDS, "day": 0}[period]

    def read():
        """Query Recorder's public statistics API with its own unit conversion."""
        metadata = get_metadata(hass, statistic_ids={entity, power_entity})
        if not _paired_metadata(metadata, entity, power_entity):
            return []
        history = statistics_during_period(
            hass,
            start,
            end,
            {entity, power_entity},
            period,
            {"energy": "kWh", "power": "W"},
            {"mean", "sum"},
        )
        return _paired_rows(
            history.get(entity, []),
            history.get(power_entity, []),
            end.timestamp(),
            sample_seconds,
        )

    return await asyncio.wait_for(get_instance(hass).async_add_executor_job(read), timeout_seconds)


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
            _LOGGER.warning(
                "Appliance history refresh failed. Retained profiles remain available. Retrying in one minute"
            )
    coordinator.appliance_history_task = coordinator.hass.async_create_background_task(
        process(coordinator), "OEP appliance history learning"
    )


async def process(coordinator):
    """Refresh recent evidence first, then one bounded batch per source and resolution fairly."""
    if coordinator.closed:
        return
    now = dt_util.utcnow()
    consumers = await coordinator.client.request("GET", "/v1/consumers?view=settings")
    state = await coordinator.client.request("GET", "/v1/appliances")
    for key, device in _due_sources(coordinator, consumers, state, now):
        await _refresh_source(coordinator, key, device, now)


def _due_sources(coordinator, consumers, state, now):
    """Evaluate each selected meter's eligibility after the preceding meter's refresh."""
    devices = {row["entity_id"]: row for row in state["devices"]}
    for entity, power in _selected_source_pairs(consumers):
        if coordinator.closed:
            return
        key = (entity, power)
        attempts = coordinator.appliance_history_attempts
        deadline = attempts.get(key)
        if deadline is not None and now < deadline:
            continue
        device = devices.get(entity, {})
        if device and device.get("power_entity") != power:
            continue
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
    """Refresh an eligible source, retaining its retry deadline if the scan fails."""
    entity, power = key
    attempts = coordinator.appliance_history_attempts
    states = (coordinator.hass.states.get(entity), coordinator.hass.states.get(power))
    synthetic = any(
        item is not None and item.attributes.get("synthetic") is True for item in states
    )
    attempts[key] = now + timedelta(seconds=RETRY_SECONDS)
    try:
        await _refresh_recent_statistics(coordinator, key, synthetic, now)
        await _refresh_raw_states(coordinator, key, synthetic, now)
        pending = await historical(coordinator, device, entity, power, synthetic, now)
        attempts[key] = now + timedelta(seconds=RETRY_SECONDS if pending else REFRESH_SECONDS)
    except (AuthenticationError, InstallationMismatchError, ReleaseMismatchError):
        raise
    except (ClientError, OSError, ValueError, RuntimeError):
        await _report_scan_failure(coordinator, entity, power)


async def _refresh_recent_statistics(coordinator, key, synthetic, now):
    """Refresh available recent hourly and fine Recorder statistics independently."""
    attempts = coordinator.appliance_history_attempts
    entity, power = key
    # Recent hourly evidence is useful before years of older batches finish.
    hourly_end = now.replace(minute=0, second=0, microsecond=0)
    fine_end = now.replace(
        minute=now.minute // SAMPLE_MINUTES * SAMPLE_MINUTES, second=0, microsecond=0
    )
    for period, start, end in (
        ("hour", hourly_end - timedelta(days=HISTORY_DAYS), hourly_end),
        ("5minute", fine_end - timedelta(days=HISTORY_DAYS), fine_end),
    ):
        recent_key = (*key, period)
        if recent_key in attempts and now < attempts[recent_key]:
            continue
        try:
            rows = await capture_range(coordinator.hass, entity, power, start, end, period)
            await coordinator.client.request(
                "POST",
                "/v1/appliances/history",
                {
                    "entity_id": entity,
                    "power_entity": power,
                    "rows": rows,
                    "synthetic": synthetic,
                    "resolution": period,
                },
            )
            attempts[recent_key] = now + timedelta(seconds=REFRESH_SECONDS)
        except (AuthenticationError, InstallationMismatchError, ReleaseMismatchError):
            raise
        except (ClientError, OSError, ValueError, RuntimeError):
            _LOGGER.debug(
                "Recent %s appliance history unavailable for %s. Retaining accepted evidence and continuing historical scan",
                period,
                entity,
            )


async def _refresh_raw_states(coordinator, key, synthetic, now):
    """Attempt one due raw-state refresh without blocking paired history on transient errors."""
    attempts = coordinator.appliance_history_attempts
    entity, power = key
    raw_key = (*key, "raw_states")
    if raw_key not in attempts or now >= attempts[raw_key]:
        from .appliance_raw_history import capture as capture_raw

        attempts[raw_key] = now + timedelta(seconds=REFRESH_SECONDS)
        try:
            raw = await capture_raw(coordinator, entity, power, synthetic)
            if raw is not None and not coordinator.closed:
                await coordinator.client.request("POST", "/v1/appliances/raw_history", raw)
        except (AuthenticationError, InstallationMismatchError, ReleaseMismatchError):
            raise
        except (ClientError, OSError, ValueError, RuntimeError):
            _LOGGER.debug(
                "Raw appliance state history unavailable for %s. Retaining statistics and continuing historical scan",
                entity,
            )


async def _report_scan_failure(coordinator, entity, power):
    """Best-effort report of a failed scan while keeping authentication failures visible."""
    _LOGGER.warning(
        "Appliance history import failed for %s. Retained profiles remain available. Check its Energy sensor pair. Retrying in one minute",
        entity,
    )
    try:
        await coordinator.client.request(
            "POST",
            "/v1/appliances/history_scan",
            {
                "entity_id": entity,
                "power_entity": power,
                "phase": "failed",
                "start": None,
                "end": None,
            },
        )
    except (AuthenticationError, InstallationMismatchError, ReleaseMismatchError):
        raise
    except (ClientError, OSError, ValueError, RuntimeError):
        _LOGGER.debug("Unable to report appliance history failure for %s", entity)


async def historical(coordinator, device, entity, power, synthetic, now):
    """Discover paired coverage and scan hourly forward and fine backward without assuming retention."""
    client, hass = coordinator.client, coordinator.hass
    progress = device.get("history_import") or {}
    available_end = now.replace(minute=0, second=0, microsecond=0)
    target = available_end - timedelta(hours=HOURLY_COMPILATION_DELAY_HOURS)

    async def status(phase, start=None, end=None, *, resolution="hour"):
        """Report source-bound checkpoints through the authenticated appliance API."""
        return await client.request(
            "POST",
            "/v1/appliances/history_scan",
            {
                "entity_id": entity,
                "power_entity": power,
                "phase": phase,
                "start": start,
                "end": end,
                "resolution": resolution,
            },
        )

    first = progress.get("start")
    if not first:
        await status("discovering")
        first = await _first_paired_hour(hass, entity, power, target)
        if first is None:
            await status("unavailable")
            return False
    source = HistorySource((entity, power), synthetic, available_end)
    pending_work = False
    for scan in HISTORY_SCAN_PASSES:
        if coordinator.closed:
            return pending_work
        response = await status("processing", first, target.isoformat(), resolution=scan.resolution)
        pending = _device_pending_request(response, entity, scan)
        if not pending:
            continue
        start, end = (datetime.fromisoformat(pending[name]) for name in ("read_start", "read_end"))
        window = RecorderWindow(start, min(end, source.available_end), scan.resolution)
        try:
            response = await _send_history_batch(coordinator, source, scan, pending, window)
            pending_work |= bool(_device_pending_request(response, entity, scan))
        except (AuthenticationError, InstallationMismatchError, ReleaseMismatchError):
            raise
        except (ClientError, OSError, ValueError, RuntimeError):
            await status("failed", resolution=scan.resolution)
            pending_work = True
    return pending_work


def _device_pending_request(response, entity, scan):
    """Use only the current Energy source's server-owned scan request."""
    device = next(
        (row for row in response["appliances"]["devices"] if row["entity_id"] == entity), {}
    )
    return device.get(scan.request_field)


async def _send_history_batch(coordinator, source, scan, pending, window):
    """Read the exact app-issued window and return the app's complete checkpoint response."""
    entity, power = source.pair
    rows = await capture_range(
        coordinator.hass, entity, power, window.start, window.end, window.period
    )
    return await coordinator.client.request(
        "POST",
        "/v1/appliances/" + scan.operation,
        {
            "entity_id": entity,
            "power_entity": power,
            "rows": rows,
            "synthetic": source.synthetic,
            **pending,
        },
    )


async def _first_paired_hour(hass, entity, power, target):
    """Find the first paired Recorder coverage hour strictly before the scan target."""
    available = await capture_range(
        hass,
        entity,
        power,
        HISTORY_EPOCH,
        target,
        "day",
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
