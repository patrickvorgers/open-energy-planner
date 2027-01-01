"""Forward cached HA forecasts without provider requests or fabricated issue times."""

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from itertools import pairwise

from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .solar_adapters import (
    CONFIGURATION_ADAPTERS,
    OPEN_METEO_DOMAIN,
    SOLCAST_DOMAIN,
    _array_values,
    _open_meteo_limits,
    _quantity,
    _solcast_sites,
    solcast_coordinator,
)

MAX_FORECAST_DAYS = 8
MAX_FORECAST_HOURS = MAX_FORECAST_DAYS * 24
MAX_FORECAST_STEPS = MAX_FORECAST_HOURS * 8
MAX_FORECAST_ENERGY_WH = 10000000
SECONDS_PER_HOUR = 3600
WATT_HOURS_PER_KWH = 1000
MAX_NATIVE_INTERVAL = timedelta(hours=1)
RETAINED_FORECAST_MAX_AGE = timedelta(hours=2)
SOLCAST_INTERVAL = timedelta(minutes=30)
OPEN_METEO_INTERVAL = timedelta(minutes=15)
FORECAST_HISTORY_ALLOWANCE = timedelta(days=1)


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


async def forecast_solar_prediction(hass, entry, _now=None):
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


def _forecast_start(value):
    """Normalize an aware provider timestamp without interpreting a naive local time."""
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Invalid solar forecast time")
    return dt_util.as_utc(value)


def _native_window(start, now, duration=timedelta()):
    """Bound cache history and require the complete interval to fit when projecting it."""
    earliest = now - FORECAST_HISTORY_ALLOWANCE
    latest = now + timedelta(hours=MAX_FORECAST_HOURS)
    return earliest <= start and start + duration <= latest


def _bounded_provider(provider, observed):
    """Drop aged-out history while preserving the original provider receipt and step boundaries."""
    steps = []
    earliest = observed - FORECAST_HISTORY_ALLOWANCE
    for step in provider["steps"]:
        start = datetime.fromisoformat(step["start"])
        if start < earliest:
            continue
        if not _native_window(start, observed, timedelta(hours=step["duration_h"])):
            return None
        steps.append(step)
    return {**provider, "steps": steps} if steps else None


def _bounded_capture(groups):
    """Use the same observation time for the shared payload and each meter's coverage check."""
    observed = dt_util.utcnow()
    bounded = []
    for group in groups:
        providers = [_bounded_provider(provider, observed) for provider in group["providers"]]
        if all(providers):
            bounded.append({**group, "providers": providers})
    return {"observed_at": observed.isoformat(), "groups": bounded}


def _fixed_interval_steps(energy, interval):
    """Project start-labelled kWh, preserving explicit zeros and discontinuities."""
    if not 1 <= len(energy) <= MAX_FORECAST_STEPS:
        raise ValueError("Invalid solar forecast size")
    starts = sorted(energy)
    if any(after - before < interval for before, after in pairwise(starts)):
        raise ValueError("Overlapping solar forecast periods")
    duration_h = interval.total_seconds() / SECONDS_PER_HOUR
    return [
        {"start": start.isoformat(), "duration_h": duration_h, "kwh": energy[start]}
        for start in starts
    ]


def _solcast_energy(rows, confidence, now):
    """Integrate combined half-hour AC kW estimates once, with exact start labels."""
    energy = {}
    duration_h = SOLCAST_INTERVAL.total_seconds() / SECONDS_PER_HOUR
    for row in rows:
        start = _forecast_start(row["period_start"])
        if not _native_window(start, now):
            continue
        if start in energy:
            raise ValueError("Duplicate Solcast forecast period")
        energy[start] = duration_h * _quantity(
            row[confidence], 0, MAX_FORECAST_ENERGY_WH / WATT_HOURS_PER_KWH / duration_h
        )
    return energy


async def solcast_prediction(hass, entry, now):
    """Read capped, dampened rooftop forecasts only where every included site is present."""
    api = solcast_coordinator(entry).solcast
    confidence = api.use_forecast_confidence
    if confidence not in ("pv_estimate", "pv_estimate10", "pv_estimate90"):
        raise ValueError("Unsupported Solcast forecast confidence")
    energy = _solcast_energy(api.data_forecasts, confidence, now)
    complete_starts = set(energy)
    for site_id in _solcast_sites(api):
        complete_starts.intersection_update(
            _forecast_start(row["period_start"]) for row in api.site_data_forecasts[site_id]
        )
    return _fixed_interval_steps(
        {start: energy[start] for start in complete_starts}, SOLCAST_INTERVAL
    )


def _open_meteo_coordinator(hass, entry):
    """Resolve the loaded entry cache via the same HA store as upstream's Energy hook."""
    if entry.state is not ConfigEntryState.LOADED:
        raise ValueError("Open-Meteo coordinator unavailable")
    return hass.data[OPEN_METEO_DOMAIN][entry.entry_id]


async def open_meteo_prediction(hass, entry, now):
    """Read library 0.1.32's exact start-labelled quarter-hour AC model energy."""
    options = entry.options
    shared, individual = _open_meteo_limits(options, len(_array_values(options["modules_power"])))
    if not (all(individual) if any(individual) else shared):
        raise ValueError("Open-Meteo forecast has no complete AC model limit")
    estimate = _open_meteo_coordinator(hass, entry).data
    energy = {}
    for timestamp, value in estimate.wh_period_15m.items():
        start = _forecast_start(timestamp)
        if _native_window(start, now):
            if start in energy:
                raise ValueError("Duplicate Open-Meteo forecast period")
            energy[start] = _quantity(value, 0, MAX_FORECAST_ENERGY_WH) / WATT_HOURS_PER_KWH
    return _fixed_interval_steps(energy, OPEN_METEO_INTERVAL)


def _runtime_coordinator(hass, entry):
    """Resolve a coordinator stored directly on the config entry, as in Forecast.Solar."""
    return getattr(entry, "runtime_data", None)


def _solcast_coordinator(hass, entry):
    """Resolve a loaded Solcast coordinator from its runtime wrapper."""
    return solcast_coordinator(entry)


def _solcast_refresh(coordinator):
    """Distinguish an upstream forecast update from periodic sensor notifications."""
    return coordinator.solcast.last_updated


def _open_meteo_refresh(coordinator):
    """Distinguish a successful fetch from notifications that reuse a retained estimate."""
    return coordinator._last_successful_update


@dataclass(frozen=True)
class ForecastAdapter:
    """Bind the native cache reader and its coordinator refresh contract."""

    read: Callable
    coordinator: Callable = _runtime_coordinator
    refresh_marker: Callable | None = None


FORECAST_ADAPTERS = {
    "forecast_solar": ForecastAdapter(forecast_solar_prediction),
    SOLCAST_DOMAIN: ForecastAdapter(solcast_prediction, _solcast_coordinator, _solcast_refresh),
    OPEN_METEO_DOMAIN: ForecastAdapter(
        open_meteo_prediction, _open_meteo_coordinator, _open_meteo_refresh
    ),
}


def _refresh_marker(adapter, coordinator):
    """Read only valid past provider-success timestamps from optional custom markers."""
    if adapter.refresh_marker is None:
        return None
    try:
        marker = _forecast_start(adapter.refresh_marker(coordinator))
    except (ValueError, TypeError, AttributeError, OverflowError):
        return None
    return marker if marker <= dt_util.utcnow() else None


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
    last_marker: datetime | None = None
    last_forecast: dict | None = None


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
        adapter = FORECAST_ADAPTERS[entry.domain]
        coordinator = adapter.coordinator(self.hass, entry)
        if coordinator is None or not hasattr(coordinator, "async_add_listener"):
            raise ValueError("Solar provider unavailable")
        identity = entry.entry_id
        revision = _configuration_revision(entry)
        previous = self._reuse_watch(identity, coordinator, revision)
        if previous is not None:
            return previous
        watch = _ProviderWatch(
            coordinator, revision, last_marker=_refresh_marker(adapter, coordinator)
        )
        self.watches[identity] = watch

        def updated():
            """Retain a successful HA refresh time, never relabel it as provider issuance."""
            self._observed_update(entry, adapter, watch)

        watch.cancel = coordinator.async_add_listener(updated)
        return watch

    def _observed_update(self, entry, adapter, watch):
        """Credit custom cache notifications only when the successful fetch timestamp advances."""
        self.generation += 1
        if (
            not watch.coordinator.last_update_success
            or _configuration_revision(entry) != watch.configuration_revision
        ):
            return
        if adapter.refresh_marker is None:
            watch.refreshed_at = dt_util.utcnow()
            return
        marker = _refresh_marker(adapter, watch.coordinator)
        if marker is not None and (watch.last_marker is None or marker > watch.last_marker):
            watch.last_marker = marker
            watch.refreshed_at = marker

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
        return _bounded_capture(groups)

    async def _capture_provider(self, provider, now):
        """Return one bounded forecast with the accepted provider identity and observed refresh."""
        entry = self.hass.config_entries.async_get_entry(provider["entry_id"])
        adapter = FORECAST_ADAPTERS.get(entry.domain) if entry else None
        if adapter is None:
            return None
        read = await self._read_provider(entry, adapter, provider, now)
        if read is None:
            return self._retained_provider(entry, adapter, provider, now)
        watch, steps = read
        refreshed = watch.refreshed_at
        if (
            adapter.refresh_marker
            and _refresh_marker(adapter, watch.coordinator) != watch.last_marker
        ):
            refreshed = None
        forecast = {
            "adapter": provider["adapter"],
            "entry_id": entry.entry_id,
            "configuration": provider,
            "configuration_revision": watch.configuration_revision,
            "steps": steps,
            "provider_issued_at": None,
            "provider_refreshed_at": refreshed.isoformat() if refreshed else None,
        }
        if refreshed is not None:
            watch.last_forecast = forecast
        return forecast

    def _retained_provider(self, entry, adapter, provider, now):
        """Keep the original receipt through a confirmed transient coordinator failure."""
        watch = self.watches.get(entry.entry_id)
        if watch is None or watch.last_forecast is None or watch.coordinator.last_update_success:
            return None
        try:
            self._matching_provider_coordinator(entry, adapter, watch, provider)
        except (ValueError, TypeError, KeyError, AttributeError):
            return None
        refreshed = datetime.fromisoformat(watch.last_forecast["provider_refreshed_at"])
        return (
            watch.last_forecast
            if refreshed <= now < refreshed + RETAINED_FORECAST_MAX_AGE
            else None
        )

    async def _read_provider(self, entry, adapter, provider, now):
        """Accept cached forecast steps only if the watched provider stays the same across capture."""
        try:
            watch = self.watch(entry)
            original = self._verified_provider_cache(entry, adapter, watch, provider)
            steps = await adapter.read(self.hass, entry, now)
            if self._verified_provider_cache(entry, adapter, watch, provider) is not original:
                return None
        except (HomeAssistantError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
            # One unavailable provider must not prevent independent meters from transferring.
            return None
        return watch, steps

    def _verified_provider_cache(self, entry, adapter, watch, provider):
        """Check that the watched cache is healthy and still matches the accepted Energy link."""
        coordinator = self._matching_provider_coordinator(entry, adapter, watch, provider)
        if not coordinator.last_update_success:
            raise ValueError("Solar forecast coordinator unavailable")
        return coordinator.data

    def _matching_provider_coordinator(self, entry, adapter, watch, provider):
        """Keep cached receipts bound to the exact selected entry and coordinator."""
        coordinator = adapter.coordinator(self.hass, entry)
        if (
            coordinator is not watch.coordinator
            or self.hass.config_entries.async_get_entry(entry.entry_id) is not entry
            or _configuration_revision(entry) != watch.configuration_revision
            or CONFIGURATION_ADAPTERS[entry.domain](entry) != provider
        ):
            raise ValueError("Solar forecast configuration changed")
        return coordinator
