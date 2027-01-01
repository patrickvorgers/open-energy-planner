"""Generic publication schedule and asynchronous source coordination."""

import asyncio
import hashlib
import json
import logging
import re
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Protocol

from open_energy_planner.core.refresh import next_external_refresh
from open_energy_planner.notifications.model import NoticeText, Notification
from open_energy_planner.runtime.diagnostics.logging import BackgroundLog

from ..planning_policy import PLANNING_HORIZON_HOURS, PRICE_COVERAGE_HOURS
from .model import (
    MAX_PRICE_SERIES,
    MarketPriceSource,
    PriceBasis,
    PriceCoverage,
    PriceForecastSource,
    PriceKind,
    PricePoint,
    PriceSeries,
    PricesUnavailable,
    combine,
    price_deadline,
)
from .policy import (
    FORECAST_COMPARISON_HOURS,
    FORECAST_FAILURE_RETRY_MINUTES,
    FORECAST_OUTAGE_NOTICE,
    FORECAST_REFRESH_INTERVAL_HOURS,
    FORECAST_STANDBY_RETRY_HOURS,
    LEAD_BUCKET_COUNT,
    LEAD_BUCKET_HOURS,
    MAE_WINDOW_DAYS,
    MIN_ABSOLUTE_MAE_IMPROVEMENT_EUR_PER_KWH,
    MIN_MATCHED_HOURS,
    MIN_RELATIVE_MAE_IMPROVEMENT,
    MIN_SETTLED_DAYS,
    REQUIRED_CONSECUTIVE_ASSESSMENTS,
    ForecastRefreshClock,
    PublicationSchedule,
)

_LOGGER = logging.getLogger(__name__)


def _overlap_due(accepted, attempted_at, cadence):
    """Use a real accepted run as the anchor without renewing its deadline."""
    return next_external_refresh(
        attempted_at,
        cadence,
        accepted.issued_at or accepted.received_at,
        accepted.expires_at,
    )


def _activity_coverage(timeline):
    """Describe the exact retained coverage used to report source availability."""
    if timeline.entries:
        return f"Usable prices cover through {timeline.covered_until.astimezone(UTC):%Y-%m-%d %H:%M} UTC. Coverage: {timeline.status.value.replace('_', ' ')}. Original source expiry still applies."
    return "No currently usable prices remain. Planning requires usable price coverage."


def price_failure_reason(error):
    """Explain owned provider codes without copying arbitrary exception bodies into logs."""
    if not isinstance(error, PricesUnavailable):
        return None
    code = str(error)
    if re.fullmatch(r"price_http_[1-5][0-9]{2}", code):
        return f"HTTP {code[-3:]}"
    return {
        "published_prices_not_final": "the provider has not finalized this delivery day",
        "home_assistant_prices_pending": "Home Assistant prices have not arrived yet",
        "published_day_incomplete": "the provider's delivery day is incomplete",
        "price_forecast_expired": "the provider forecast has expired",
        "forecast_replacement_incomplete": "the replacement would shorten the usable price horizon",
        "price_response_unavailable": "the provider request could not be read",
        "price_response_too_large": "the provider response exceeded its size limit",
        "source_identity_mismatch": "the provider area or currency does not match",
        "invalid_price_forecast": "the provider forecast failed validation",
        "invalid_epex_forecast": "the EPEX forecast failed validation",
        "invalid_jeroen_forecast": "the Jeroen forecast failed validation",
    }.get(code, "no usable provider prices")


def _selection_coverage(entries, left, right):
    """Describe sources used in a lead period without counting boundary-only contact."""
    overlapping = tuple(entry for entry in entries if entry.start < right and entry.end > left)
    used = sorted({entry.source_id for entry in overlapping if entry.kind == PriceKind.FORECAST})
    published = any(entry.kind == PriceKind.PUBLISHED for entry in overlapping)
    return used, published


def _selection_usage_reason(used, published, preferred, state):
    """Give actual fallback and published coverage priority over stored preferences."""
    if not used:
        return "published_prices" if published else state.get("reason", "no_forecast_coverage")
    if preferred and any(source != preferred for source in used):
        return "available_source_fallback"
    if state.get("selection_mode") == "manual":
        return "manual_preference"
    return state.get("reason", "available_forecast")


def _through_publication(series, original, valid_through, options):
    """Reselect prices that will still be usable when the result can be published."""
    versions = {entry.source_version for entry in original.entries}
    safe, expiring = [], []
    for source in series:
        deadline = price_deadline(source, original.start, allow_stale=options["allow_stale"])
        if deadline is None or deadline > valid_through:
            safe.append(source)
        elif source.version in versions:
            expiring.append(source.source_id)
    if not expiring:
        return original
    selected = combine(safe, original.start, **options)
    return replace(selected, avoided_expiring_sources=tuple(sorted(set(expiring))))


class PriceStore(Protocol):
    """Persist normalized versions and current references behind an application port."""

    def load(self) -> tuple[PriceSeries, ...]:
        """Load cached normalized responses. Preserve their original issue/receipt times."""
        ...

    def load_refresh_clocks(self, market_area: str) -> dict[str, ForecastRefreshClock]:
        """Restore the regular polling phase for this configured market."""
        ...

    def save(self, series: tuple[PriceSeries, ...], *, refresh_clocks=None) -> None:
        """Preserve immutable versions and atomically replace current references."""
        ...


def _today_diagnostics(entries, today):
    """Keep nonpublication activity and today's or future delivery-day statuses."""
    first = today.isoformat()
    return {
        label: entry
        for label, entry in entries.items()
        if not label.startswith("published:") or label.split(":", 1)[1] >= first
    }


def _stable_preferences(preferences):
    """Reuse a digest only for canonical immutable forecast preference values."""
    return all(
        type(choice) is tuple and all(source is None or type(source) is str for source in choice)
        for choice in preferences
    )


def _stable_series(source):
    """Reuse a digest only for real immutable series and point objects."""
    return type(source) is PriceSeries and all(type(point) is PricePoint for point in source.points)


def _matching_price_digest(cache, series, preferences):
    """Reuse only the digest for this immutable series and these effective preferences."""
    if cache is None:
        return None
    cached_series, cached_preferences, digest = cache
    if series is cached_series and preferences == cached_preferences:
        return digest
    return None


def _price_digest(series, preferences):
    """Hash only effective market inputs and native evidence, excluding receipt clocks."""
    evidence = sorted(
        {
            (
                series_item.source_id,
                series_item.market_area,
                series_item.currency,
                point.start.isoformat(),
                point.end.isoformat(),
                point.value,
                point.kind.value,
                point.native_resolution_minutes,
            )
            for series_item in series
            for point in series_item.points
        }
    )
    evidence.extend(preferences)
    digest = hashlib.sha256(json.dumps(evidence).encode()).hexdigest()
    return digest


class PriceService:
    """Own cache, due fetching and semantic change detection, independent of providers.

    Refresh calls are serialized. Synchronous timeline/document reads use the
    immutable tuple replaced atomically on the event loop, without locking.
    Each source failure preserves already accepted data.
    Forecasts remain usable only until their original expiry. A changed receipt
    or issue timestamp alone does not request new optimization. The independent
    persistence_lock covers durable acceptance only. The app composition root
    assigns its shared financial-publication barrier before refresh starts.
    """

    def __init__(
        self,
        market_area: str,
        published: MarketPriceSource | None,
        forecast: PriceForecastSource | None,
        store: PriceStore,
        *,
        schedule=None,
        alternative: PriceForecastSource | None = None,
        selection=None,
        extra_forecasts=(),
        clock=None,
    ):
        """Restore typed prices and initialize source-specific retry/periodic state."""
        self.market_area, self.published, self.forecast, self.store = (
            market_area,
            published,
            forecast,
            store,
        )
        self.schedule = schedule or getattr(
            published, "PUBLICATION_SCHEDULE", PublicationSchedule()
        )
        self.alternative, self.selection = alternative, selection
        self.extra_forecasts = tuple(extra_forecasts)
        self.clock = clock
        self.selection_input_version = None
        self._version_cache = None
        self.issues = {}
        self.refresh_logs = {}
        self.series = self._restore_prices(store)
        self.attempts = {}
        self.corrections = set()
        self.forecast_attempts = {}
        self.forecast_clocks = self._restore_refresh_clocks(store)
        previous_forecasts = [
            self._refresh_clock(source).received_at
            for source in self.series
            if source.points[0].kind is PriceKind.FORECAST
        ]
        self.next_forecast_comparison = (
            max(previous_forecasts) + timedelta(hours=FORECAST_COMPARISON_HOURS)
            if selection is not None and previous_forecasts
            else None
        )
        self.retry_at = {}
        self.forecast_failed_since = {}
        self.forecasts_for_planning = lambda: True
        self.last_coverage = None
        self.lock = asyncio.Lock()
        # The composition root replaces this before refresh starts to coordinate durable consumers.
        self.persistence_lock = asyncio.Lock()
        self.events = None
        self.activity_requests = {}

    def _restore_prices(self, store):
        """Recover current-market publications and permitted forecasts from saved evidence."""
        try:
            loaded = store.load()
        except (ValueError, OSError, TypeError, KeyError):
            loaded = ()
            self.issues["cache"] = "cache_unreadable"
        accepted = tuple(
            source_item
            for source_item in loaded
            if self._matches_market(source_item) and self._restore_eligible_source(source_item)
        )
        if any(not self._matches_market(source_item) for source_item in loaded):
            self.issues["cache"] = "cache_identity_mismatch"
        if "cache" in self.issues:
            _LOGGER.warning(
                "Price cache could not be fully restored (%s). Only accepted current-area prices will be used while sources refresh.",
                self.issues["cache"],
            )
        return accepted

    def _restore_refresh_clocks(self, store):
        """Bootstrap legacy schedules from receipts while leaving price validity untouched."""
        try:
            return store.load_refresh_clocks(self.market_area)
        except (AttributeError, ValueError, OSError, TypeError, KeyError):
            return {}

    def _matches_market(self, series):
        """Apply the exact market and currency contract shared by restoration and admission."""
        return (
            series.basis is PriceBasis.MARKET
            and series.market_area == self.market_area
            and series.currency == "EUR"
        )

    def _restore_eligible_source(self, series):
        """Keep publications regardless of forecast preference and filter inactive predictions."""
        return (
            self.selection is None
            or series.source_id in self.selection.sources
            or all(point.kind == PriceKind.PUBLISHED for point in series.points)
        )

    async def fetch_activity(self, source, now, day=None):
        """Record actual requests and keep an asynchronous HA delivery request under one ID."""
        from ..activities.events import Health, Outcome

        if self.events is None:
            return await self._fetch_and_accept(source, now, day)
        owner = self.activity_owner(source)
        title = "Fetch published prices" if day else "Fetch price forecast"
        request_key = owner, day
        identity = self.activity_requests.get(request_key)
        if identity is None:
            identity = await self.events.start(owner, "prices", title)
            self.activity_requests[request_key] = identity
        try:
            candidate = await self._fetch_and_accept(source, now, day)
        except asyncio.CancelledError:
            await self.events.finish(
                identity, Outcome.INTERRUPTED, "Stopped before the price request finished."
            )
            self.activity_requests.pop(request_key, None)
            raise
        except Exception as error:
            await self._failed_fetch(source, now, request_key, error)
            raise
        transport = getattr(source, "last_transport", None)
        detail = f"Adapter: {candidate.source_id}. Market: {self.market_area}. "
        if transport:
            detail += f"Transport: {transport}. "
        if day:
            detail += f"Delivery day: {day.isoformat()}. "
        detail += _activity_coverage(self.timeline(now))
        await self.events.finish(identity, Outcome.COMPLETED, detail, usable=True)
        self.activity_requests.pop(request_key, None)
        self.events.availability(owner, Health.AVAILABLE, detail)
        return candidate

    async def _fetch_and_accept(self, source, now, day):
        """Finish provider I/O before making the candidate visible to tariff readers."""
        candidate = await source.fetch_day(day, now) if day else await source.fetch(now)
        await self._accept(
            candidate, day, remember_anchor=getattr(source, "REFRESH_SCHEDULE", None) is not None
        )
        return candidate

    async def _failed_fetch(self, source, now, request_key, error):
        """Keep a pending HA activity open and close only a terminal fetch failure."""
        from ..activities.events import Health, Outcome

        owner = request_key[0]
        identity = self.activity_requests[request_key]
        timeline = self.timeline(now)
        coverage = _activity_coverage(timeline)
        if isinstance(error, PricesUnavailable) and str(error) == "home_assistant_prices_pending":
            await self.events.update(
                identity,
                f"Waiting for the requested Home Assistant price delivery. Market: {self.market_area}. "
                + coverage,
            )
            self.events.availability(
                owner,
                Health.UNKNOWN,
                "Waiting for the requested Home Assistant price delivery. " + coverage,
            )
            return
        detail = (
            f"Adapter: {getattr(source, 'SOURCE_ID', 'unknown')}. Market: {self.market_area}. "
            + coverage
        )
        await self.events.finish(identity, Outcome.FAILED, detail)
        self.activity_requests.pop(request_key, None)
        self.events.availability(
            owner, Health.DEGRADED if timeline.entries else Health.UNAVAILABLE, detail
        )

    def activity_owner(self, source):
        """Keep failure/recovery episodes independent when the market area changes."""
        return f"prices:{getattr(source, 'SOURCE_ID', 'home_assistant')}:{self.market_area}"

    async def publish_schedule(self, now):
        """Project existing publication, correction and retry clocks without running providers."""
        if not self.events or self.published is None:
            return
        local = now.astimezone(await asyncio.to_thread(getattr, self.schedule, "zone"))
        today = local.date()
        tomorrow = today + timedelta(days=1)
        due = [datetime.combine(tomorrow, self.schedule.publication, local.tzinfo)]
        for day in (today, tomorrow):
            deadline = self._delivery_deadline(day, today, local, now)
            if deadline is not None:
                due.append(deadline)
        self.events.scheduled(
            self.activity_owner(self.published), "prices", "Fetch published prices", min(due)
        )

    def _delivery_deadline(self, day, today, local, now):
        """Report the next existing retry or correction for one delivery day."""
        if not self.complete(day):
            publication = datetime.combine(today, self.schedule.publication, local.tzinfo)
            if day > today and local < publication:
                return publication
            return max(
                self.attempts.get(day, now) + self.schedule.retry, self.retry_at.get(day, now)
            )
        correction = datetime.combine(today, self.schedule.correction, local.tzinfo)
        if day > today and day not in self.corrections and local < correction:
            return correction
        return None

    @property
    def version(self):
        """Reuse the semantic digest of an unchanged immutable cache and effective preferences."""
        series, selection = self.series, self.selection
        preferences = (selection.preferred,) if selection is not None else ()
        stable_preferences = _stable_preferences(preferences)
        if stable_preferences:
            cached = _matching_price_digest(self._version_cache, series, preferences)
            if cached is not None:
                return cached
        digest = _price_digest(series, preferences)
        # Keep only one reusable snapshot. Mutable injected inputs still get a fresh digest.
        stable_series = type(series) is tuple and all(_stable_series(source) for source in series)
        self._version_cache = (
            (series, preferences, digest) if stable_series and stable_preferences else None
        )
        return digest

    def complete(self, day):
        """Check final published coverage of the complete delivery day, not a fixed slot count."""
        start, end = self.schedule.bounds(day)
        sources = tuple(
            series_item
            for series_item in self.series
            if all(point.kind == PriceKind.PUBLISHED for point in series_item.points)
        )
        timeline = combine(
            sources, start, market_area=self.market_area, hours=(end - start).total_seconds() / 3600
        )
        return timeline.status == PriceCoverage.READY

    def timeline(
        self,
        now,
        *,
        hours=PLANNING_HORIZON_HOURS,
        market_area=None,
        currency="EUR",
        allow_stale=False,
        valid_through=None,
    ):
        """Return selected normalized prices. Published values always outrank preferences."""
        if market_area is not None and market_area != self.market_area or currency != "EUR":
            raise ValueError("Price area/currency mismatch")
        options = {
            "market_area": self.market_area,
            "hours": hours,
            "preferred": self.selection.preferred if self.selection else (),
            "allow_stale": allow_stale,
        }
        original = combine(self.series, now, **options)
        if valid_through is None:
            return original
        return _through_publication(self.series, original, valid_through, options)

    def daily_timeline(self, now):
        """Capture immutable source/preference evidence for off-loop calendar-day processing."""
        return partial(
            combine,
            self.series,
            market_area=self.market_area,
            preferred=self.selection.preferred if self.selection else (),
            as_of=now,
        )

    async def _accept(self, candidate, day=None, *, remember_anchor=False):
        """Persist and publish one accepted cache under the app's persistence barrier.

        Provider fetching and candidate validation happen before acquiring this
        lock. The app shares it with financial publication, preventing a retained
        correction from overtaking an evaluation's final price-cursor update.

        Cancellation drains the owned writer before returning. A completed disk
        write may be loaded on restart even when cancellation prevents publishing
        it in memory. No background writer outlives this acceptance operation.
        """
        if not self._matches_market(candidate):
            raise PricesUnavailable("source_identity_mismatch")
        proposed = self._proposed_cache(candidate, day)
        if day is None:
            self._require_retained_forecast_coverage(candidate, proposed)
        clocks = self._refresh_clock_update(candidate) if remember_anchor else None
        options = {"refresh_clocks": (self.market_area, clocks)} if clocks is not None else {}
        async with self.persistence_lock:
            writer = asyncio.create_task(asyncio.to_thread(self.store.save, proposed, **options))
            try:
                await asyncio.shield(writer)
            except asyncio.CancelledError:
                # Shutdown must drain the actual thread before releasing service ownership.
                await asyncio.gather(writer, return_exceptions=True)
                raise
            self.series = proposed
            if clocks is not None:
                self.forecast_clocks = clocks
            self.issues.pop("cache", None)

    def _proposed_cache(self, candidate, day):
        """Retain other valid evidence while replacing one delivery day or forecast."""
        retained = (
            self._retain_other_published_series(candidate, day)
            if day is not None
            else self._retain_other_forecast_series(candidate)
        )
        # Old delivery data stays in immutable archive files, not the live working set.
        proposed = (
            *(
                source_item
                for source_item in retained
                if source_item.points[0].kind is PriceKind.FORECAST
                or source_item.points[-1].end > candidate.received_at
            ),
            candidate,
        )
        if len(proposed) > MAX_PRICE_SERIES:
            raise PricesUnavailable("price_source_limit")
        return proposed

    def _require_retained_forecast_coverage(self, candidate, proposed):
        """Keep still-usable prices when a replacement would cut the current horizon short."""
        now = candidate.received_at
        current = self.timeline(now)
        if not current.entries:
            return
        replacement = combine(proposed, now, market_area=self.market_area)
        if replacement.covered_until < current.covered_until:
            raise PricesUnavailable("forecast_replacement_incomplete")

    def _refresh_clock_update(self, candidate):
        """Keep the regular phase even after a retry or a receipt of identical model data."""
        previous = self._accepted_forecast(candidate.source_id)
        anchor = self._refresh_clock(previous).anchor if previous else candidate.received_at
        clock = ForecastRefreshClock(anchor, candidate.received_at, candidate.version)
        return {**self.forecast_clocks, candidate.source_id: clock}

    def _refresh_clock(self, source):
        """Use only the scheduling record bound to the restored source revision."""
        clock = self.forecast_clocks.get(source.source_id)
        if clock and clock.version == source.version and clock.anchor <= clock.received_at:
            return clock
        return ForecastRefreshClock(source.received_at, source.received_at, source.version)

    def _retain_other_published_series(self, candidate, day):
        """Require complete daylight-aware coverage before replacing one published day."""
        left, right = self.schedule.bounds(day)
        if any(
            point.kind != PriceKind.PUBLISHED or point.start < left or point.end > right
            for point in candidate.points
        ):
            raise PricesUnavailable("invalid_published_day")
        coverage = combine(
            (candidate,),
            left,
            market_area=self.market_area,
            hours=(right - left).total_seconds() / 3600,
        )
        if coverage.status != PriceCoverage.READY:
            raise PricesUnavailable("published_day_incomplete")
        return tuple(
            series_item
            for series_item in self.series
            if series_item.source_id != candidate.source_id
            or not any(left <= point.start < right for point in series_item.points)
        )

    def _retain_other_forecast_series(self, candidate):
        """Keep only other forecasts after validating the submitted series kind."""
        if any(point.kind != PriceKind.FORECAST for point in candidate.points):
            raise PricesUnavailable("invalid_forecast_kind")
        return tuple(item for item in self.series if item.source_id != candidate.source_id)

    async def refresh(self, now):
        """Fetch missing expected days with bounded retries and one correction check.

        Tomorrow is expected after the publication clock. Today's missing prices
        are requested immediately on startup. Forecast requests follow their
        regular cadence unless accepted evidence is nearing expiry. Cached data
        retains its original expiry. Fetch failures do not replace the cache.

        Returns:
            True for changed semantic prices, readiness or usable coverage, including
            expiry between calls. Full rolling-horizon end movement alone is not a
            source change. Expected fetch/storage failures are recorded in issues.
            Unexpected programming errors propagate to the runtime logger.
        """
        async with self.lock:
            before = self.version
            previous_timeline = self.timeline(now)
            previous_coverage = self.last_coverage or self._coverage(previous_timeline)
            await self._refresh_published_prices(now)
            paired = await self._refresh_forecasts(now)
            await self.assess(now, paired, received_through=self._response_time(now))
            current_timeline = self.timeline(now)
            current_coverage = self._coverage(current_timeline)
            if self.last_coverage is None or previous_coverage != current_coverage:
                _LOGGER.info(
                    "Market price coverage: %s. Usable intervals: %d. Only current, unexpired source data is admitted.",
                    current_timeline.status.value.replace("_", " "),
                    len(current_timeline.entries),
                )
            self.last_coverage = current_coverage
            await self.publish_schedule(now)
            if self.events:
                from ..activities.events import Health

                self.events.availability(
                    "prices",
                    Health.AVAILABLE
                    if current_timeline.status == PriceCoverage.READY
                    else Health.DEGRADED
                    if current_timeline.entries
                    else Health.UNAVAILABLE,
                    _activity_coverage(current_timeline),
                )
            return before != self.version or previous_coverage != current_coverage

    async def _refresh_published_prices(self, now):
        """Request expected delivery days and retire their obsolete diagnostics."""
        local = now.astimezone(await asyncio.to_thread(getattr, self.schedule, "zone"))
        today = local.date()
        await self._retire_expired_publications(today)
        self.issues = _today_diagnostics(self.issues, today)
        self.refresh_logs = _today_diagnostics(self.refresh_logs, today)
        days = [today]
        if local.time() >= self.schedule.publication:
            days.append(today + timedelta(days=1))
        for day in days if self.published is not None else ():
            correction = (
                day > today
                and local.time() >= self.schedule.correction
                and day not in self.corrections
            )
            await self._refresh_published_day(now, day, correction)

    async def _retire_expired_publications(self, today):
        """Close pending activities for delivery days no longer polled by this service."""
        for day in tuple(self.attempts):
            if day < today:
                self.attempts.pop(day)
                self.retry_at.pop(day, None)
                self.corrections.discard(day)
        for request_key in tuple(self.activity_requests):
            _, day = request_key
            if day is not None and day < today:
                await self._cancel_publication_activity(
                    request_key,
                    f"The {day.isoformat()} delivery day ended before the requested market prices arrived.",
                )

    async def _cancel_publication_activity(self, request_key, detail):
        """Finish one waiting publication without changing source availability."""
        if self.events is None:
            return

        from ..activities.events import Outcome

        identity = self.activity_requests.get(request_key)
        if identity in self.events.running:
            await self.events.finish(identity, Outcome.CANCELLED, detail)
        self.activity_requests.pop(request_key, None)

    def _publication_retry_due(self, day, now, correction):
        """Admit a scheduled correction even when an earlier missing-day retry was recent."""
        if now < self.retry_at.get(day, now):
            return False
        previous = self.attempts.get(day)
        if previous is None or now - previous >= self.schedule.retry:
            return True
        if not correction:
            return False
        local_previous = previous.astimezone(self.schedule.zone)
        return local_previous.time() < self.schedule.correction

    async def _refresh_published_day(self, now, day, correction):
        """Keep published-day completeness, retry and correction rules together."""
        issue_key = f"published:{day.isoformat()}"
        if self.complete(day) and not correction:
            await self._cancel_publication_activity(
                (self.activity_owner(self.published), day),
                f"Waiting ended. Complete market prices for {day.isoformat()} are already available.",
            )
            self.issues.pop(issue_key, None)
            return
        if not self._publication_retry_due(day, now, correction):
            return
        self.attempts[day] = now
        status = self.refresh_logs.setdefault(
            issue_key,
            BackgroundLog(_LOGGER, f"Published market prices for {day.isoformat()}"),
        )
        try:
            await self.fetch_activity(self.published, now, day)
            if correction and self.complete(day):
                self.corrections.add(day)
            self.issues.pop(issue_key, None)
            self.retry_at.pop(day, None)
            status.success(
                "The complete delivery day is available. Scheduled correction checks remain enabled."
            )
        except (PricesUnavailable, OSError) as error:
            self.issues[issue_key] = str(error)
            self._record_backoff(day, now, error, self.schedule.rate_limit_retry)
            status.exception(
                "Previously accepted prices keep their original expiry. Planning requires usable price coverage.",
                retry_seconds=(
                    self.retry_at.get(day, now + self.schedule.retry) - now
                ).total_seconds(),
                expected=True,
                reason=price_failure_reason(error),
                waiting=str(error)
                in {
                    "published_prices_not_final",
                    "home_assistant_prices_pending",
                    "published_day_incomplete",
                },
            )

    async def _refresh_forecasts(self, now):
        """Poll due forecast sources and collect accepted receipts for assessment."""
        sources = self._forecast_sources()
        if not sources:
            return ()
        due = tuple(self._due_forecasts(sources, now))
        if self.selection is not None and now >= (self.next_forecast_comparison or now):
            self.next_forecast_comparison = now + timedelta(hours=FORECAST_COMPARISON_HOURS)
        paired = []
        for key, source in due:
            candidate = await self._refresh_forecast_source(key, source, now)
            if candidate is not None:
                paired.append(candidate)
        return tuple(paired)

    def _forecast_sources(self):
        """List the configured forecast adapters and their independent request keys."""
        sources = (
            ("forecast", self.forecast),
            ("alternative_forecast", self.alternative),
            *((source.SOURCE_ID, source) for source in self.extra_forecasts),
        )
        return tuple((key, source) for key, source in sources if source is not None)

    def _due_forecasts(self, sources, now):
        """Freeze this poll's due sources before advancing the shared comparison clock."""
        for key, source in sources:
            if now >= self._forecast_due(key, source, now):
                yield key, source

    def _accepted_forecast(self, source_id):
        """Find the admitted result for this specific forecast provider."""
        return next(
            (
                series
                for series in self.series
                if series.source_id == source_id and series.points[0].kind is PriceKind.FORECAST
            ),
            None,
        )

    def _forecast_due(self, key, source, now):
        """Choose the earlier of the regular phase and the next safe recovery attempt."""
        due = self._provider_forecast_due(key, source, now)
        if key not in self.issues and self.next_forecast_comparison is not None:
            due = min(due, self.next_forecast_comparison)
        return max(due, self.retry_at.get(key, due))

    def _provider_forecast_due(self, key, source, now):
        """Apply the configured cadence, retaining comparison-only operation for scripts."""
        accepted = self._accepted_forecast(getattr(source, "SOURCE_ID", None))
        attempted_at = self.forecast_attempts.get(key)
        schedule = getattr(source, "REFRESH_SCHEDULE", None)
        if schedule is None:
            if attempted_at is None:
                return now
            return self._ordinary_forecast_due(key, attempted_at, accepted)
        if self.forecasts_for_planning():
            return self._market_forecast_due(key, accepted, schedule, now)
        return self._standby_forecast_due(key, attempted_at, accepted, now)

    def _standby_forecast_due(self, key, attempted_at, accepted, now):
        """Allow independent comparison collection when script rates own planning."""
        previous = attempted_at or (self._refresh_clock(accepted).received_at if accepted else None)
        if previous is None:
            return now
        hours = FORECAST_STANDBY_RETRY_HOURS if key in self.issues else FORECAST_COMPARISON_HOURS
        return previous + timedelta(hours=hours)

    def _ordinary_forecast_due(self, key, attempted_at, accepted):
        """Keep the ordinary cadence for an injected or not yet classified provider."""
        cadence = (
            timedelta(minutes=FORECAST_FAILURE_RETRY_MINUTES)
            if key in self.issues
            else timedelta(hours=FORECAST_REFRESH_INTERVAL_HOURS)
        )
        if accepted is None or self.issues.get(key) == "price_http_429":
            return attempted_at + cadence
        return _overlap_due(accepted, attempted_at, cadence)

    def _market_forecast_due(self, key, accepted, schedule, now):
        """Keep a stable regular phase and retry within the original freshness window."""
        attempted_at = self.forecast_attempts.get(key)
        if accepted is None:
            return now if attempted_at is None else attempted_at + schedule.retry
        cadence = schedule.cadence
        clock = self._refresh_clock(accepted)
        receipt, anchor = clock.received_at, clock.anchor
        regular = anchor + ((receipt - anchor) // cadence + 1) * cadence
        if accepted.expires_at is None:
            due = regular
        elif accepted.expires_at <= now:
            due = now
        else:
            due = min(regular, _overlap_due(accepted, receipt, cadence))
        if attempted_at is not None:
            due = max(due, attempted_at + schedule.retry)
        return due

    def _response_time(self, started):
        """Use the current provider clock without going backwards from round start."""
        return max(started, self.clock()) if self.clock else started

    def _record_backoff(self, key, now, error, rate_limit_delay):
        """Respect representable Retry-After values from the time of the response."""
        minimum = rate_limit_delay if str(error) == "price_http_429" else timedelta(0)
        delay = max(getattr(error, "retry_after", None) or timedelta(0), minimum)
        received = self._response_time(now)
        try:
            deadline = received + delay
        except OverflowError:
            deadline = received + minimum
        if deadline > received:
            self.retry_at[key] = deadline

    async def _refresh_forecast_source(self, key, source, now):
        """Capture one due source outcome and schedule its existing retry policy."""
        self.forecast_attempts[key] = now
        status = self.refresh_logs.setdefault(
            key,
            BackgroundLog(_LOGGER, f"Price forecast {getattr(source, 'SOURCE_ID', key)}"),
        )
        try:
            candidate = await self.fetch_activity(source, now)
            self.issues.pop(key, None)
            self.retry_at.pop(key, None)
            self.forecast_failed_since.pop(key, None)
            next_refresh = self._forecast_due(key, source, now).astimezone(UTC)
            status.success(
                f"Received {len(candidate.points)} price intervals. "
                f"Next refresh at {next_refresh:%H:%M} UTC."
            )
            return candidate
        except (PricesUnavailable, OSError) as error:
            self.issues[key] = str(error)
            self.forecast_failed_since.setdefault(key, now)
            schedule = getattr(source, "REFRESH_SCHEDULE", None)
            rate_limit_delay = (
                schedule.rate_limit_retry
                if schedule
                else timedelta(minutes=FORECAST_FAILURE_RETRY_MINUTES)
            )
            self._record_backoff(key, now, error, rate_limit_delay)
            status.exception(
                "Previously accepted prices keep their original expiry. Other available sources remain usable.",
                retry_seconds=(self._forecast_due(key, source, now) - now).total_seconds(),
                expected=True,
                reason=price_failure_reason(error),
            )
            return None
        finally:
            if self.events:
                self.events.scheduled(
                    self.activity_owner(source),
                    "prices",
                    "Fetch price forecast",
                    self._forecast_due(key, source, now),
                )

    async def assess(self, now, paired=(), *, received_through=None):
        """Own the comparison writer through completion. Failed storage retains the previous preference."""
        if self.selection is not None:
            day = now.astimezone(UTC).date().isoformat()
            if (
                not paired
                and self.selection_input_version == self.version
                and all(
                    self.selection.states.get(bucket, {}).get("assessed_on") == day
                    for bucket in range(LEAD_BUCKET_COUNT)
                )
            ):
                return
            writer = asyncio.create_task(
                asyncio.to_thread(
                    self.selection.update,
                    self.series,
                    now,
                    tuple(paired),
                    received_through=received_through,
                )
            )
            try:
                self.selection.states = await asyncio.shield(writer)
                self.selection.issue = None
                self.selection_input_version = self.version
                self.issues.pop("selection", None)
                if "selection" in self.refresh_logs:
                    self.refresh_logs["selection"].success(
                        "Price source selection is stored again."
                    )
            except asyncio.CancelledError:
                await asyncio.gather(writer, return_exceptions=True)
                raise
            except OSError as error:
                self.selection.issue = str(error)
                self.issues["selection"] = str(error)
                self.refresh_logs.setdefault(
                    "selection", BackgroundLog(_LOGGER, "Price source selection storage")
                ).exception(
                    "The previous source preference remains active. Check storage availability. A later price refresh will retry.",
                )

    def _coverage(self, timeline):
        """Compare usable prefixes without treating a full rolling horizon's moving end as a new input."""
        return (
            timeline.status,
            None
            if timeline.status in (PriceCoverage.READY, PriceCoverage.UNAVAILABLE)
            else timeline.covered_until,
        )

    def forecast_notices(self, now, *, show_planning=True):
        """Report stale inputs used for planning and individual prolonged provider outages."""
        planning = self.timeline(now, allow_stale=True)
        notices = []
        if show_planning and planning.stale_sources:
            notices.append(
                Notification(
                    "prices:stale-planning",
                    "market_price_forecast_stale",
                    NoticeText(
                        "Planning with older price forecasts",
                        f"Recent forecasts are missing for part of the horizon. Planning can use older prices from {', '.join(planning.stale_sources)} while refresh retries.",
                        "Check planning inputs",
                        "/overview",
                        "info",
                    ),
                )
            )
        for key, source in self._forecast_sources():
            source_id = getattr(source, "SOURCE_ID", key)
            accepted = self._accepted_forecast(source_id)
            since = accepted.expires_at if accepted else self.forecast_failed_since.get(key)
            if since is None or now - since < FORECAST_OUTAGE_NOTICE:
                continue
            notices.append(
                Notification(
                    f"prices:forecast-outage:{source_id}",
                    "market_price_forecast_unavailable",
                    NoticeText(
                        "Price forecast source unavailable",
                        f"No current forecast has been available from {source_id} for at least 24 hours. Planning can continue wherever prices from other sources are available.",
                        "Check planning inputs",
                        "/overview",
                    ),
                    since=since,
                )
            )
        return tuple(notices)

    def document(self, now):
        """Expose source-neutral readiness, provenance and coverage to the local API."""
        timeline = self.timeline(now)
        document = {
            "version": self.version,
            "status": timeline.status,
            "market_area": self.market_area,
            "currency": "EUR",
            "requested_until": timeline.requested_end.isoformat(),
            "covered_until": timeline.covered_until.isoformat(),
            "issues": dict(self.issues),
            "planning_stale_sources": self.timeline(now, allow_stale=True).stale_sources,
            "entries": [asdict(price_entry) for price_entry in timeline.entries],
            "forecast_selection": self.selection_document(now),
            "source_status": [
                {
                    "source_id": source.source_id,
                    "issued_at": source.issued_at,
                    "received_at": source.received_at,
                    "covered_until": source.points[-1].end,
                    "available": (source.expires_at is None or source.expires_at > now)
                    and source.points[-1].end > now,
                }
                for source in self.series
                if any(point.kind == PriceKind.FORECAST for point in source.points)
            ],
            "source_preferences": {
                "available_sources": list(getattr(self.selection, "sources", ())),
                "source_horizons_hours": dict(getattr(self.selection, "source_horizons", {})),
                "preferences": list(getattr(self.selection, "active_manual", ())),
                "stored_preferences": list(getattr(self.selection, "manual", ())),
                "configuration_version": getattr(self.selection, "configuration_version", None),
            },
            "selection_policy": {
                "planning_horizon_hours": PLANNING_HORIZON_HOURS,
                "price_coverage_hours": PRICE_COVERAGE_HOURS,
                "relative_improvement": MIN_RELATIVE_MAE_IMPROVEMENT,
                "absolute_improvement_eur_per_kwh": MIN_ABSOLUTE_MAE_IMPROVEMENT_EUR_PER_KWH,
                "consecutive_days": REQUIRED_CONSECUTIVE_ASSESSMENTS,
                "window_days": MAE_WINDOW_DAYS,
                "minimum_days": MIN_SETTLED_DAYS,
                "minimum_hours": MIN_MATCHED_HOURS,
            },
        }
        return json.loads(json.dumps(document, default=lambda value: value.isoformat()))

    def supports_identity(self, market_area, currency):
        """A fixed-area injected service accepts only its original normalized identity."""
        return (market_area, currency) == (self.market_area, "EUR")

    def selection_document(self, now):
        """Explain preference versus actual use per lead bucket, including safe fallback."""
        extended = self.timeline(now, hours=PRICE_COVERAGE_HOURS)
        rows = []
        for bucket in range(LEAD_BUCKET_COUNT):
            left, right = (
                now + timedelta(hours=LEAD_BUCKET_HOURS * bucket),
                now + timedelta(hours=LEAD_BUCKET_HOURS * (bucket + 1)),
            )
            used, published = _selection_coverage(extended.entries, left, right)
            state = dict(self.selection.state(bucket)) if self.selection else {}
            preferred = self.selection.preferred[bucket] if self.selection else None
            reason = _selection_usage_reason(used, published, preferred, state)
            rows.append(
                {
                    **state,
                    "lead_start_hours": bucket * LEAD_BUCKET_HOURS,
                    "lead_end_hours": (bucket + 1) * LEAD_BUCKET_HOURS,
                    "preferred_source": preferred,
                    "primary_source": state.get("primary_source", self.selection.primary)
                    if self.selection
                    else None,
                    "alternative_source": state.get(
                        "alternative_source", self.selection.alternative
                    )
                    if self.selection
                    else None,
                    "active_sources": used,
                    "published_prices_used": published,
                    "usage_reason": reason,
                    "selection_issue": self.selection.issue if self.selection else None,
                }
            )
        return rows
