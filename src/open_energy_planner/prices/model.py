"""Immutable market-price contracts. No HTTP, provider payloads or retail formulas."""

import hashlib
import json
from bisect import bisect_right
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from functools import cached_property
from itertools import islice, pairwise
from math import isfinite
from typing import Protocol

from open_energy_planner.core.units import SECONDS_PER_HOUR

from ..planning_policy import FINE_INTERVAL_MINUTES, PLANNING_HORIZON_HOURS
from .policy import FORECAST_STALE_GRACE, LEAD_BUCKET_HOURS

MAX_PRICE_POINTS = 512
MAX_PRICE_SERIES = 8
MIN_PRICE_INTERVAL = timedelta(minutes=15)


def aware(value: datetime) -> datetime:
    """Require an aware timestamp and canonicalize equal instants to UTC for stable archives."""
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Price timestamps require a timezone")
    return value.astimezone(UTC)


class PriceBasis(StrEnum):
    """Distinguish a wholesale quote from a complete import/export tariff."""

    MARKET = "market"
    EFFECTIVE = "effective"


class PriceKind(StrEnum):
    """Distinguish final published wholesale prices from uncertain model forecasts."""

    PUBLISHED = "published"
    FORECAST = "forecast"


class PriceCoverage(StrEnum):
    """Classify the contiguous usable price prefix without changing API wire values."""

    READY = "ready"
    SHORTENED_HORIZON = "shortened_horizon"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class PricePoint:
    """A half-open price interval in currency/kWh, preserving original resolution.

    Negative prices are valid. Missing/non-finite values are not zero. Retail
    taxes, fees, compensation and bonuses belong to the contract calculation.
    """

    start: datetime
    end: datetime
    value: float
    kind: PriceKind
    native_resolution_minutes: int
    export_value: float | None = None

    def __post_init__(self):
        """Reject malformed time, value, classification and resolution metadata."""
        object.__setattr__(self, "start", aware(self.start))
        object.__setattr__(self, "end", aware(self.end))
        if self.end - self.start < MIN_PRICE_INTERVAL:
            raise ValueError("Invalid price interval")
        _validate_point_metadata(self.value, self.kind, self.native_resolution_minutes)
        object.__setattr__(self, "value", float(self.value))
        if self.export_value is not None:
            _validate_point_metadata(self.export_value, self.kind, self.native_resolution_minutes)
            object.__setattr__(self, "export_value", float(self.export_value))


def _validate_point_metadata(value, kind, resolution):
    """Check finite price values independently from their origin and native resolution."""
    if type(value) not in (int, float) or not isfinite(value):
        raise ValueError("Invalid price interval")
    if not isinstance(kind, PriceKind) or type(resolution) is not int or resolution <= 0:
        raise ValueError("Invalid price interval")


@dataclass(frozen=True)
class PriceSeries:
    """Freeze one normalized response with area, currency and issue/receipt provenance.

    Gaps are permitted and remain explicit during composition. Overlaps within
    a response are rejected. Provider issue time may be unknown, never fabricated.
    Forecast expiry is independent of horizon and repeated receipt time.
    """

    source_id: str
    market_area: str
    currency: str
    received_at: datetime
    issued_at: datetime | None
    expires_at: datetime | None
    points: tuple[PricePoint, ...]
    basis: PriceBasis = PriceBasis.MARKET

    def __post_init__(self):
        """Validate immutable ordered content and source/temporal identity."""
        object.__setattr__(self, "received_at", aware(self.received_at))
        for name in ("issued_at", "expires_at"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, aware(value))
        if self.issued_at is not None and self.issued_at > self.received_at:
            raise ValueError("Price issue time is in the future")
        if not all(
            isinstance(value_item, str) and value_item.strip()
            for value_item in (self.source_id, self.market_area, self.currency)
        ):
            raise ValueError("Price identity is required")
        self._validate_points()
        self._validate_basis()

    def _validate_basis(self):
        """Require exactly one export price for each effective import price."""
        if not isinstance(self.basis, PriceBasis) or any(
            (point.export_value is not None) != (self.basis is PriceBasis.EFFECTIVE)
            for point in self.points
        ):
            raise ValueError("Price basis does not match the import/export values")

    def _validate_points(self):
        """Check the immutable bounded interval collection before building its archive identity."""
        if not isinstance(self.points, tuple) or not 1 <= len(self.points) <= MAX_PRICE_POINTS:
            raise ValueError("A price series requires between one and 512 immutable points")
        if not all(isinstance(point, PricePoint) for point in self.points):
            raise TypeError("Expected typed price points")
        if any(
            point_item.end > next_point.start
            for point_item, next_point in zip(self.points, self.points[1:])
        ):
            raise ValueError("Price intervals overlap or are unordered")

    def document(self):
        """Encode a series while preserving the original wholesale archive format."""
        body = asdict(self)
        if self.basis is PriceBasis.MARKET:
            body.pop("basis")
            for point in body["points"]:
                point.pop("export_value")
        return body

    @cached_property
    def version(self) -> str:
        """Identify exact source content/issue metadata without receipt-time churn."""
        body = self.document()
        body.pop("received_at")
        return hashlib.sha256(json.dumps(body, default=str, sort_keys=True).encode()).hexdigest()

    def timeline(self, now, *, hours, market_area, currency, allow_stale=False):
        """Compose a selected single source through the shared price timeline."""
        return combine(
            (self,),
            now,
            market_area=market_area,
            currency=currency,
            hours=hours,
            allow_stale=allow_stale,
        )

    @cached_property
    def _point_ends(self):
        """Index ordered native intervals once per immutable source response."""
        return tuple(point.end for point in self.points)

    def overlapping_points(self, start, end):
        """Yield native intervals intersecting an aware half-open delivery range."""
        first = bisect_right(self._point_ends, start)
        for index in range(first, len(self.points)):
            point = self.points[index]
            if point.start >= end:
                break
            yield point


class PricesUnavailable(ValueError):
    """A bounded source/readiness failure. No replacement price is invented."""

    def __init__(self, reason, *, retry_after=None):
        """Keep provider-directed backoff separate from the public error code."""
        super().__init__(reason)
        self.retry_after = retry_after


class MarketPriceSource(Protocol):
    """Fetch normalized final prices for a delivery date without exposing provider JSON."""

    async def fetch_day(self, day: date, now: datetime) -> PriceSeries:
        """Return available final delivery intervals or raise PricesUnavailable."""
        ...


class PriceForecastSource(Protocol):
    """Fetch an independent forecast covering the still-unpublished horizon."""

    HORIZON_HOURS: int

    async def fetch(self, now: datetime) -> PriceSeries:
        """Return normalized forecast intervals with bounded freshness."""
        ...


@dataclass(frozen=True)
class PriceSlice:
    """A composed interval retaining source version, price kind and native granularity."""

    start: datetime
    end: datetime
    value: float
    kind: PriceKind
    native_resolution_minutes: int
    source_id: str
    source_version: str
    export_value: float | None = None


@dataclass(frozen=True)
class PriceTimeline:
    """A contiguous usable prefix. Missing coverage is an explicit shortened horizon."""

    start: datetime
    requested_end: datetime
    market_area: str
    currency: str
    entries: tuple[PriceSlice, ...]
    stale_sources: tuple[str, ...] = ()
    avoided_expiring_sources: tuple[str, ...] = ()

    @property
    def covered_until(self) -> datetime:
        """Return the first unavailable instant, including an immediate start gap."""
        return self.entries[-1].end if self.entries else self.start

    @property
    def status(self) -> PriceCoverage:
        """Expose full, shortened or unavailable coverage without substituting zero."""
        if not self.entries:
            return PriceCoverage.UNAVAILABLE
        return (
            PriceCoverage.READY
            if self.covered_until == self.requested_end
            else PriceCoverage.SHORTENED_HORIZON
        )


def _quarter_start(instant):
    """Locate the UTC quarter that owns an exact source or horizon boundary."""
    return instant.replace(
        minute=instant.minute // FINE_INTERVAL_MINUTES * FINE_INTERVAL_MINUTES,
        second=0,
        microsecond=0,
    )


def price_deadline(source, as_of, *, allow_stale=False):
    """Apply the one-day fallback only to already expired market predictions."""
    expiry = source.expires_at
    if (
        allow_stale
        and expiry is not None
        and expiry <= as_of
        and source.basis is PriceBasis.MARKET
        and source.points[0].kind is PriceKind.FORECAST
    ):
        return expiry + FORECAST_STALE_GRACE
    return expiry


def _admitted_series(sources, market, as_of, *, allow_stale):
    """Validate every source and retain only prices admitted at the cutoff."""
    for source in sources:
        if (source.market_area, source.currency) != market:
            raise ValueError("Price area/currency mismatch")
        expiry = price_deadline(source, as_of, allow_stale=allow_stale)
        if expiry is None or expiry > as_of:
            yield source


def _composition_boundaries(sources, window):
    """Collect native overlap boundaries and UTC quarter boundaries separately from source ranking."""
    start, end = window
    starts = {}
    boundaries = {start, end}
    quarter_duration = timedelta(minutes=FINE_INTERVAL_MINUTES)
    quarter = _quarter_start(start) + quarter_duration
    while quarter < end:
        boundaries.add(quarter)
        quarter += quarter_duration
    for source_index, source in enumerate(sources):
        for point in source.overlapping_points(start, end):
            left, right = max(start, point.start), min(end, point.end)
            boundaries.update((left, right))
            starts.setdefault(left, []).append((source_index, point, source))
    return sorted(boundaries), starts


def _lead_preference(preferred, instant, as_of):
    """Apply lead preferences at UTC quarter boundaries, including clipped and off-grid pieces."""
    if not preferred:
        return None
    lead_seconds = (_quarter_start(instant) - as_of).total_seconds()
    bucket = int(lead_seconds // (LEAD_BUCKET_HOURS * SECONDS_PER_HOUR))
    return preferred[min(max(0, bucket), len(preferred) - 1)]


def _price_slices(boundaries, starts, preferred, as_of):
    """Yield the highest-ranked price per subinterval until the first gap."""
    active = {}
    for left, right in pairwise(boundaries):
        # Ordered non-overlapping series have at most one active point each.
        # Scan only the bounded source set, not every point at every boundary.
        active = {key: value for key, value in active.items() if value[0].end > left}
        for source_index, point, source in starts.get(left, ()):
            active[source_index] = (point, source)
        if not active:
            break
        preferred_source = _lead_preference(preferred, left, as_of)
        point, source = max(
            active.values(),
            key=lambda pair: (
                pair[0].kind == PriceKind.PUBLISHED,
                pair[1].expires_at is None or pair[1].expires_at > as_of,
                pair[1].source_id == preferred_source,
                pair[1].issued_at or pair[1].received_at,
                pair[1].source_id,
            ),
        )
        yield PriceSlice(
            left,
            right,
            point.value,
            point.kind,
            point.native_resolution_minutes,
            source.source_id,
            source.version,
            point.export_value,
        )


def combine(
    series: Iterable[PriceSeries],
    start: datetime,
    *,
    market_area: str,
    currency: str = "EUR",
    hours: float = PLANNING_HORIZON_HOURS,
    preferred: tuple[str | None, ...] = (),
    as_of: datetime | None = None,
    allow_stale: bool = False,
) -> PriceTimeline:
    """Prefer published prices per subinterval and stop at the first uncovered gap.

    Project selected rates onto UTC quarters without changing their native
    resolution metadata. Repeat hourly prices without interpolation. Partial
    horizon edges and exact source boundaries remain explicit. Never average
    away published quarter-hour evidence. Control resolution belongs to planning.
    Explicit planning fallback can fill gaps with bounded stale market data.
    Historical and other regular callers exclude expired forecasts.
    At most eight ordered series of 512 points are admitted. A boundary sweep
    scans at most one active point per source, costing O(P log P + P*S) for
    P points and S sources. Source intervals must be at least 15 minutes.

    Args:
        series: Normalized source responses for the same area and currency.
        start: Aware planning instant. Source expiry is checked against this instant,
            independently of the future delivery horizon.
        market_area: Internal market area identity.
        currency: Required wholesale currency. Values are currency/kWh.
        hours: Positive floating-point horizon length in hours, including DST days.
        preferred: Optional forecast source IDs per successive 24-hour lead bucket.
            Missing/expired preferred coverage falls back to another usable source.
        as_of: Optional source-admission clock for full-day retrospective projection.
            Expiry and forecast lead buckets use this clock instead of the delivery start.

    Published prices win, followed by newer issue time (receipt when unknown),
    then source ID for deterministic ties. ValueError rejects non-positive
    horizons, naive timestamps and mismatched area/currency.
    """
    start = aware(start)
    as_of = aware(as_of) if as_of is not None else start
    end = start + timedelta(hours=hours)
    if hours <= 0:
        raise ValueError("Positive horizon required")
    sources = tuple(islice(series, MAX_PRICE_SERIES + 1))
    if len(sources) > MAX_PRICE_SERIES:
        raise ValueError("Too many price sources")
    if len({source.basis for source in sources}) > 1:
        raise ValueError("Wholesale prices and effective tariffs cannot be mixed")
    admitted = _admitted_series(sources, (market_area, currency), as_of, allow_stale=allow_stale)
    boundaries, starts = _composition_boundaries(admitted, (start, end))
    entries = tuple(_price_slices(boundaries, starts, preferred, as_of))
    used = {entry.source_version for entry in entries}
    stale = tuple(
        sorted(
            {
                source.source_id
                for source in sources
                if source.version in used
                and source.expires_at is not None
                and source.expires_at <= as_of
            }
        )
    )
    return PriceTimeline(start, end, market_area, currency, entries, stale)
