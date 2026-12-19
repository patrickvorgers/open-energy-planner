"""Resolve local bonus payment strategies independently of rates and counters."""

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from functools import lru_cache, partial
from re import compile as compile_pattern
from zoneinfo import ZoneInfo

from astral import Observer
from astral.sun import daylight

from ..installation.location import ReferencePlace
from ..planning_policy import PLANNING_HORIZON_HOURS
from ..prices.model import aware

SOLAR_EVENT_CACHE_ENTRIES = 256
BONUS_WINDOW_RESOLUTION = timedelta(minutes=1)
MONTHS_PER_YEAR = 12
OFFSET_SCAN_STEP = timedelta(hours=1)
TRANSITION_PRECISION = timedelta(microseconds=1)

CLOCK_MINUTE = compile_pattern(r"[0-9]{2}:[0-9]{2}")


@lru_cache(maxsize=SOLAR_EVENT_CACHE_ENTRIES)
def solar_window(latitude, longitude, day, timezone):
    """Cache full eligible daylight minutes. Round sunrise up and sunset down.

    Calculation and display share whole-minute boundaries. Do not pay a bonus
    before sunrise or after sunset. Missing polar events remain unsupported.
    """
    sunrise, sunset = daylight(Observer(latitude, longitude), day, ZoneInfo(timezone))
    start = sunrise.replace(second=0, microsecond=0)
    if start < sunrise:
        start += BONUS_WINDOW_RESOLUTION
    return start, sunset.replace(second=0, microsecond=0)


@dataclass(frozen=True)
class ClockWindow:
    """One half-open local clock range, anchored to its opening date."""

    start_time: str
    end_time: str

    def __post_init__(self):
        """Reject incomplete, equal or non-HH:MM clock endpoints."""
        for value in (self.start_time, self.end_time):
            if not isinstance(value, str) or CLOCK_MINUTE.fullmatch(value) is None:
                raise ValueError("Clock windows require HH:MM")
            time.fromisoformat(value)
        if self.start_time == self.end_time:
            raise ValueError("Invalid clock window")


@dataclass(frozen=True)
class BonusWindow:
    """Own eligibility and boundary discovery for every payment-window strategy.

    Monthly schedules contain exactly twelve January-to-December ranges. None
    disables a month. Overnight ranges continue from their opening date even
    across month/year boundaries. Price gates and counters remain separate.
    """

    kind: str = "always"
    start_time: str | None = None
    end_time: str | None = None
    monthly_schedule: tuple[ClockWindow | None, ...] = ()
    daylight_location: ReferencePlace | None = None

    def __post_init__(self):
        """Require only fields belonging to the selected strategy."""
        if self.kind not in ("always", "clock", "daylight", "monthly_schedule"):
            raise ValueError("Unsupported bonus window")
        self._validate_window_fields()
        if not self._valid_monthly_schedule():
            raise ValueError("Monthly schedule requires twelve clock ranges or nulls")

    def _validate_window_fields(self):
        """Keep daylight references and clock fields exclusive to their own strategies."""
        if self.daylight_location is not None and (
            self.kind != "daylight" or not isinstance(self.daylight_location, ReferencePlace)
        ):
            raise ValueError("Only daylight windows accept a reference location")
        if self.kind == "clock":
            ClockWindow(self.start_time, self.end_time)
        elif self.start_time is not None or self.end_time is not None:
            raise ValueError("Only clock windows accept top-level clock fields")

    def _valid_monthly_schedule(self):
        """Check the separately owned shape of a monthly schedule."""
        schedule = self.monthly_schedule
        if not isinstance(schedule, tuple):
            return False
        if self.kind != "monthly_schedule":
            return not schedule
        return len(schedule) == MONTHS_PER_YEAR and all(
            entry is None or isinstance(entry, ClockWindow) for entry in schedule
        )

    def clock_on(self, day):
        """Select the range by its opening date, without optimizer-specific logic."""
        if self.kind == "clock":
            return ClockWindow(self.start_time, self.end_time)
        if self.kind == "monthly_schedule":
            return self.monthly_schedule[day.month - 1]
        return None

    def _reference_location(self, location):
        """Use the stored reference in preference to the current installation."""
        return self.daylight_location or location

    def zone(self, timezone, location):
        """Use the daylight reference timezone or the contract's zone for clock ranges."""
        if self.kind == "daylight":
            reference = self._reference_location(location)
            if reference is None:
                raise ValueError("Home Assistant location is required for daylight")
            return ZoneInfo(reference.timezone)
        return ZoneInfo(timezone)

    def contains(self, instant, *, timezone, location=None):
        """Check a real instant against the selected half-open local payment range."""
        instant = aware(instant)
        location = self._reference_location(location)
        local = instant.astimezone(self.zone(timezone, location))
        if self.kind == "always":
            return True
        if self.kind == "daylight":
            start, end = solar_window(
                location.latitude, location.longitude, local.date(), location.timezone
            )
            return start.astimezone(UTC) <= instant < end.astimezone(UTC)
        wall = local.time().replace(tzinfo=None)
        today = local.date()
        previous_day = today - timedelta(days=1)
        return _contains_clock(self.clock_on(today), wall, opening_day=True) or _contains_clock(
            self.clock_on(previous_day), wall, opening_day=False
        )

    def boundaries(self, start, end, *, timezone, location=None):
        """Return exact UTC clock/solar edges, including real offset transitions.

        Both autumn folds are included. Nonexistent clock edges are omitted.
        An offset jump itself is an edge because eligibility can change there.
        Overnight endpoints preserve their opening-date ownership at month boundaries.
        """
        start, end = aware(start), aware(end)
        if end <= start or end - start > timedelta(hours=PLANNING_HORIZON_HOURS):
            raise ValueError(
                f"Bonus windows require a positive horizon of at most {PLANNING_HORIZON_HOURS} hours"
            )
        location = self._reference_location(location)
        zone = self.zone(timezone, location)
        edges = set()
        day = start.astimezone(zone).date() - timedelta(days=1)
        last = end.astimezone(zone).date() + timedelta(days=1)
        while day <= last:
            if self.kind == "daylight":
                edges.update(
                    instant.astimezone(UTC)
                    for instant in solar_window(
                        location.latitude, location.longitude, day, location.timezone
                    )
                )
            elif self.kind in ("clock", "monthly_schedule"):
                edges.update(self._clock_edges(day, zone))
            day += timedelta(days=1)
        if self.kind in ("clock", "monthly_schedule"):
            eligibility = partial(self.contains, timezone=timezone, location=location)
            edges.update(_offset_transition_edges(start, end, zone, eligibility))
        return tuple(sorted(edge for edge in edges if start < edge < end))

    def _clock_edges(self, day, zone):
        """Yield both folds for real local clock edges owned by this opening date."""
        clock = self.clock_on(day)
        if clock is None:
            return
        closing_day = day + timedelta(days=clock.start_time > clock.end_time)
        yield from _real_clock_instants(day, clock.start_time, zone)
        yield from _real_clock_instants(closing_day, clock.end_time, zone)


def _contains_clock(clock, wall, *, opening_day):
    """Continue an overnight range only from the date that selected its policy."""
    if clock is None:
        return False
    start, end = time.fromisoformat(clock.start_time), time.fromisoformat(clock.end_time)
    if start < end:
        return opening_day and start <= wall < end
    return wall >= start if opening_day else wall < end


def _real_clock_instants(day, value, zone):
    """Yield the possible UTC folds for a wall time that survives a round trip."""
    clock = time.fromisoformat(value)
    wall = datetime.combine(day, clock)
    for fold in (0, 1):
        instant = wall.replace(tzinfo=zone, fold=fold).astimezone(UTC)
        if instant.astimezone(zone).replace(tzinfo=None) == wall:
            yield instant


def _first_offset_change(lower, upper, zone, offset):
    """Find the first changed instant on this hourly bracket to microsecond precision."""
    while upper - lower > TRANSITION_PRECISION:
        middle = lower + (upper - lower) // 2
        if middle.astimezone(zone).utcoffset() == offset:
            lower = middle
        else:
            upper = middle
    return upper


def _offset_transition_edges(start, end, zone, eligibility):
    """Yield real offset transitions only when they change payment eligibility."""
    cursor = start
    while cursor < end:
        following = min(cursor + OFFSET_SCAN_STEP, end)
        offset = cursor.astimezone(zone).utcoffset()
        if following.astimezone(zone).utcoffset() != offset:
            transition = _first_offset_change(cursor, following, zone, offset)
            if eligibility(transition - TRANSITION_PRECISION) != eligibility(transition):
                yield transition
        cursor = following
