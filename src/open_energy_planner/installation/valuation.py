"""Conservative, bounded future-use estimates. No solver or provider dependencies."""

from bisect import bisect_right
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from math import fsum

from open_energy_planner.core.units import WATTS_PER_KW
from open_energy_planner.solar.calculation.model import identity, number

from ..planning_policy import TERMINAL_VALUATION_HOURS

MAX_VALUATION_VOLUME_KWH = 1000000000000.0
INVENTORY_ROUNDOFF_TOLERANCE_KWH = 1e-07
MIN_POSITIVE_VALUE_OR_VOLUME = 1e-12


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
        valuations.append(
            TerminalValuation(
                unit.device_id,
                unit.battery.minimum_kwh,
                min(volume, unit.battery.capacity_kwh - unit.battery.minimum_kwh),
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
    opportunities = {battery_item.device_id: [] for battery_item in problem.batteries}
    for step in samples:
        pv_ac, limits = _available_discharge(problem, step, inverters)
        residual = step.load_kwh - fsum(pv_ac.values())
        budget = (
            min(residual, problem.grid_import_limit_w * step.duration_h / WATTS_PER_KW)
            if residual > 0
            else max(0, problem.grid_export_limit_w * step.duration_h / WATTS_PER_KW + residual)
        )
        price = step.buy_price if residual > 0 else step.sell_price
        total = fsum(limits.values())
        share = min(1, budget / total) if total else 0
        for unit in problem.batteries:
            battery = unit.battery
            inverter = inverters[unit.inverter_id]
            dc_available = (
                battery.discharge_limit_w * step.duration_h / WATTS_PER_KW * unit.dc_efficiency
            )
            conversion = inverter.efficiency
            if inverter.discharge_stages and dc_available:
                conversion = inverter.ac_output(dc_available, step.duration_h) / dc_available
            efficiency = battery.discharge_efficiency * unit.dc_efficiency * conversion
            rate = price * efficiency - battery.wear_cost_per_kwh
            amount = limits[unit.device_id] * share / efficiency
            if rate > MIN_POSITIVE_VALUE_OR_VOLUME and amount > MIN_POSITIVE_VALUE_OR_VOLUME:
                opportunities[unit.device_id].append((amount, rate))
    return opportunities


def _terminal_ac_limit(inverter, unit, duration_hours):
    """Estimate available AC from the terminal rating at its own conversion stage."""
    available_dc = (
        unit.battery.discharge_limit_w * duration_hours / WATTS_PER_KW * unit.dc_efficiency
    )
    if inverter.discharge_stages:
        return inverter.ac_output(available_dc, duration_hours)
    return available_dc * inverter.efficiency


def _available_discharge(problem, step, inverters):
    """Reserve converter headroom for PV and apportion the remainder across batteries."""
    pv_by_source = dict(step.pv_sources)
    pv_dc = {
        inverter_id: fsum(
            pv_by_source[pv_source.source_id]
            for pv_source in problem.pv_sources
            if pv_source.inverter_id == inverter_id
        )
        for inverter_id in inverters
    }
    pv_ac = {
        inverter_id: inverter.ac_output(pv_dc[inverter_id], step.duration_h)
        for inverter_id, inverter in inverters.items()
    }
    limits = {
        battery_item.device_id: _terminal_ac_limit(
            inverters[battery_item.inverter_id],
            battery_item,
            step.duration_h,
        )
        for battery_item in problem.batteries
    }
    for inverter_id, inverter in inverters.items():
        local = [
            battery_item
            for battery_item in problem.batteries
            if battery_item.inverter_id == inverter_id
        ]
        total = fsum(limits[local_battery_entry.device_id] for local_battery_entry in local)
        headroom = max(0, inverter.ac_limit_w * step.duration_h / WATTS_PER_KW - pv_ac[inverter_id])
        for local_battery in local:
            limits[local_battery.device_id] *= min(1, headroom / total) if total else 0
    return pv_ac, limits
