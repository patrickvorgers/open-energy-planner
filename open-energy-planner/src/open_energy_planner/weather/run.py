"""Frozen original forecast runs with separate simulation, initialization and receipt clocks."""

from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import cached_property

from open_energy_planner.planning_policy import PLANNING_HORIZON_HOURS

from .model import WeatherHour, aware, version

FORECAST_WEATHER_MODEL = "ecmwf_ifs"
FORECAST_WEATHER_POLICY = "ecmwf-ifs-frozen-original-runs-v1"
DEFAULT_FORECAST_ORIGIN_DELAY_HOURS = 24
MAX_FORECAST_RUN_HOURS = 120
MAX_LIVE_RUN_AGE_HOURS = 24
FORECAST_RUN_RESPONSE_HOURS = 96
SINGLE_RUNS_URL = "https://single-runs-api.open-meteo.com/v1/forecast"
HOUR = timedelta(hours=1)
RUN_CYCLE_HOURS = 6


_INVALID_RUN_IDENTITY = "Invalid frozen solar forecast identity"
_INCOMPLETE_RUN_HORIZON = "Incomplete frozen solar forecast horizon"


def _is_whole_hour(instant):
    return instant.minute == instant.second == instant.microsecond == 0


def valid_run_initialization(initialized):
    """Use the same UTC provider run grid for network queries and frozen archives."""
    return initialized.hour % RUN_CYCLE_HOURS == 0 and _is_whole_hour(initialized)


def _validate_run_clocks(initialized, received, origin, available):
    """Require aligned initialization and origin with consistent receipt and publication times."""
    if not valid_run_initialization(initialized) or not _is_whole_hour(origin):
        raise ValueError(_INVALID_RUN_IDENTITY)
    if received < initialized or origin < initialized:
        raise ValueError(_INVALID_RUN_IDENTITY)
    if available is not None and not initialized <= available <= received:
        raise ValueError(_INVALID_RUN_IDENTITY)


def _validate_run_horizon(hours, origin, received):
    """Require ordered hours from the same receipt and complete planning coverage."""
    if not 1 <= len(hours) <= MAX_FORECAST_RUN_HOURS:
        raise ValueError(_INCOMPLETE_RUN_HORIZON)
    for index, row in enumerate(hours):
        if not isinstance(row, WeatherHour) or (index > 0 and row.start <= hours[index - 1].start):
            raise ValueError(_INCOMPLETE_RUN_HORIZON)
        if row.received_at != received:
            raise ValueError(_INCOMPLETE_RUN_HORIZON)
    present = {row.start for row in hours}
    if any(origin + index * HOUR not in present for index in range(PLANNING_HORIZON_HOURS + 1)):
        raise ValueError(_INCOMPLETE_RUN_HORIZON)


@dataclass(frozen=True, kw_only=True)
class ForecastWeatherRun:
    """Retain one exact forecast run without pretending retrieval occurred in the past.

    The default origin is an explicit simulation assumption, not a provider
    publication timestamp. Every planning hour and its final interpolation
    neighbor must be complete. Unknown actual publication remains None.
    """

    initialized_at: datetime
    received_at: datetime
    location_version: str
    hours: tuple[WeatherHour, ...]
    model: str = FORECAST_WEATHER_MODEL
    forecast_origin: datetime | None = None
    available_at: datetime | None = None
    policy_version: str = FORECAST_WEATHER_POLICY

    def __post_init__(self):
        """Validate frozen model/site identity, real receipt clocks and full normalized UTC coverage."""
        initialized = aware(self.initialized_at).astimezone(UTC)
        received = aware(self.received_at).astimezone(UTC)
        origin = (
            aware(self.forecast_origin).astimezone(UTC)
            if self.forecast_origin is not None
            else initialized + timedelta(hours=DEFAULT_FORECAST_ORIGIN_DELAY_HOURS)
        )
        available = (
            aware(self.available_at).astimezone(UTC) if self.available_at is not None else None
        )
        if self.model != FORECAST_WEATHER_MODEL or self.policy_version != FORECAST_WEATHER_POLICY:
            raise ValueError(_INVALID_RUN_IDENTITY)
        _validate_run_clocks(initialized, received, origin, available)
        if (
            not isinstance(self.location_version, str)
            or len(self.location_version) != 64
            or any(character not in "0123456789abcdef" for character in self.location_version)
        ):
            raise ValueError(_INVALID_RUN_IDENTITY)
        hours = tuple(self.hours)
        _validate_run_horizon(hours, origin, received)
        object.__setattr__(self, "initialized_at", initialized)
        object.__setattr__(self, "received_at", received)
        object.__setattr__(self, "forecast_origin", origin)
        object.__setattr__(self, "available_at", available)
        object.__setattr__(self, "hours", hours)

    def as_original(self):
        """Use the default simulation origin and retain the cached version of an original run."""
        default_origin = self.initialized_at + timedelta(hours=DEFAULT_FORECAST_ORIGIN_DELAY_HOURS)
        if self.forecast_origin == default_origin:
            return self
        return replace(self, forecast_origin=None)

    @cached_property
    def version(self):
        """Identify original values and all independent provenance clocks without mutable cache pointers."""
        return version(asdict(self))
