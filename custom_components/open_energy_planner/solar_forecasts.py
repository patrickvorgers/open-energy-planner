"""Forward cached HA forecasts without provider requests or fabricated issue times."""

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from itertools import pairwise

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .solar_adapters import CONFIGURATION_ADAPTERS, _quantity

MAX_FORECAST_DAYS = 8
MAX_FORECAST_HOURS = MAX_FORECAST_DAYS * 24
MAX_FORECAST_STEPS = MAX_FORECAST_HOURS * 8
MAX_FORECAST_ENERGY_WH = 10000000
SECONDS_PER_HOUR = 3600
WATT_HOURS_PER_KWH = 1000
MAX_NATIVE_INTERVAL = timedelta(hours=1)


def _night_steps(start, end):
    """Split explicit outside-daylight zero production into bounded elapsed-time intervals."""
    steps = []
    cursor = dt_util.as_utc(start)
    end = dt_util.as_utc(end)
    while cursor < end:
        right = min(cursor + MAX_NATIVE_INTERVAL, end)
        steps.append(
            {
                "start": cursor.isoformat(),
                "duration_h": (right - cursor).total_seconds() / SECONDS_PER_HOUR,
                "kwh": 0,
            }
        )
        cursor = right
    return steps


async def forecast_solar_prediction(hass, entry):
    """Normalize cached native end-labelled Wh without the Core service's time-label ambiguity.

    The library retains raw period energy at its end timestamp. Its official
    cumulative fixture proves 465 minus 89 equals 376 Wh ending at 08:00.
    Read the coordinator's original library data within this provider adapter.
    A later Core service fix cannot silently change these interval semantics.
    """
    estimate = entry.runtime_data.data
    values = {
        instant.isoformat(): energy
        for instant, energy in estimate.wh_period.items()
        if instant in estimate.watts
    }
    if not 1 <= len(values) <= MAX_FORECAST_STEPS:
        raise ValueError("Invalid HA solar forecast")
    zone = await dt_util.async_get_time_zone(estimate.timezone)
    if zone is None:
        raise ValueError("Solar provider timezone unavailable")
    periods, days = _cached_periods(estimate, values, zone)
    steps = _daylight_steps(periods, zone)
    steps.extend(_night_coverage(days, estimate.wh_days, zone))
    if not 1 <= len(steps) <= MAX_FORECAST_STEPS:
        raise ValueError("Solar forecast has no bounded usable intervals")
    return sorted(steps, key=lambda row: row["start"])


def _cached_periods(estimate, values, zone):
    """Validate period boundaries and associate complete-day evidence in the provider's timezone."""
    days = {}
    periods = []
    for timestamp, value in values.items():
        instant = dt_util.parse_datetime(timestamp)
        if instant is None or instant.tzinfo is None:
            raise ValueError("Invalid solar forecast time")
        instant = dt_util.as_utc(instant)
        energy = _quantity(value, 0, MAX_FORECAST_ENERGY_WH)
        periods.append((instant, energy))
        days.setdefault(instant.astimezone(zone).date(), []).append(
            (instant, energy, estimate.watts.get(instant))
        )
    if len(days) > MAX_FORECAST_DAYS:
        raise ValueError("Solar forecast exceeds bounded day count")
    periods.sort()
    return periods, days


def _daylight_steps(periods, zone):
    """Convert adjacent end-labelled observations to bounded energy intervals."""
    steps = []
    for (before, _), (after, energy) in pairwise(periods):
        duration_h = (after - before).total_seconds() / SECONDS_PER_HOUR
        if not timedelta() < after - before <= MAX_NATIVE_INTERVAL:
            continue
        if energy == 0 and before.astimezone(zone).date() != after.astimezone(zone).date():
            continue
        steps.append(
            {
                "start": before.isoformat(),
                "duration_h": duration_h,
                "kwh": energy / WATT_HOURS_PER_KWH,
            }
        )
    return steps


def _provider_day_total(day, daily_totals, zone):
    """Match date-only and timestamped totals in the provider's local calendar."""
    for timestamp, total in daily_totals.items():
        local = timestamp.astimezone(zone) if timestamp.tzinfo is not None else timestamp
        if local.date() == day:
            return total
    return None


def _complete_night_day(points, day_total):
    """Require complete daylight before the two zero endpoints can prove night."""
    return (
        len(points) >= 3
        and points[0][1:] == (0, 0)
        and points[-1][2] == 0
        and day_total is not None
        and sum(energy for _, energy, _ in points) == day_total
    )


def _night_coverage(days, daily_totals, zone):
    """Confirm explicit night coverage from a complete local provider day."""
    steps = []
    for day, points in days.items():
        points.sort()
        if not _complete_night_day(points, _provider_day_total(day, daily_totals, zone)):
            continue
        midnight = datetime.combine(day, time(), zone)
        finish = datetime.combine(day + timedelta(days=1), time(), zone)
        steps.extend(_night_steps(midnight, points[0][0]))
        steps.extend(_night_steps(points[-1][0], finish))
    return steps


FORECAST_ADAPTERS = {"forecast_solar": forecast_solar_prediction}


def _configuration_revision(entry):
    """Identify HA entry/subentry changes without reading or hashing provider credentials."""
    return hashlib.sha256(f"{entry.entry_id}:{entry.modified_at.isoformat()}".encode()).hexdigest()


@dataclass
class _ProviderWatch:
    """Own one coordinator generation, credential-free configuration identity and refresh listener."""

    coordinator: object
    configuration_revision: str
    cancel: Callable[[], None] | None = None
    refreshed_at: datetime | None = None


class SolarForecastBridge:
    """Track real coordinator refreshes separately from OEP observing an existing HA cache."""

    def __init__(self, hass):
        """Own entry-local listeners. Provider issuance is unknown and never inferred from polling."""
        self.hass = hass
        self.watches = {}
        self.generation = 0

    def close(self):
        """Release listeners on unload and discard coordinator-specific freshness."""
        for watch in self.watches.values():
            if watch.cancel:
                watch.cancel()
        self.watches.clear()

    def _reuse_watch(self, identity, coordinator, revision):
        """Keep same-generation freshness only until the provider configuration changes."""
        previous = self.watches.get(identity)
        if previous is None:
            return None
        same_coordinator = previous.coordinator is coordinator
        if same_coordinator and previous.configuration_revision == revision:
            return previous
        if previous.cancel:
            previous.cancel()
        if same_coordinator:
            previous.cancel = None
            previous.refreshed_at = None
            raise ValueError("Solar provider configuration awaits coordinator reload")
        return None

    def watch(self, entry):
        """Only an observed successful provider refresh establishes provider freshness."""
        coordinator = getattr(entry, "runtime_data", None)
        if coordinator is None or not hasattr(coordinator, "async_add_listener"):
            raise ValueError("Solar provider unavailable")
        identity = entry.entry_id
        revision = _configuration_revision(entry)
        previous = self._reuse_watch(identity, coordinator, revision)
        if previous is not None:
            return previous
        watch = _ProviderWatch(coordinator, revision)
        self.watches[identity] = watch

        def updated():
            """Retain a successful HA refresh time, never relabel it as provider issuance."""
            self.generation += 1
            if coordinator.last_update_success and _configuration_revision(entry) == revision:
                watch.refreshed_at = dt_util.utcnow()

        watch.cancel = coordinator.async_add_listener(updated)
        return watch

    async def capture(self, suggestions, now):
        """Return complete selected groups with original adapter identities and missing-data gaps."""
        groups = []
        selected = {
            provider["entry_id"]
            for suggestion in suggestions
            if suggestion["issue"] is None
            for provider in suggestion["providers"]
        }
        for suggestion in suggestions:
            if suggestion["issue"] is not None:
                continue
            providers = []
            for provider in suggestion["providers"]:
                forecast = await self._capture_provider(provider, now)
                if forecast is None:
                    break
                providers.append(forecast)
            else:
                groups.append({"entity_id": suggestion["entity_id"], "providers": providers})
        for identity in set(self.watches) - selected:
            watch = self.watches.pop(identity)
            if watch.cancel:
                watch.cancel()
        return {"observed_at": dt_util.utcnow().isoformat(), "groups": groups}

    async def _capture_provider(self, provider, now):
        """Return one bounded forecast with the accepted provider identity and observed refresh."""
        entry = self.hass.config_entries.async_get_entry(provider["entry_id"])
        adapter = FORECAST_ADAPTERS.get(entry.domain) if entry else None
        if adapter is None:
            return None
        read = await self._read_provider(entry, adapter, provider)
        if read is None:
            return None
        watch, steps = read
        if any(
            not now - timedelta(days=1)
            <= dt_util.parse_datetime(row["start"])
            <= now + timedelta(hours=MAX_FORECAST_HOURS)
            for row in steps
        ):
            return None
        refreshed = watch.refreshed_at
        return {
            "adapter": provider["adapter"],
            "entry_id": entry.entry_id,
            "configuration": provider,
            "configuration_revision": watch.configuration_revision,
            "steps": steps,
            "provider_issued_at": None,
            "provider_refreshed_at": refreshed.isoformat() if refreshed else None,
        }

    async def _read_provider(self, entry, adapter, provider):
        """Accept cached forecast steps only if the watched provider stays the same across capture."""
        try:
            watch = self.watch(entry)
            if not entry.runtime_data.last_update_success:
                return None
            configuration_adapter = CONFIGURATION_ADAPTERS.get(entry.domain)
            if configuration_adapter is None or configuration_adapter(entry) != provider:
                return None
            original = entry.runtime_data.data
            steps = await adapter(self.hass, entry)
            if (
                entry.runtime_data.data is not original
                or configuration_adapter(entry) != provider
                or _configuration_revision(entry) != watch.configuration_revision
            ):
                return None
        except (HomeAssistantError, ValueError, TypeError, KeyError, AttributeError):
            # One unavailable provider must not prevent independent meters from transferring.
            return None
        return watch, steps
