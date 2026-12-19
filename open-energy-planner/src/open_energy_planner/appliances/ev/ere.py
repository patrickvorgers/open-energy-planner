"""Dutch renewable charging credit from paired Home Assistant Energy histories."""

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from open_energy_planner.core.units import WATTS_PER_KW

HOUR = timedelta(hours=1)
PERIOD_MONTHS = {"quarter": 3, "year": 12}
REFERENCE_WINDOW = timedelta(days=28)
MAX_PLANNING_HISTORY_AGE = timedelta(days=2)
MAX_SHARED_ENDPOINT_ROWS = 24
MAX_ERE_RATE_EUR_PER_KWH = 100
CONFIGURATION_ERROR = "Choose a booking period and enter a positive ERE rate in EUR per kWh"
SHARED_CONFIGURATION_ERROR = (
    "Use the same ERE booking period and rate for participating charge points"
)
COUNTRY_ERROR = "ERE is available for installations in the Netherlands"


def eligible_country(catalogue):
    """Use the declared Home Assistant installation country."""
    return isinstance(catalogue, dict) and (catalogue.get("country") or "").upper() == "NL"


def settings(row):
    """Validate the optional charger-owned booking policy."""
    if not isinstance(row, dict) or set(row) != {"period", "rate"}:
        raise ValueError(CONFIGURATION_ERROR)
    period = row["period"]
    if not isinstance(period, str) or period not in PERIOD_MONTHS:
        raise ValueError(CONFIGURATION_ERROR)
    rate = row["rate"]
    if type(rate) not in (int, float) or not 0 < rate <= MAX_ERE_RATE_EUR_PER_KWH:
        raise ValueError(CONFIGURATION_ERROR)
    return {"period": period, "rate": float(rate)}


def period_bounds(at, zone, period):
    """Resolve local calendar boundaries in absolute time, including DST."""
    local = at.astimezone(ZoneInfo(zone))
    months = PERIOD_MONTHS[period]
    first = (local.month - 1) // months * months
    end = first + months
    return (
        datetime(local.year, first + 1, 1, tzinfo=local.tzinfo).astimezone(UTC),
        datetime(local.year + end // 12, end % 12 + 1, 1, tzinfo=local.tzinfo).astimezone(UTC),
    )


def _endpoint(hours, boundary):
    """Recorder's hourly sum belongs to the close of the hour labeled by its start."""
    index = bisect_left(hours, boundary - HOUR, key=lambda row: row.start)
    if index < len(hours) and hours[index].start == boundary - HOUR:
        return hours[index].total_kwh
    return None


def _totals(channels, start, end):
    """Require matching cumulative endpoints on every source."""
    if end == start:
        return (0.0,) * len(channels)
    if end < start:
        return None
    totals = []
    for hours in channels:
        before, after = _endpoint(hours, start), _endpoint(hours, end)
        if before is None or after is None or after < before:
            return None
        totals.append(after - before)
    return tuple(totals)


def _shared_end(channels, limit):
    """Use the latest completed hour for which every meter has an endpoint."""
    if not channels or not all(channels):
        return None
    limit = min(min(hours[-1].start for hours in channels), limit - HOUR)
    shortest = min(channels, key=len)
    index = bisect_right(shortest, limit, key=lambda row: row.start)
    first = max(0, index - MAX_SHARED_ENDPOINT_ROWS)
    for reading in reversed(shortest[first:index]):
        boundary = reading.start + HOUR
        if all(_endpoint(hours, boundary) is not None for hours in channels):
            return boundary
    return None


@dataclass(frozen=True)
class BookingProjection:
    """The planning horizon and paired meter totals captured at one shared end."""

    horizon: tuple[datetime, datetime]
    through: datetime
    reference_kwh: tuple[float, ...]


@dataclass(frozen=True)
class MeterEvidence:
    """One installation cap shared by all eligible chargers in a booking period."""

    regulation: dict
    zone: str
    point_ids: tuple
    charging: tuple
    imports: tuple
    overlapping_meters: bool = False

    @property
    def channels(self):
        """Keep charger totals first, followed by gross import channels."""
        return self.charging + self.imports

    def summary(self, now):
        """Show combined eligible volume and each charger's measured total."""
        start, end = period_bounds(now, self.zone, self.regulation["period"])
        result = {**self.regulation, "start": start.isoformat(), "end": end.isoformat()}
        if self.overlapping_meters:
            return {**result, "overlapping_meters": True}
        through = _shared_end(self.channels, now)
        values = _totals(self.channels, start, through) if through and self.imports else None
        if values is None:
            return result
        split = len(self.point_ids)
        imported = sum(values[split:])
        eligible = min(imported, sum(values[:split]))
        return {
            **result,
            "through": through.isoformat(),
            "chargers": dict(zip(self.point_ids, values[:split], strict=True)),
            "gross_import_kwh": imported,
            "eligible_kwh": eligible,
            "estimated_income": eligible * self.regulation["rate"],
        }

    def project(self, problem):
        """Use measured totals and a paired trailing reference for each booking period."""
        if self.overlapping_meters:
            return ()
        start = problem.intervals[0].start
        last = problem.intervals[-1]
        end = last.start + timedelta(hours=last.duration_h)
        through = _shared_end(self.channels, start)
        if through is None or not self.imports or start - through > MAX_PLANNING_HISTORY_AGE:
            return ()
        history = _totals(self.channels, through - REFERENCE_WINDOW, through)
        if history is None:
            return ()
        windows = {
            period_bounds(at, self.zone, self.regulation["period"]) for at in (start, last.start)
        }
        projection = BookingProjection((start, end), through, history)
        return tuple(
            credit
            for window in sorted(windows)
            if (credit := self._credit(window, projection)) is not None
        )

    def _credit(self, window, projection):
        """Project background import and charger volume outside the solve."""
        period_start, period_end = window
        start, end = projection.horizon
        through = projection.through
        measured = (
            _totals(self.channels, period_start, through) if through >= period_start else None
        )
        if measured is None and (
            through >= period_start or period_start < start - MAX_PLANNING_HISTORY_AGE
        ):
            return None
        split = len(self.point_ids)
        historical_charge = sum(projection.reference_kwh[:split])
        # Conservatively reserve all reference charging against import before estimating background.
        historical_background = max(0, sum(projection.reference_kwh[split:]) - historical_charge)
        remaining = (period_end - max(period_start, through)).total_seconds()
        overlap = (min(period_end, end) - max(period_start, start)).total_seconds()
        elapsed = REFERENCE_WINDOW.total_seconds()
        return BookingCredit(
            period_start,
            period_end,
            self.point_ids,
            self.regulation["rate"],
            sum(measured[:split]) if measured else 0,
            sum(measured[split:]) if measured else 0,
            historical_charge * max(0, remaining - overlap) / elapsed,
            historical_background * remaining / elapsed,
        )


def meter_evidence(points, catalogue, demand, consumers):
    """Reuse Recorder cohorts and the gross-import role from HA Energy."""
    enabled = [row for row in points if row.get("ere")]
    if not enabled or not eligible_country(catalogue):
        return None
    import_ids = catalogue.get("suggestions", {}).get("settlement", {}).get("imports", ())
    energy_ids = [point["energy_entity"] for point in enabled]
    overlapping_meters = not set(import_ids).isdisjoint(energy_ids) or any(
        row.get("upstream") in energy_ids
        for row in consumers.options
        if row["entity_id"] in energy_ids
    )
    return MeterEvidence(
        enabled[0]["ere"],
        catalogue["timezone"],
        tuple(point["id"] for point in enabled),
        tuple(_hours(consumers, entity) for entity in energy_ids),
        tuple(_hours(demand, entity) for entity in import_ids),
        overlapping_meters=overlapping_meters,
    )


def _hours(source, entity):
    """Use accepted meter history only after its cohort has been validated."""
    history = source.histories.get(entity)
    return history.hours if history else ()


@dataclass(frozen=True)
class BookingCredit:
    """Frozen projected booking cap and price for one local period."""

    start: datetime
    end: datetime
    point_ids: tuple[str, ...]
    rate: float
    measured_charge_kwh: float
    measured_import_kwh: float
    future_charge_kwh: float
    background_import_kwh: float

    @property
    def baseline(self):
        """Forecast eligible volume without the proposed controllable charging."""
        return min(self.base_charge, self.base_import)

    @property
    def base_charge(self):
        """Measured charging and projection for time outside the plan."""
        return self.measured_charge_kwh + self.future_charge_kwh

    @property
    def base_import(self):
        """Measured gross import and conservative future background import."""
        return self.measured_import_kwh + self.background_import_kwh

    def incremental_income(self, charging, attributable):
        """Value only the eligible increase over the frozen booking baseline."""
        eligible = min(self.base_charge + charging, self.base_import + attributable)
        return max(0, eligible - self.baseline) * self.rate

    def applies(self, step):
        """Use only intervals contained in the booking period."""
        return (
            self.start <= step.start and step.start + timedelta(hours=step.duration_h) <= self.end
        )


def solar_surplus(problem, step):
    """Estimate forecast solar available to charging after fixed household load."""
    converter_limits = {item.inverter_id: item for item in problem.inverters}
    converter_energy = dict.fromkeys(converter_limits, 0)
    sources = {item.source_id: item.inverter_id for item in problem.pv_sources}
    for identity, available in step.pv_sources:
        converter_energy[sources[identity]] += available
    available_ac = sum(
        min(
            converter_energy[identity] * unit.efficiency,
            unit.ac_limit_w * step.duration_h / WATTS_PER_KW,
        )
        for identity, unit in converter_limits.items()
    )
    return max(0, available_ac - step.load_kwh)


def attributable_charge(charging, net_import, surplus):
    """Bound booked charging by non-solar charging and attributable grid import."""
    return min(max(0, net_import), max(0, charging - surplus))


def credit_income(problem, flows):
    """Independently settle projected incremental revenue from physical evidence."""
    income = 0.0
    for credit in problem.ere_credits:
        sessions = {
            work.session_id for work in problem.ev_work if work.point_id in credit.point_ids
        }
        charging = attributable = 0.0
        for step, flow in zip(problem.intervals, flows, strict=True):
            if not credit.applies(step):
                continue
            ac = sum(row.ac_kwh for row in flow.ev if row.session_id in sessions)
            charging += ac
            net_import = flow.grid_import - sum(row.import_kwh for row in flow.inverters)
            attributable += attributable_charge(ac, net_import, solar_surplus(problem, step))
        income += credit.incremental_income(charging, attributable)
    return income
