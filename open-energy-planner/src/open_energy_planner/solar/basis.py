"""Solar forecast admission and immutable archived provenance."""

from dataclasses import dataclass
from datetime import datetime, timedelta

from open_energy_planner.installation.forecast_policy import FORECAST_MAX_AGE_MINUTES
from open_energy_planner.installation.location import SiteLocation

from .calculation.model import SolarConfiguration, SolarForecast


def forecast_usable(
    configuration: SolarConfiguration,
    forecast: SolarForecast | None,
    location: SiteLocation | None,
    now: datetime,
) -> bool:
    """Admit configured PV only with matching configuration/site and a current forecast.

    The validation boundary is inclusive and the thirty-minute expiry is exclusive.
    An explicit installation without PV needs no solar forecast.
    The installation compiler separately checks interval energy coverage.
    """
    return not configuration.sources or (
        (deadline := matching_forecast_deadline(configuration, forecast, location, now)) is not None
        and now < deadline
    )


def matching_forecast_deadline(
    configuration: SolarConfiguration,
    forecast: SolarForecast | None,
    location: SiteLocation | None,
    now: datetime,
) -> datetime | None:
    """Return the planning deadline of a forecast issued for this installation."""
    if not (
        forecast is not None
        and forecast.configuration_version == configuration.version
        and forecast.location == location
        and forecast.issued_at <= now
        and forecast.freshness_at <= now
    ):
        return None
    return solar_forecast_deadline(forecast)


def solar_forecast_deadline(forecast: SolarForecast) -> datetime:
    """Apply the earlier of the forecast age limit and the provider deadline."""
    deadline = forecast.freshness_at + timedelta(minutes=FORECAST_MAX_AGE_MINUTES)
    return min(deadline, forecast.valid_until) if forecast.valid_until is not None else deadline


@dataclass(frozen=True)
class SolarEvidence:
    """Retain exact per-source solar forecast and measurement/configuration references in plans."""

    forecast_version: str
    configuration_version: str
    weather_version: str
    source_ids: tuple[str, ...]
    model: str
    quality: str
