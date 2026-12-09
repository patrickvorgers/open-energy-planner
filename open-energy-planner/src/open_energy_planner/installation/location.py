"""Immutable installation location supplied by the Home Assistant boundary."""

import re
from dataclasses import dataclass
from math import isfinite
from zoneinfo import ZoneInfo

MAX_LATITUDE_DEGREES = 90
MAX_LONGITUDE_DEGREES = 180


@dataclass(frozen=True)
class SiteLocation:
    """Preserve configured coordinates/timezone used for a plan's local solar calculations."""

    latitude: float
    longitude: float
    timezone: str

    def __post_init__(self):
        """Reject missing, non-finite, boolean or out-of-range location metadata."""
        if any(
            type(value) not in (int, float) or not isfinite(value)
            for value in (self.latitude, self.longitude)
        ):
            raise ValueError("Location requires finite coordinates")
        if (
            not -MAX_LATITUDE_DEGREES <= self.latitude <= MAX_LATITUDE_DEGREES
            or not -MAX_LONGITUDE_DEGREES <= self.longitude <= MAX_LONGITUDE_DEGREES
        ):
            raise ValueError("Location coordinates are outside Earth bounds")
        if not isinstance(self.timezone, str):
            raise TypeError("Location requires a timezone")
        ZoneInfo(self.timezone)


MAX_PLACE_NAME = 160


def valid_country(country):
    """Require the two-letter country code supplied by HA."""
    return isinstance(country, str) and re.fullmatch(r"[A-Z]{2}", country) is not None


@dataclass(frozen=True)
class ReferencePlace(SiteLocation):
    """A named place selected for a calculation, rather than the physical installation."""

    name: str
    country: str
    region: str = ""

    def __post_init__(self):
        """Validate saved places and provider results with the same rules."""
        super().__post_init__()
        if not valid_country(self.country):
            raise ValueError("Reference location requires a country")
        if not isinstance(self.name, str) or not 1 <= len(self.name.strip()) <= MAX_PLACE_NAME:
            raise ValueError("Reference location requires a place name")
        if not isinstance(self.region, str) or len(self.region) > MAX_PLACE_NAME:
            raise ValueError("Invalid reference location region")
