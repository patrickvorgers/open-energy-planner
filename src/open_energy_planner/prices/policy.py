"""Named price-fetch and forecast-selection policy values, in explicit units."""

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from functools import cached_property
from math import ceil
from zoneinfo import ZoneInfo

from ..core.refresh import OVERLAP_RETRY
from ..planning_policy import PRICE_COVERAGE_HOURS

MIN_RELATIVE_MAE_IMPROVEMENT = 0.10
MIN_ABSOLUTE_MAE_IMPROVEMENT_EUR_PER_KWH = 0.001
REQUIRED_CONSECUTIVE_ASSESSMENTS = 3
MAE_WINDOW_DAYS = 30
MIN_SETTLED_DAYS = 7
MIN_MATCHED_HOURS = 168
LEAD_BUCKET_HOURS = 24
LEAD_BUCKET_COUNT = ceil(PRICE_COVERAGE_HOURS / LEAD_BUCKET_HOURS)
FORECAST_REFRESH_INTERVAL_HOURS = 1
FORECAST_COMPARISON_HOURS = 12
FORECAST_STANDBY_RETRY_HOURS = 2
FORECAST_STALE_GRACE = timedelta(days=1)
FORECAST_OUTAGE_NOTICE = timedelta(days=1)
FORECAST_FAILURE_RETRY_MINUTES = 30
PUBLISHED_RETRY_MINUTES = 10
MAX_COMPARISON_INTERVAL_HOURS = 24
MAE_THRESHOLD_TOLERANCE = 1e-12


@dataclass(frozen=True)
class ForecastRefreshClock:
    """Bind the schedule phase and latest receipt to the accepted immutable version."""

    anchor: datetime
    received_at: datetime
    version: str


@dataclass(frozen=True)
class ForecastRefreshSchedule:
    """Declare a provider's regular polling interval and recovery delays."""

    cadence: timedelta
    retry: timedelta = OVERLAP_RETRY
    rate_limit_retry: timedelta = timedelta(minutes=FORECAST_FAILURE_RETRY_MINUTES)


@dataclass(frozen=True)
class PublicationSchedule:
    """Automatic source policy. The application does not know a provider's clock."""

    timezone: str = "Europe/Amsterdam"
    publication: time = time(13, 5)
    correction: time = time(16, 5)
    retry: timedelta = timedelta(minutes=PUBLISHED_RETRY_MINUTES)
    rate_limit_retry: timedelta = timedelta(minutes=FORECAST_FAILURE_RETRY_MINUTES)

    @cached_property
    def zone(self):
        """Retain the timezone for synchronous reads after the async service has prepared it."""
        return ZoneInfo(self.timezone)

    def bounds(self, day):
        """Return UTC delivery-day bounds, including 23/25-hour daylight-saving days."""
        zone = self.zone
        return (
            datetime.combine(day, time(), zone).astimezone(UTC),
            datetime.combine(day + timedelta(days=1), time(), zone).astimezone(UTC),
        )
