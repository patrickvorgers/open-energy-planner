"""Reduce battery terminal ratings during one daily local time window."""

import re
from dataclasses import dataclass
from math import floor
from zoneinfo import ZoneInfo

from open_energy_planner.solar.calculation.model import number

BATTERY_OVERRIDE_SUFFIX = ".power_schedule_override"
BATTERY_OVERRIDE_ENTITY = re.compile(r"(?:binary_sensor|input_boolean|switch)\.[a-z0-9_]+")


def battery_override_key(key):
    """Identify the optional binary override role for an installed battery."""
    return key.startswith("battery.") and key.endswith(BATTERY_OVERRIDE_SUFFIX)


@dataclass(frozen=True)
class BatteryPowerSchedule:
    """Store local quarter-hour boundaries and optional direction-specific caps."""

    start_minute: int
    end_minute: int
    charge_limit_w: float | None = None
    discharge_limit_w: float | None = None
    override_entity: str | None = None

    def __post_init__(self):
        """Reject ambiguous boundaries and schedules without a power limit."""
        if (
            any(
                type(value) is not int or not 0 <= value < 1440 or value % 15
                for value in (self.start_minute, self.end_minute)
            )
            or self.start_minute == self.end_minute
        ):
            raise ValueError("Battery power schedule requires distinct quarter-hour boundaries")
        if self.override_entity is not None and (
            not isinstance(self.override_entity, str)
            or len(self.override_entity) > 127
            or not BATTERY_OVERRIDE_ENTITY.fullmatch(self.override_entity)
        ):
            raise ValueError("Select a Home Assistant on/off entity for the battery power schedule")
        if self.charge_limit_w is None and self.discharge_limit_w is None:
            raise ValueError("Battery power schedule requires a charge or discharge limit")

    def validate_ratings(self, charge_w, discharge_w):
        """A temporary limit may only reduce its configured terminal rating."""
        for limit, rating in (
            (self.charge_limit_w, charge_w),
            (self.discharge_limit_w, discharge_w),
        ):
            if limit is not None:
                number(limit, 0, rating)

    def contains(self, instant, timezone):
        """Evaluate both occurrences of a repeated local time in the same way."""
        local = instant.astimezone(ZoneInfo(timezone))
        minute = local.hour * 60 + local.minute
        start, end = self.start_minute, self.end_minute
        if start < end:
            return start <= minute < end
        return minute >= start or minute < end

    def limits(self, charge_w, discharge_w):
        """Keep unset directions at the base rating and cap whole-watt commands."""
        return (
            charge_w if self.charge_limit_w is None else floor(self.charge_limit_w),
            discharge_w if self.discharge_limit_w is None else floor(self.discharge_limit_w),
        )
