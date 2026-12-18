"""Conservative, bounded future-use estimates. No solver or provider dependencies."""

from bisect import bisect_right
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from itertools import pairwise
from math import fsum, ulp

from open_energy_planner.core.units import WATTS_PER_KW
from open_energy_planner.solar.calculation.model import identity, number

from ..planning_policy import TERMINAL_VALUATION_HOURS
from .soc_limits import continuation_discharge_w, discharge_reserve_kwh

MAX_VALUATION_VOLUME_KWH = 1000000000000.0
INVENTORY_ROUNDOFF_TOLERANCE_KWH = 1e-07
MIN_POSITIVE_VALUE_OR_VOLUME = 1e-12
STAGE_OVERLAP_ROUNDOFF_ULPS = 8


def _valid_valuation_window(start, end):
    """Check that the original evidence covers at most one aware day."""
    if not isinstance(start, datetime) or not isinstance(end, datetime):
        return False
    if start.utcoffset() is None or end.utcoffset() is None:
        return False
    return start < end <= start + timedelta(hours=TERMINAL_VALUATION_HOURS)


@dataclass(frozen=True)
class TerminalValuation:
    """Freeze one average net internal-kWh value and its bounded opportunity volume.

    Attributes:
        device_id: Stable battery identity within the installation.
        reserve_kwh: Internal energy inaccessible to economic discharge.
        usable_kwh: Maximum internal energy with an estimated later use opportunity.
        rate: Net currency per internal kWh, after discharge losses and future wear.
        window_start: Aware start of the later-price window or reused source window.
        window_end: Exclusive aware end, at most 24 hours after window_start.
        price_basis: Whether prices are later forecasts or a trailing-window proxy.
        tariff_evidence: Immutable selected later tariffs. Proxy origins remain in
            the planning input's ordinary tariff evidence.
        method: Versioned identity of this bounded-average calculation.
    """

    device_id: str
    reserve_kwh: float
    usable_kwh: float
    rate: float
    window_start: datetime
    window_end: datetime
    price_basis: str
    tariff_evidence: tuple = ()
    method: str = "bounded-average-v1"

    def __post_init__(self):
        """Require finite nonnegative estimates and explicit immutable aware evidence bounds."""
        identity(self.device_id)
        number(self.reserve_kwh, 0, MAX_VALUATION_VOLUME_KWH)
        number(self.usable_kwh, 0, MAX_VALUATION_VOLUME_KWH)
        number(self.rate, 0, MAX_VALUATION_VOLUME_KWH)
        bounded_evidence = isinstance(self.tariff_evidence, tuple) and _valid_valuation_window(
            self.window_start, self.window_end
        )
        if (
            not bounded_evidence
            or self.price_basis not in ("post_horizon_prices", "trailing_window_proxy")
            or self.method != "bounded-average-v1"
        ):
            raise ValueError("Invalid terminal valuation evidence")

    def value(self, stored_kwh):
        """Return a currency amount for usable remaining internal energy.

        Accept up to 1e-7 kWh of negative solver roundoff, matching the default
        independent physical validator, and clamp it to zero. Larger negative
        or non-finite values are invalid. Reserve and the useful-volume cap apply.
        """
        number(stored_kwh, -INVENTORY_ROUNDOFF_TOLERANCE_KWH, MAX_VALUATION_VOLUME_KWH)
        return min(max(0, stored_kwh - self.reserve_kwh), self.usable_kwh) * self.rate


def derive(problem, future_tariffs=()):
    """Estimate one discharge-only continuation, allocating shared capacity once.

    Prefer up to 24 contiguous hours of effective prices after the command horizon.
    Repeat the last available up-to-24-hour physical profile, splitting at tariff
    edges. Without later prices, replay that window's effective prices explicitly
    as a proxy. This is an inventory estimate, never extra executable plan steps.

    Args:
        problem: Validated InstallationProblem with effective prices, forecast
            kWh, independent batteries and shared converter/connection limits.
        future_tariffs: Ordered immutable effective tariff evidence beginning
            exactly at the command horizon end, without gaps or overlaps.

    Returns:
        One immutable TerminalValuation per battery, or an empty tuple without
        batteries. Rates are currency/internal-kWh. Reserves and caps are kWh.

    Raises:
        ValueError: Later coverage is nonpositive, noncontiguous from the horizon
            end, extends beyond 24 hours, or produces invalid valuation evidence.
    """
    samples, window_start, window_end, basis = _valuation_samples(problem, future_tariffs)
    opportunities = _discharge_opportunities(problem, samples)
    valuations = []
    for unit in problem.batteries:
        amounts = opportunities[unit.device_id]
        volume = fsum(amount for amount, _ in amounts)
        average = fsum(amount * rate for amount, rate in amounts) / volume if volume else 0
        reserve = discharge_reserve_kwh(unit)
        valuations.append(
            TerminalValuation(
                unit.device_id,
                reserve,
                min(volume, max(0, unit.battery.charging_limit_kwh - reserve)),
                average,
                window_start,
                window_end,
                basis,
                tuple(future_tariffs),
            )
        )
    return tuple(valuations)


def _valuation_samples(problem, future_tariffs):
    """Build the trailing physical profile and apply contiguous later tariffs when available."""
    from .model import slice_interval

    end = problem.intervals[-1].start + timedelta(hours=problem.intervals[-1].duration_h)
    begin = max(problem.intervals[0].start, end - timedelta(hours=TERMINAL_VALUATION_HOURS))
    template = []
    for step in problem.intervals:
        left = max(begin, step.start)
        right = step.start + timedelta(hours=step.duration_h)
        if left < right:
            template.append(slice_interval(step, left, right))
    if not future_tariffs:
        return template, begin, end, "trailing_window_proxy"
    samples, later_end = _sample_later_tariffs(template, begin, end, future_tariffs)
    return samples, end, later_end, "post_horizon_prices"


def _sample_later_tariffs(template, begin, end, future_tariffs):
    """Overlay contiguous future tariffs on indexed ends of the repeating physical template."""
    from .model import slice_interval

    source_ends = tuple(source.start + timedelta(hours=source.duration_h) for source in template)
    profile_duration = end - begin
    limit = end + timedelta(hours=TERMINAL_VALUATION_HOURS)
    samples = []
    cursor = end
    for tariff in future_tariffs:
        if tariff.start != cursor or not cursor < tariff.end <= limit:
            raise ValueError("Terminal prices require contiguous bounded future coverage")
        while cursor < tariff.end:
            origin = begin + (cursor - end) % profile_duration
            source_index = bisect_right(source_ends, origin)
            source = template[source_index]
            right = min(tariff.end, cursor + (source_ends[source_index] - origin))
            sampled = slice_interval(source, source.start, source.start + (right - cursor))
            samples.append(
                replace(sampled, buy_price=tariff.buy_price, sell_price=tariff.sell_price)
            )
            cursor = right
    return samples, cursor


def _discharge_opportunities(problem, samples):
    """Accumulate positive later-use value after sharing converter and connection limits."""
    inverters = {inverter.inverter_id: inverter for inverter in problem.inverters}
    opportunities = {unit.device_id: [] for unit in problem.batteries}
    discharge_watts = {unit.device_id: continuation_discharge_w(unit) for unit in problem.batteries}
    for step in samples:
        supply = _available_discharge(problem, step, discharge_watts)
        residual = step.load_kwh - fsum(pv_ac for pv_ac, _, _ in supply.values())
        budget = (
            min(residual, problem.grid_import_limit_w * step.duration_h / WATTS_PER_KW)
            if residual > 0
            else max(0, problem.grid_export_limit_w * step.duration_h / WATTS_PER_KW + residual)
        )
        price = step.buy_price if residual > 0 else step.sell_price
        available_ac = fsum(battery_ac for _, battery_ac, _ in supply.values())
        share = min(1, budget / available_ac) if available_ac else 0
        allocated = _allocate_discharge(inverters, supply, step.duration_h, share)
        for unit in problem.batteries:
            ac_kwh, dc_kwh = allocated.get(unit.device_id, (0, 0))
            battery = unit.battery
            amount = dc_kwh / (battery.discharge_efficiency * unit.dc_efficiency)
            if amount <= MIN_POSITIVE_VALUE_OR_VOLUME:
                continue
            rate = price * ac_kwh / amount - battery.wear_cost_per_kwh
            if rate > MIN_POSITIVE_VALUE_OR_VOLUME:
                opportunities[unit.device_id].append((amount, rate))
    return opportunities


def _available_discharge(problem, step, discharge_watts):
    """Evaluate each inverter once at its total DC input, with PV receiving priority."""
    pv_by_source = dict(step.pv_sources)
    duration = step.duration_h
    scale = duration / WATTS_PER_KW
    supply = {}
    for inverter in problem.inverters:
        pv_dc = fsum(
            pv_by_source[source.source_id]
            for source in problem.pv_sources
            if source.inverter_id == inverter.inverter_id
        )
        battery_dc = {
            unit.device_id: discharge_watts[unit.device_id] * scale * unit.dc_efficiency
            for unit in problem.batteries
            if unit.inverter_id == inverter.inverter_id
        }
        pv_ac = inverter.ac_output(pv_dc, duration)
        combined_ac = inverter.ac_output(pv_dc + fsum(battery_dc.values()), duration)
        supply[inverter.inverter_id] = pv_ac, max(0, combined_ac - pv_ac), battery_dc
    return supply


def _allocate_discharge(inverters, supply, duration, share):
    """Allocate only the inverter DC added by the battery portion of shared AC delivery."""
    allocated = {}
    for inverter_id, (pv_ac, battery_ac, contributions) in supply.items():
        added_ac = battery_ac * share
        if added_ac <= 0:
            continue
        inverter = inverters[inverter_id]
        pv_dc = inverter.dc_energy(pv_ac, duration, charging=False)
        total_dc = inverter.dc_energy(pv_ac + added_ac, duration, charging=False)
        added_dc = total_dc - pv_dc
        valued_ac = added_ac
        if inverter.discharge_stages and sum(limit > 0 for limit in contributions.values()) > 1:
            watts_per_kwh = WATTS_PER_KW / duration
            reachable = pv_dc * watts_per_kwh, total_dc * watts_per_kwh
            valued_ac = min(added_ac, added_dc * _guaranteed_conversion_ratio(inverter, reachable))
        available_dc = fsum(contributions.values())
        for device, limit in contributions.items():
            fraction = limit / available_dc
            allocated[device] = valued_ac * fraction, added_dc * fraction
    return allocated


def _guaranteed_conversion_ratio(inverter, reachable):
    """Use the lowest incremental efficiency only across reachable shared DC operating points."""
    minimum_dc, maximum_dc = reachable
    points = inverter.conversion_points(charging=False)
    return min(
        (
            (end_ac - start_ac) / (end_dc - start_dc)
            for (start_ac, start_dc), (end_ac, end_dc) in pairwise(points)
            if _has_stage_overlap(start_dc, end_dc, minimum_dc, maximum_dc)
        ),
        default=0,
    )


def _has_stage_overlap(start_dc, end_dc, minimum_dc, maximum_dc):
    """Exclude apparent endpoint overlap introduced when scaling sliced kWh back to watts."""
    lower = max(start_dc, minimum_dc)
    upper = min(end_dc, maximum_dc)
    return upper - lower > STAGE_OVERLAP_ROUNDOFF_ULPS * max(ulp(lower), ulp(upper))
