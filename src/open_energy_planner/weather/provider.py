"""Bounded Open-Meteo solar-weather adapter with explicit interval and knowledge semantics."""

import asyncio
import json
import logging
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from math import ceil, isfinite, log2

from aiohttp import ClientError, ClientResponseError, ClientSession, ClientTimeout

from open_energy_planner.core.units import BYTES_PER_KIB, HOURS_PER_DAY
from open_energy_planner.runtime.diagnostics.logging import BackgroundLog
from open_energy_planner.storage.writes import complete_write
from open_energy_planner.weather.history_cache import (
    NORMALIZED_WEATHER_UNITS,
    WEATHER_NORMALIZATION_REVISION,
    HistoricalWeatherCache,
)
from open_energy_planner.weather.run import (
    FORECAST_RUN_RESPONSE_HOURS,
    FORECAST_WEATHER_MODEL,
    FORECAST_WEATHER_POLICY,
    MAX_LIVE_RUN_AGE_HOURS,
    SINGLE_RUNS_URL,
    ForecastWeatherRun,
    valid_run_initialization,
)
from open_energy_planner.weather.run_cache import ForecastWeatherCache

from ..planning_policy import PLANNING_HORIZON_HOURS
from .model import WeatherHour, aware, version

WEATHER_READ_CHUNK_BYTES = 16384
MAX_WEATHER_RESPONSE_BYTES = 4 * BYTES_PER_KIB * BYTES_PER_KIB
MAX_WEATHER_HOURS = 9000
MIN_FORECAST_CALENDAR_DAYS = 4
RECENT_WEATHER_DAYS = 7
WEATHER_TIMEOUT_SECONDS = 15
ARCHIVE_LOOKBACK_DAYS = 367
ARCHIVE_WEATHER_LAG_DAYS = 8
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
LATEST_RUN_METADATA_URL = "https://api.open-meteo.com/data/ecmwf_ifs/static/meta.json"
MAX_METADATA_RESPONSE_BYTES = 16 * BYTES_PER_KIB
MAX_MISSING_RUN_RESPONSE_BYTES = 4 * BYTES_PER_KIB
HISTORICAL_RUN_BATCH_SIZE = 4
HISTORICAL_CACHE_BATCH_SIZE = 64
HISTORICAL_RUN_RETRY_MINUTES = 15
MAX_HISTORICAL_RUN_RETRY_HOURS = 24
MAX_HISTORICAL_RUN_RETRY_ATTEMPTS = 1 + ceil(
    log2(
        timedelta(hours=MAX_HISTORICAL_RUN_RETRY_HOURS)
        / timedelta(minutes=HISTORICAL_RUN_RETRY_MINUTES)
    )
)
HISTORICAL_RUN_COMPLETE_DELAY_HOURS = 72
IFS_HISTORY_FIRST_DATE = datetime(2024, 3, 14, tzinfo=UTC).date()
HISTORICAL_RUN_INITIALIZATION_HOUR = 12

FIELDS = (
    "shortwave_radiation",
    "direct_normal_irradiance",
    "diffuse_radiation",
    "temperature_2m",
    "wind_speed_10m",
)

_LOGGER = logging.getLogger(__name__)


class MissingOriginalRun(ClientResponseError):
    """A provider-confirmed gap for the exact requested original run."""


def forecast_weather_query(location, run_init):
    """Bind one public original run to fixed normalized fields without a simulation-origin cache key."""
    initialized = aware(run_init).astimezone(UTC)
    if not valid_run_initialization(initialized):
        raise ValueError("Invalid frozen solar forecast initialization")
    return {
        "url": SINGLE_RUNS_URL,
        "params": {
            "latitude": location.latitude,
            "longitude": location.longitude,
            "hourly": ",".join(FIELDS),
            "timezone": "UTC",
            "timeformat": "unixtime",
            "wind_speed_unit": "ms",
            "models": FORECAST_WEATHER_MODEL,
            "run": initialized.strftime("%Y-%m-%dT%H:%M"),
            "forecast_hours": FORECAST_RUN_RESPONSE_HOURS,
        },
        "model": FORECAST_WEATHER_MODEL,
        "initialized_at": initialized.isoformat(),
        "location_version": version(asdict(location)),
        "normalization": WEATHER_NORMALIZATION_REVISION,
        "units": NORMALIZED_WEATHER_UNITS,
        "policy": FORECAST_WEATHER_POLICY,
    }


async def _raise_for_weather_status(response, url, params):
    """Classify an original-run gap only from an exact bounded provider error."""
    try:
        response.raise_for_status()
    except ClientResponseError as error:
        # aiohttp releases the response on raise_for_status outside a context.
        if url != SINGLE_RUNS_URL or error.status != 400:
            raise
        if await _confirms_missing_original_run(response, params):
            raise MissingOriginalRun(error.request_info, error.history, status=400) from None
        raise


async def _confirms_missing_original_run(response, params):
    """Recognize only a bounded JSON error naming the exact requested model and run."""
    raw_error = bytearray()
    async for part in response.content.iter_chunked(MAX_MISSING_RUN_RESPONSE_BYTES):
        raw_error.extend(part)
        if len(raw_error) > MAX_MISSING_RUN_RESPONSE_BYTES:
            return False
    try:
        body = json.loads(raw_error)
    except (UnicodeError, ValueError):
        return False
    expected = (
        "The requested model run is not available. "
        f"Model: {params['models']}, run: {params['run']}Z"
    )
    return isinstance(body, dict) and body.get("error") is True and body.get("reason") == expected


def _aligned_weather_columns(hours, times):
    """Validate the common provider grid before looking at individual hours."""
    return (
        isinstance(times, list)
        and len(times) <= MAX_WEATHER_HOURS
        and all(
            isinstance(hours.get(key), list) and len(hours[key]) == len(times) for key in FIELDS
        )
    )


def _weather_series(raw):
    """Decode the bounded payload and require aligned, normalized hourly columns."""
    body = json.loads(raw)
    if not isinstance(body, dict) or "hourly" not in body:
        raise ValueError("Invalid solar weather response")
    units, hours = body.get("hourly_units"), body.get("hourly")
    if not isinstance(units, dict) or not isinstance(hours, dict) or "time" not in hours:
        raise ValueError("Invalid solar weather response")
    expected = ("W/m²", "W/m²", "W/m²", "°C", "m/s")
    if any(units.get(key) != unit for key, unit in zip(FIELDS, expected, strict=True)):
        raise ValueError("Unsupported solar weather units")
    times = hours.get("time")
    if not _aligned_weather_columns(hours, times):
        raise ValueError("Invalid solar weather series")
    return hours, times


def _weather_hour_start(stamp, previous):
    """Convert ordered provider end labels into the start of the preceding hour."""
    if type(stamp) not in (int, float) or (previous is not None and stamp <= previous):
        raise ValueError("Invalid solar weather order")
    try:
        return datetime.fromtimestamp(stamp, UTC) - timedelta(hours=1)
    except (OverflowError, OSError, ValueError):
        raise ValueError("Invalid solar weather timestamp") from None


def _normalize_irradiance(value):
    """Floor finite negative radiation while retaining invalid input for validation."""
    numeric = type(value) is int or (type(value) is float and isfinite(value))
    return 0.0 if numeric and value < 0 else value


def _normalize_weather_hours(raw, now):
    """Normalize preceding-hour radiation and omit hours with missing values."""
    hours, times = _weather_series(raw)
    result = []
    previous = None
    for index, stamp in enumerate(times):
        start = _weather_hour_start(stamp, previous)
        previous = stamp
        values = tuple(hours[key][index] for key in FIELDS)
        if None in values:
            continue
        irradiance = tuple(_normalize_irradiance(value) for value in values[:3])
        # Radiation is the preceding-hour mean. Temperature/wind are sampled
        # at that hour's end and used as an explicit approximation for it.
        result.append(WeatherHour(start, *irradiance, *values[3:], now))
    return tuple(result)


def _live_metadata_stamps(raw):
    """Decode the provider's two finite publication timestamps before normalizing them."""
    metadata = json.loads(raw)
    if not isinstance(metadata, dict):
        raise TypeError("Invalid solar forecast metadata")
    stamps = tuple(
        metadata.get(field)
        for field in ("last_run_initialisation_time", "last_run_availability_time")
    )
    if any(type(stamp) not in (int, float) or not isfinite(stamp) for stamp in stamps):
        raise ValueError("Invalid solar forecast metadata")
    return stamps


def _live_publication_clocks(raw, now):
    """Require a genuinely published run still within the live age limit."""
    stamps = _live_metadata_stamps(raw)
    try:
        initialized, available = (datetime.fromtimestamp(stamp, UTC) for stamp in stamps)
    except (OverflowError, OSError, ValueError):
        raise ValueError("Invalid solar forecast metadata") from None
    if not initialized <= available <= now or now - initialized > timedelta(
        hours=MAX_LIVE_RUN_AGE_HOURS
    ):
        raise ValueError("Solar forecast metadata is not current and available")
    return initialized, available


def _archive_month_ranges(first, last):
    """Include the first month's full cache prefix and bound the most recent month by archive lag."""
    month = first.replace(day=1)
    while month <= last:
        following_month = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
        yield month, min(last, following_month - timedelta(days=1))
        month = following_month


@dataclass(frozen=True)
class _ArchiveRead:
    """Bind the normalized query and receipt clock to the requested archive span."""

    params: dict
    now: datetime
    first: date
    last: date

    def request(self, first, last):
        """Apply the exact inclusive provider calendar bounds."""
        return {**self.params, "start_date": first.isoformat(), "end_date": last.isoformat()}

    def current_rows(self, rows):
        """Clip provider end-labelled intervals to the originally requested date range."""
        start = datetime.combine(self.first, datetime.min.time(), UTC) - timedelta(hours=1)
        stop = datetime.combine(
            self.last + timedelta(days=1), datetime.min.time(), UTC
        ) - timedelta(hours=1)
        return tuple(row for row in rows if start <= row.start < stop)


class OpenMeteoWeatherSource:
    """Fetch current and historical original forecast runs once per site, with durable frozen caching."""

    def __init__(self, session, store=None, history_start=None):
        """Borrow transport, archive and a getter for the oldest actually loaded measurement hour."""
        self.session = session
        self.cache = HistoricalWeatherCache(store) if store is not None else None
        self.history_start = history_start
        self.past_key, self.past = None, ()
        self.archive_status = BackgroundLog(_LOGGER, "Historical solar weather refresh")
        self.current_run, self.service = None, {}
        self._run_site, self._runs = None, {}
        self._history_cursor, self._history_latest = None, None
        self._history_updates = deque()
        self._pending_network = set()
        self._retry_scope_loaded = False
        self._cache_retry_after = None
        self.history_retry_after = None
        self._missing_run_retries, self.history_issues = {}, {}
        self._missing_run_attempts = {}

    def _select_site(self, location):
        """Keep in-memory accepted runs and importer cursors isolated across installation locations."""
        site = version(asdict(location))
        if site != self._run_site:
            self._run_site, self._runs = site, {}
            self.current_run, self.service = None, {}
            self._history_cursor, self._history_latest = None, None
            self._history_updates.clear()
            self._pending_network.clear()
            self._retry_scope_loaded = False
            self._cache_retry_after = None
            self.history_retry_after = None
            self._missing_run_retries, self.history_issues = {}, {}
            self._missing_run_attempts = {}
        return site

    @property
    def forecast_runs(self):
        """Return stable complete original runs with canonical simulation origins and actual receipt times."""
        return tuple(self._runs[initialized] for initialized in sorted(self._runs))

    async def read(self, location, now):
        """Select the newest actually published fixed IFS run and project its current 48-hour weather window."""
        now = aware(now).astimezone(UTC)
        site = self._select_site(location)
        initialized, available = _live_publication_clocks(await self._read_live_metadata(), now)
        origin = now.replace(minute=0, second=0, microsecond=0)
        run = await self.read_run(location, initialized, origin, now)
        if site != self._run_site:
            raise ValueError("Solar forecast location changed")
        self.current_run = run
        self.service = {
            "model": run.model,
            "selection": "latest_available",
            "initialized_at": initialized.isoformat(),
            "received_at": run.received_at.isoformat(),
            "available_at": available.isoformat(),
            "policy": run.policy_version,
        }
        if len(run.hours) == FORECAST_RUN_RESPONSE_HOURS - 1:
            self._runs[initialized] = run.as_original()
        return run.hours

    async def _read_live_metadata(self):
        """Read the bounded publication metadata without following redirects."""
        async with self.session.get(
            LATEST_RUN_METADATA_URL,
            timeout=ClientTimeout(total=WEATHER_TIMEOUT_SECONDS),
            allow_redirects=False,
        ) as response:
            response.raise_for_status()
            raw = bytearray()
            async for part in response.content.iter_chunked(WEATHER_READ_CHUNK_BYTES):
                raw.extend(part)
                if len(raw) > MAX_METADATA_RESPONSE_BYTES:
                    raise ValueError("Solar forecast metadata response too large")
        return raw

    async def import_runs(self, location, now, *, stopping=lambda: False):
        """Load at most four daily original runs per batch, independently of current weather.

        Restore up to 64 cached originals separately from the four provider requests.
        Complete active-database caches are reused once per source lifetime.
        Network failures stop the batch and back off for fifteen minutes. A
        known missing or unusable run doubles its own retry from fifteen minutes
        to at most one day without blocking older runs. Attempt counts saturate
        at the cap and reset on success or site change. Original corrupt cache
        evidence is never replaced.
        Discovery of older measurements extends the descending cursor without a
        year cap. This import never downloads observed/reanalysis weather.
        """
        now = aware(now).astimezone(UTC)
        site = self._select_site(location)
        oldest = self.history_start() if self.history_start is not None else None
        if (
            stopping()
            or oldest is None
            or self._cache_retry_after
            and now < self._cache_retry_after
        ):
            return self.forecast_runs
        first = max(aware(oldest).astimezone(UTC).date(), IFS_HISTORY_FIRST_DATE)
        await self._import_original_batch(location, site, now, first, stopping)
        return self.forecast_runs

    def initial_history_progress(self):
        """Count accepted canonical daily originals, leaving every actual gap outstanding."""
        oldest = self.history_start() if self.history_start is not None else None
        if oldest is None:
            return 0, 0
        if self._history_latest is None:
            return 0, None
        first = max(aware(oldest).astimezone(UTC).date(), IFS_HISTORY_FIRST_DATE)
        latest = self._history_latest.date()
        total = max(0, (latest - first).days + 1)
        completed = sum(
            first <= initialized.date() <= latest
            and initialized.hour == HISTORICAL_RUN_INITIALIZATION_HOUR
            for initialized in self._runs
        )
        return completed, total

    def initial_download_progress(self):
        """Report only verified missing originals once the retained archive has been checked."""
        oldest = self.history_start() if self.history_start is not None else None
        if oldest is None:
            return 0, 0
        if self._history_latest is None:
            return 0, None
        first = max(aware(oldest).astimezone(UTC).date(), IFS_HISTORY_FIRST_DATE)
        if self._cached_scan_window(first):
            return 0, None
        pending = sum(
            initialized.date() >= first
            and initialized not in self._missing_run_retries
            and initialized not in self._runs
            for initialized in self._pending_network
        )
        return 0, pending

    def initial_retry_progress(self):
        """Keep known unaccepted originals separate from verified download work."""
        oldest = self.history_start() if self.history_start is not None else None
        if oldest is None:
            return 0, 0
        first = max(aware(oldest).astimezone(UTC).date(), IFS_HISTORY_FIRST_DATE)
        return 0, sum(initialized.date() >= first for initialized in self._missing_run_retries)

    async def _import_original_batch(self, location, site, now, first, stopping):
        """Hydrate local originals first, then consume bounded due provider work."""
        self._refresh_history_queue(now)
        if self.cache is not None and not await self._restore_local_batch(
            location, site, now, first, stopping
        ):
            return
        if self.history_retry_after and now < self.history_retry_after:
            return
        for _ in range(HISTORICAL_RUN_BATCH_SIZE):
            if stopping() or site != self._run_site:
                break
            initialized, queue = self._next_history_import(now, first)
            if initialized is None or initialized.date() < first:
                break
            if not await self._import_historical_run(location, site, initialized, now):
                return
            self._advance_history_import(initialized, queue)
        if site == self._run_site:
            self.history_retry_after = None

    async def _restore_local_batch(self, location, site, now, first, stopping):
        """Return whether network work can proceed after validating the retained local cohort."""
        try:
            if not await self._restore_retry_scope(location, site, now):
                return False
            before = len(self._runs)
            await self._restore_original_batch(location, site, now, first, stopping)
        except (OSError, TimeoutError):
            if site == self._run_site:
                self._cache_retry_after = now + timedelta(minutes=HISTORICAL_RUN_RETRY_MINUTES)
                raise
            return False
        if site != self._run_site:
            return False
        self._cache_retry_after = None
        # Deliver restored originals before starting a possibly failing provider request.
        return len(self._runs) == before

    def _cached_scan_window(self, first):
        """Choose the next bounded descending cache scan, prioritizing newly complete dates."""
        recent = [
            (initialized, "recent")
            for initialized in self._history_updates
            if initialized.date() >= first
        ][:HISTORICAL_CACHE_BATCH_SIZE]
        remaining = HISTORICAL_CACHE_BATCH_SIZE - len(recent)
        backfill = (
            (self._history_cursor - timedelta(days=offset), "backfill")
            for offset in range(remaining)
            if self._history_cursor.date() - timedelta(days=offset) >= first
        )
        return [*recent, *backfill]

    async def _restore_original_batch(self, location, site, now, first, stopping):
        """Read exact durable originals without using the limited external-provider slots."""
        if stopping():
            return
        cache = ForecastWeatherCache(self.cache.store)
        window = self._cached_scan_window(first)
        if not window:
            return
        queries = {
            initialized: forecast_weather_query(location, initialized)
            for initialized, _queue in window
            if initialized not in self._runs
        }
        retained = await asyncio.to_thread(cache.present, queries)
        for initialized, queue in window:
            if stopping() or site != self._run_site:
                return
            if initialized in self._runs:
                self._advance_history_import(initialized, queue)
                continue
            retry = self._missing_run_retries.get(initialized)
            if retry is not None and initialized not in retained:
                # Missing dates retain their independent due time.
                self._advance_history_import(initialized, queue)
                continue
            if initialized in retained:
                if not await self._restore_cached_run(cache, location, site, initialized, now):
                    return
            else:
                self._pending_network.add(initialized)
            self._advance_history_import(initialized, queue)

    async def _restore_cached_run(self, cache, location, site, initialized, now):
        """Validate one original receipt and preserve corruption as an independently deferred gap."""
        try:
            run = await asyncio.to_thread(cache.read, forecast_weather_query(location, initialized))
        except (ValueError, FileNotFoundError) as error:
            if site != self._run_site:
                return False
            retry = self._missing_run_retries.get(initialized)
            if retry is None or now >= retry:
                if retry is None:
                    _LOGGER.warning(
                        "A retained original weather run is damaged; its evidence is preserved for retry."
                    )
                self._defer_missing_run(initialized, now, error)
                await self._save_retry_scope(location)
            return site == self._run_site
        if site != self._run_site:
            return False
        if run is None:
            if initialized not in self._missing_run_retries:
                self._pending_network.add(initialized)
        else:
            self._runs[initialized] = run
            await self._clear_run_retry(location, initialized)
        return site == self._run_site

    def _next_history_import(self, now, first):
        """Prefer eligible due retries, then new completed runs, then descending backfill."""
        for initialized, retry in sorted(self._missing_run_retries.items(), reverse=True):
            if retry <= now and initialized.date() >= first:
                return initialized, "retry"
        if self.cache is not None:
            return max(
                (
                    initialized
                    for initialized in self._pending_network
                    if initialized.date() >= first and initialized not in self._missing_run_retries
                ),
                default=None,
            ), "network"
        for initialized in self._history_updates:
            if initialized.date() >= first:
                return initialized, "recent"
        return self._history_cursor, "backfill"

    def _advance_history_import(self, initialized, queue):
        """Consume new or backfill work independently of retries for existing gaps."""
        if queue == "recent":
            self._history_updates.remove(initialized)
        elif queue == "backfill":
            self._history_cursor = initialized - timedelta(days=1)
        elif queue == "network":
            self._pending_network.discard(initialized)

    def _refresh_history_queue(self, now):
        """Queue newly complete daily initializations before the descending backfill."""
        latest = (now - timedelta(hours=HISTORICAL_RUN_COMPLETE_DELAY_HOURS)).replace(
            hour=HISTORICAL_RUN_INITIALIZATION_HOUR, minute=0, second=0, microsecond=0
        )
        if latest > now - timedelta(hours=HISTORICAL_RUN_COMPLETE_DELAY_HOURS):
            latest -= timedelta(days=1)
        if self._history_latest is None:
            self._history_cursor = latest
        else:
            added = latest
            while added > self._history_latest:
                self._history_updates.append(added)
                added -= timedelta(days=1)
        self._history_latest = latest

    @staticmethod
    def _retry_document(location):
        """Bind retry deadlines to the normalized original provider and exact location scope."""
        reference = datetime.combine(IFS_HISTORY_FIRST_DATE, datetime.min.time(), UTC).replace(
            hour=HISTORICAL_RUN_INITIALIZATION_HOUR
        )
        return (
            "forecast-weather-retries-"
            + version(forecast_weather_query(location, reference))
            + ".json"
        )

    @staticmethod
    def _checked_retry(value, row, now):
        """Admit one bounded, canonical daily retry record, never a forecast receipt."""
        initialized = datetime.fromisoformat(value)
        retry = datetime.fromisoformat(row["retry_after"])
        attempts, issue = row["attempts"], row["issue"]
        if (
            initialized.utcoffset() != timedelta(0)
            or not valid_run_initialization(initialized)
            or initialized.hour != HISTORICAL_RUN_INITIALIZATION_HOUR
            or not IFS_HISTORY_FIRST_DATE <= initialized.date() <= now.date()
        ):
            raise ValueError("Invalid original weather retry initialization")
        if (
            retry.utcoffset() != timedelta(0)
            or retry < initialized
            or retry > now + timedelta(hours=MAX_HISTORICAL_RUN_RETRY_HOURS)
        ):
            raise ValueError("Invalid original weather retry deadline")
        if type(attempts) is not int or not 1 <= attempts <= MAX_HISTORICAL_RUN_RETRY_ATTEMPTS:
            raise ValueError("Invalid original weather retry attempt count")
        if issue not in ("forecast_run_missing", "forecast_run_unusable"):
            raise ValueError("Invalid original weather retry issue")
        return initialized, retry, attempts, issue

    async def _restore_retry_scope(self, location, site, now):
        """Load retained independent retry deadlines before scheduling any provider request."""
        if self._retry_scope_loaded:
            return True
        documents = self.cache.store.documents
        name = self._retry_document(location)
        try:
            rows = (await asyncio.to_thread(documents.read_many, (name,))).get(name, {})
        except (ValueError, KeyError, TypeError):
            _LOGGER.warning(
                "Invalid original weather retry metadata; retry dates will be rediscovered."
            )
            rows = {}
        if site != self._run_site:
            return False
        max_dates = max(0, (now.date() - IFS_HISTORY_FIRST_DATE).days + 1)
        if not isinstance(rows, dict) or len(rows) > max_dates:
            _LOGGER.warning(
                "Invalid original weather retry metadata; retry dates will be rediscovered."
            )
            rows = {}
        for value, row in rows.items():
            try:
                initialized, retry, attempts, issue = self._checked_retry(value, row, now)
            except (ValueError, KeyError, TypeError, AttributeError):
                _LOGGER.warning(
                    "Invalid original weather retry metadata; retry date will be rediscovered."
                )
                continue
            self._missing_run_retries[initialized] = retry
            self._missing_run_attempts[initialized] = attempts
            self.history_issues[initialized] = issue
        self._retry_scope_loaded = True
        return True

    async def _save_retry_scope(self, location):
        """Persist only retry metadata. Original run receipts are never replaced."""
        if self.cache is None:
            return
        rows = {
            initialized.isoformat(): {
                "retry_after": retry.isoformat(),
                "attempts": self._missing_run_attempts[initialized],
                "issue": self.history_issues[initialized],
            }
            for initialized, retry in self._missing_run_retries.items()
        }
        cancellation = await complete_write(
            self.cache.store.documents.write, self._retry_document(location), rows
        )
        if cancellation:
            raise cancellation

    def _defer_missing_run(self, initialized, now, error):
        """Record a per-run delay capped at one day without stalling the batch."""
        attempts = min(
            self._missing_run_attempts.get(initialized, 0) + 1,
            MAX_HISTORICAL_RUN_RETRY_ATTEMPTS,
        )
        self._missing_run_attempts[initialized] = attempts
        delay = min(
            timedelta(minutes=HISTORICAL_RUN_RETRY_MINUTES) * (1 << (attempts - 1)),
            timedelta(hours=MAX_HISTORICAL_RUN_RETRY_HOURS),
        )
        self._missing_run_retries[initialized] = now + delay
        self.history_issues[initialized] = (
            "forecast_run_missing"
            if isinstance(error, ClientResponseError)
            else "forecast_run_unusable"
        )

    async def _import_historical_run(self, location, site, initialized, now):
        """Import one run or schedule its retry. Return False when the active site changes."""
        try:
            if not await self._load_historical_run(location, site, initialized, now):
                return False
        except (ClientResponseError, ValueError, FileNotFoundError) as error:
            if site != self._run_site:
                return False
            if not self._is_original_run_gap(error):
                self.history_retry_after = now + timedelta(minutes=HISTORICAL_RUN_RETRY_MINUTES)
                raise
            self._defer_missing_run(initialized, now, error)
            await self._save_retry_scope(location)
            return site == self._run_site
        except (ClientError, OSError, TimeoutError):
            if site != self._run_site:
                return False
            self.history_retry_after = now + timedelta(minutes=HISTORICAL_RUN_RETRY_MINUTES)
            raise
        await self._clear_run_retry(location, initialized)
        return site == self._run_site

    async def _clear_run_retry(self, location, initialized):
        """Clear recovered backoff even if a crash happened after the original receipt was saved."""
        self._pending_network.discard(initialized)
        had_retry = self._missing_run_retries.pop(initialized, None) is not None
        self._missing_run_attempts.pop(initialized, None)
        self.history_issues.pop(initialized, None)
        if had_retry:
            await self._save_retry_scope(location)

    @staticmethod
    def _is_original_run_gap(error):
        """Retry unusable or confirmed missing runs without blocking older imports."""
        if isinstance(error, ClientResponseError):
            return error.status == 404 or isinstance(error, MissingOriginalRun)
        return True

    async def _load_historical_run(self, location, site, initialized, now):
        """Install a complete original only for the site that requested it."""
        if initialized in self._runs:
            return True
        run = await self.read_run(location, initialized, None, now)
        if len(run.hours) != FORECAST_RUN_RESPONSE_HOURS - 1:
            raise ValueError("Historical original forecast run is incomplete")
        if site != self._run_site:
            return False
        self._runs[initialized] = run
        return True

    async def read_run(self, location, run_init, origin, now):
        """Read a complete fixed original run, reusing original cached receipts for every requested origin.

        No reanalysis or live best-match fallback is admitted. The provider does
        not supply historical publication metadata, so actual availability stays
        unknown. A default 24-hour origin is simulation policy only. Missing or
        corrupt retained evidence cannot be replaced by a new provider response.
        """
        query = forecast_weather_query(location, run_init)
        initialized = datetime.fromisoformat(query["initialized_at"])
        cache = ForecastWeatherCache(self.cache.store) if self.cache is not None else None
        if cache is not None:
            saved = await asyncio.to_thread(cache.read, query, origin)
            if saved is not None:
                return saved
        rows = await self._read(query["url"], query["params"], aware(now).astimezone(UTC))
        end = initialized + timedelta(hours=FORECAST_RUN_RESPONSE_HOURS - 1)
        rows = tuple(row for row in rows if initialized <= row.start < end)
        run = ForecastWeatherRun(
            initialized_at=initialized,
            forecast_origin=origin,
            received_at=aware(now).astimezone(UTC),
            location_version=query["location_version"],
            hours=rows,
        )
        if cache is not None and len(rows) == FORECAST_RUN_RESPONSE_HOURS - 1:
            accepted = [run]

            def save():
                """Finish the durable pointer transaction before cancellation can release app ownership."""
                accepted[0] = cache.write(query, run)

            cancellation = await complete_write(save)
            if cancellation:
                raise cancellation
            return accepted[0]
        return run

    async def read_observed(self, location, now):
        """Return historical and future hours. Newly received history is not an old issued forecast."""
        first, oldest = self._observed_history_start(now)
        params = {
            "latitude": location.latitude,
            "longitude": location.longitude,
            "hourly": ",".join(FIELDS),
            "timezone": "UTC",
            "timeformat": "unixtime",
            "wind_speed_unit": "ms",
        }
        recent = await self._read(
            FORECAST_URL,
            {
                **params,
                "forecast_days": max(
                    MIN_FORECAST_CALENDAR_DAYS, ceil(PLANNING_HORIZON_HOURS / HOURS_PER_DAY) + 1
                ),
                "past_days": RECENT_WEATHER_DAYS,
            },
            now,
        )
        # Future weather remains usable even if an optional archive request fails.
        key = version(
            {
                "url": ARCHIVE_URL,
                "params": params,
                "day": now.date().isoformat(),
                "history_start": oldest.isoformat() if oldest is not None else None,
                "start_date": first.isoformat(),
                "normalization": WEATHER_NORMALIZATION_REVISION,
            }
        )
        await self._refresh_observed_history(params, now, first, key)
        return tuple(
            sorted(
                {weather.start: weather for weather in (*self.past, *recent)}.values(),
                key=lambda weather: weather.start,
            )
        )

    def _observed_history_start(self, now):
        """Retain the normal lookback and extend it for older loaded measurement history."""
        first = now.date() - timedelta(days=ARCHIVE_LOOKBACK_DAYS)
        oldest = self.history_start() if self.history_start is not None else None
        if oldest is not None:
            oldest = aware(oldest)
            first = min(first, oldest.date() - timedelta(days=1))
        return first, oldest

    async def _refresh_observed_history(self, params, now, first, key):
        """Keep current weather usable while the separately owned archive retries."""
        if key == self.past_key:
            return
        try:
            past, complete = await self._historical(params, now, first)
        except (ClientError, OSError, ValueError, TimeoutError) as error:
            past = ()
            self.archive_status.exception(
                "Current weather is retained. Historical model training has less evidence. Retrying on the next weather refresh.",
                expected=True,
                reason="invalid historical weather" if isinstance(error, ValueError) else None,
            )
        else:
            if complete:
                self.past_key = key
            self._record_observed_coverage(past, complete)
        self.past = past

    def _record_observed_coverage(self, past, complete):
        """Publish the same archive outcomes without changing current-forecast availability."""
        if not complete:
            self.archive_status.unavailable(
                "Current weather and complete cached history are retained. Missing historical weather is retried on the next weather refresh.",
                reason="historical weather coverage is incomplete or unavailable",
            )
        elif past:
            self.archive_status.success("Historical weather is available for solar model training.")
        else:
            self.archive_status.unavailable(
                "Current weather is retained. Historical model training has less evidence. The archive is checked again after the UTC day or site changes.",
                reason="no usable historical weather hours were returned",
            )

    async def _historical_prefix(self, params, month):
        """Read a complete retained month prefix off-loop when persistent storage is available."""
        if self.cache is None:
            return (), month - timedelta(days=1)
        return await asyncio.to_thread(self.cache.read, ARCHIVE_URL, params, month)

    async def _accept_historical_suffix(self, params, month, end, rows):
        """Advance coverage only once the combined prefix and suffix are complete."""
        if self.cache is None:
            HistoricalWeatherCache._complete(rows, month, end)
        else:
            await asyncio.to_thread(self.cache.write, ARCHIVE_URL, params, month, end, rows)

    async def _historical(self, params, now, first):
        """Reuse complete monthly prefixes and fetch only uncached provider calendar dates.

        Cached receipts remain their original actual retrieval times. A failed
        or partial suffix never advances durable coverage. Other complete months
        and the current forecast remain usable. Database work runs outside the
        event loop and uses the app-owned active archive only.
        """
        last = now.date() - timedelta(days=ARCHIVE_WEATHER_LAG_DAYS)
        request = _ArchiveRead(params, now, first, last)
        if self.cache is None and ((last - first).days + 1) * 24 <= MAX_WEATHER_HOURS:
            rows = await self._read(ARCHIVE_URL, request.request(first, last), now)
            return rows, True
        complete, result = True, []
        archive_available = True
        for month, end in _archive_month_ranges(first, last):
            rows, month_complete, archive_available = await self._historical_month(
                request, month, end, archive_available
            )
            complete = complete and month_complete
            result.extend(rows)
        return request.current_rows(result), complete

    async def _historical_month(self, request, month, end, archive_available):
        """Keep the original prefix when a provider or immutable-cache extension fails."""
        rows = ()
        try:
            rows, covered = await self._historical_prefix(request.params, month)
            missing = covered + timedelta(days=1)
            if missing > end:
                return rows, True, archive_available
            if not archive_available:
                return rows, False, archive_available
            try:
                suffix = await self._read(ARCHIVE_URL, request.request(missing, end), request.now)
            except (ClientError, OSError, ValueError, TimeoutError):
                # One provider outage must not multiply its timeout by years of history.
                return rows, False, False
            combined = (*rows, *suffix)
            await self._accept_historical_suffix(request.params, month, end, combined)
        except (ClientError, OSError, ValueError, TimeoutError):
            return rows, False, archive_available
        return combined, True, archive_available

    async def _read(self, url, params, now):
        """Normalize end-labelled hours and finite negative provider irradiance.

        Irradiance has a physical zero floor. Missing hours remain absent and
        malformed or excessive quantities still fail the solar model validation.
        """
        async with self.session.get(
            url,
            params=params,
            timeout=ClientTimeout(total=WEATHER_TIMEOUT_SECONDS),
            allow_redirects=False,
        ) as response:
            await _raise_for_weather_status(response, url, params)
            raw = bytearray()
            async for part in response.content.iter_chunked(WEATHER_READ_CHUNK_BYTES):
                raw.extend(part)
                if len(raw) > MAX_WEATHER_RESPONSE_BYTES:
                    raise ValueError("Solar weather response too large")
        return _normalize_weather_hours(raw, now)


@asynccontextmanager
async def live_weather_factory(store=None, history_start=None):
    """Create one transport with optional durable historical caching in the active weather archive."""
    async with ClientSession() as session:
        yield OpenMeteoWeatherSource(session, store, history_start)
