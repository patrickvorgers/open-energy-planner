"""Compose cached market data and contract rules into the existing planning-basis port."""

import hashlib
import json
from bisect import bisect_left, bisect_right
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from itertools import pairwise
from typing import Protocol

from open_energy_planner.contracts.compilation import BonusCompiler, BonusPlanningEvidence
from open_energy_planner.contracts.model import ContractSchedule, TariffCalculator, TariffEvidence
from open_energy_planner.core.units import SECONDS_PER_HOUR
from open_energy_planner.home_assistant.observations import (
    BasisSource,
    InputsUnavailable,
    PlanningBasis,
    SourceConfiguration,
)
from open_energy_planner.installation.model import island_problem
from open_energy_planner.installation.valuation import derive
from open_energy_planner.planning_policy import PLANNING_HORIZON_HOURS, TERMINAL_VALUATION_HOURS
from open_energy_planner.prices.model import PriceBasis, PriceSeries, PriceTimeline, price_deadline

MAX_BILLING_SEGMENTS = 1024


class CachedPrices(Protocol):
    """Expose only typed accepted prices and their stable semantic version. Never HTTP payloads."""

    series: tuple[PriceSeries, ...]

    def timeline(
        self,
        now: datetime,
        *,
        hours: float,
        market_area: str,
        currency: str,
        allow_stale=False,
        valid_through=None,
    ) -> PriceTimeline:
        """Return composed prices. Source preference and fallback belong to the price adapter."""
        ...


@dataclass(frozen=True)
class _PlanningPrices:
    """Bind the normalized price source and one currency, contract and publication clock."""

    source: CachedPrices | PriceSeries
    contract: ContractSchedule
    now: datetime
    valid_through: datetime | None = None

    def timeline(self, hours):
        """Use the same selection cutoff for command prices and terminal valuation."""
        options = {"valid_through": self.valid_through} if self.valid_through else {}
        return self.source.timeline(
            self.now,
            market_area=self.contract.market_area,
            currency=self.contract.currency,
            hours=hours,
            allow_stale=True,
            **options,
        )


@dataclass(frozen=True)
class _CommandTariffCoverage:
    """Bind the usable UTC command horizon to the effective tariff evidence for that horizon."""

    start: datetime
    covered_until: datetime
    tariffs: tuple[TariffEvidence, ...]
    avoided_expiring_sources: tuple[str, ...] = ()


class ContractBasisSource:
    """Replace future-source tariff placeholders with effective rates and exact evidence.

    Forecast quantities and installation limits remain owned by the upstream
    basis source. Billing edges refine forecast average rates while original
    control groups retain fixed terminal battery power across their segments.
    No source, rule, counter baseline or location is fabricated.
    """

    def __init__(
        self,
        future: BasisSource | None,
        prices: Callable[[], CachedPrices | None],
        contract: Callable[[], ContractSchedule | None],
        counters=lambda: None,
        *,
        effective_prices=None,
        effective_price_problem=None,
        price_publication_deadline=None,
    ):
        """Borrow nonblocking current-state views without owning adapters or persistence."""
        self.future, self.prices, self.contract = future, prices, contract
        self.counters = counters
        self.effective_prices = effective_prices
        self.effective_price_problem = effective_price_problem
        self.price_publication_deadline = price_publication_deadline

    def current(
        self,
        configuration: SourceConfiguration,
        now: datetime,
        *,
        report=None,
        island_mode=False,
        price_cutoff=None,
    ) -> PlanningBasis:
        """Apply available dated rules, shorten missing-price tails and bound source validity."""
        contract, prices = self._current_tariff_sources(now)
        future, problem = self._checked_forecast_inputs(configuration, now, report)
        if island_mode:
            problem = island_problem(problem)
        if contract.price_basis is PriceBasis.EFFECTIVE:
            prices = self._effective_forecast_prices(contract, now, problem.intervals)
        pricing = _PlanningPrices(
            prices, contract, now, self._market_cutoff(contract, now, price_cutoff)
        )
        coverage = _command_tariffs(pricing, problem.intervals)

        include_bonus = not island_mode and contract.price_basis is PriceBasis.MARKET
        location = report.location if report else None
        intervals, used = _billable_intervals(
            contract, problem.intervals, coverage, location, include_bonus=include_bonus
        )
        book = self.counters() if include_bonus else None
        opening = BonusPlanningEvidence(now, book, configuration, location)
        bonus_rules, bonus_evidence = _compile_bonus(
            contract, intervals, used, opening, include_bonus=include_bonus
        )
        priced = replace(problem, intervals=tuple(intervals), export_bonuses=bonus_rules)
        priced, terminal_tariffs = _with_terminal_tariffs(priced, pricing)
        tariffs = (*used, *terminal_tariffs)
        deadline, expiry_source = _price_validity(future, pricing.source, tariffs, now)
        versions = (contract.version, book.version if bonus_rules else None)
        version = _price_version(versions, location, tariffs)
        return replace(
            future,
            price_version=version,
            valid_until=deadline,
            expiry_source=expiry_source,
            problem=priced,
            contract_version=contract.version,
            tariff_evidence=tuple(used),
            bonus_evidence=bonus_evidence,
            avoided_expiring_prices=coverage.avoided_expiring_sources,
            price_cutoff=pricing.valid_through,
        )

    def _market_cutoff(self, contract, now, frozen_cutoff):
        """Reserve solver time for new market plans and preserve their cutoff at publication."""
        if contract.price_basis is PriceBasis.EFFECTIVE:
            return None
        if frozen_cutoff is not None:
            return frozen_cutoff
        return self.price_publication_deadline(now) if self.price_publication_deadline else None

    def _effective_forecast_prices(self, contract, now, intervals):
        """Require complete source identity before pricing any command interval."""
        last = intervals[-1]
        end = last.start + timedelta(hours=last.duration_h)
        prices = self.effective_prices(contract, now, end) if self.effective_prices else None
        if prices is None or prices.basis is not PriceBasis.EFFECTIVE:
            explain = self.effective_price_problem
            raise InputsUnavailable(
                "home_assistant_tariffs_unavailable",
                block_text=explain(contract) if explain else None,
            )
        return prices

    def _current_tariff_sources(self, now):
        """Require current operator rules and available market prices in readiness order."""
        contract, prices = self.contract(), self.prices()
        if contract is None:
            raise InputsUnavailable("contract_not_configured")
        if contract.price_basis is PriceBasis.MARKET and (prices is None or not prices.series):
            raise InputsUnavailable("market_prices_unavailable")
        if contract.recorded_at > now:
            raise InputsUnavailable("contract_revision_from_future")
        return contract, prices

    def _checked_forecast_inputs(self, configuration, now, report):
        """Require current matching physical inputs before replacing their tariffs."""
        future = self.future.current(configuration, now, report=report) if self.future else None
        if future is None:
            raise InputsUnavailable("forecasts_not_configured")
        if future.config_revision != configuration.revision:
            raise InputsUnavailable("forecast_or_prices_invalid")
        future.require_fresh(now)
        problem = future.problem
        if problem.export_bonuses:
            raise InputsUnavailable("unsupported_contract_bonus")
        return future, problem


def _with_terminal_tariffs(priced, pricing):
    """Value residual battery energy using evidence from the selected source."""
    if not priced.batteries:
        return priced, ()
    tariffs = (
        ()
        if pricing.contract.price_basis is PriceBasis.EFFECTIVE
        else _terminal_tariffs(pricing, priced.intervals)
    )
    return replace(priced, terminal_valuations=derive(priced, tariffs)), tariffs


def _price_validity(future, prices, tariffs, now):
    """Take the first deadline across forecasts and the actual tariff evidence."""
    series = (prices,) if isinstance(prices, PriceSeries) else prices.series
    return min(
        ((future.valid_until, future.expiry_source), *_provider_expiries(series, tariffs, now)),
        key=lambda evidence: evidence[0],
    )


def _compile_bonus(contract, intervals, tariffs, opening, *, include_bonus):
    """Require export evidence only while the island boundary permits grid connection."""
    if not include_bonus:
        return (), ()
    try:
        return BonusCompiler().compile(contract, intervals, tariffs, opening)
    except (ValueError, TypeError, KeyError) as error:
        reason = str(error)
        raise InputsUnavailable(
            reason if reason.startswith("bonus_") else "bonus_rules_invalid"
        ) from error


def _price_version(versions: tuple[str, str | None], location, tariffs):
    """Hash selected tariff evidence, the contract and applicable counter versions."""
    selected = _selected_tariff_segments(tariffs)
    return hashlib.sha256(
        json.dumps((*versions, str(location), selected), sort_keys=True).encode()
    ).hexdigest()


def _command_tariffs(pricing, intervals):
    """Price only the supported command horizon and keep its coverage separate."""
    now, source = pricing.now, pricing.source
    end = intervals[-1].start + timedelta(hours=intervals[-1].duration_h)
    if not now < end <= now + timedelta(hours=PLANNING_HORIZON_HOURS):
        raise InputsUnavailable("unsupported_forecast_horizon")
    try:
        timeline = pricing.timeline((end - now).total_seconds() / SECONDS_PER_HOUR)
        evidence = TariffCalculator().calculate(timeline, pricing.contract)
    except (ValueError, TypeError, OverflowError) as error:
        raise InputsUnavailable("contract_or_market_prices_invalid") from error
    if not timeline.entries and (
        timeline.avoided_expiring_sources
        or _expired_current_prices(
            (source,) if isinstance(source, PriceSeries) else source.series, now, end
        )
    ):
        raise InputsUnavailable("tariff_coverage_gap", retains_commands=True)
    return _CommandTariffCoverage(
        now, timeline.covered_until, evidence, timeline.avoided_expiring_sources
    )


def _expired_current_prices(series, now, end):
    """Distinguish expired coverage at this instant from an unrelated tariff gap."""
    for source in series:
        if source.expires_at is not None and source.expires_at <= now:
            first = next(source.overlapping_points(now, end), None)
            if first is not None and first.start <= now:
                return True
    return False


def _billable_intervals(contract, source_intervals, coverage, location, *, include_bonus=True):
    """Refine executable intervals with admitted tariff and bonus payment boundaries."""
    try:
        edges = (
            BonusCompiler().boundaries(contract, coverage.start, coverage.covered_until, location)
            if include_bonus and coverage.tariffs
            else set()
        )
    except (ValueError, TypeError, KeyError) as error:
        raise InputsUnavailable("bonus_window_unavailable") from error
    edges.update(item.start for item in coverage.tariffs)
    edges.update(item.end for item in coverage.tariffs)
    return _apply_billing_edges(source_intervals, coverage, edges)


def _apply_billing_edges(source_intervals, coverage, edges):
    """Prorate interval energy across priced segments while preserving control groups."""
    intervals, used = [], []
    evidence = coverage.tariffs
    ordered_edges = tuple(sorted(edges))
    tariff_starts = tuple(item.start for item in evidence)
    for step in source_intervals:
        left = max(coverage.start, step.start)
        right = min(coverage.covered_until, step.start + timedelta(hours=step.duration_h))
        if left >= right:
            continue
        first_edge = bisect_right(ordered_edges, left)
        last_edge = bisect_left(ordered_edges, right)
        boundaries = (left, *ordered_edges[first_edge:last_edge], right)
        for interval, tariff in _price_interval_slices(step, boundaries, evidence, tariff_starts):
            intervals.append(interval)
            used.append(tariff)
            if len(intervals) > MAX_BILLING_SEGMENTS:
                raise InputsUnavailable("too_many_billing_segments")
    if not intervals or intervals[0].start != coverage.start:
        raise InputsUnavailable("tariff_coverage_gap")
    return intervals, used


def _price_interval_slices(step, boundaries, evidence, tariff_starts):
    """Pair exact billing slices with contiguous tariffs and the unchanged control group."""
    group = step.control_group or f"{step.start.isoformat()}:{step.duration_h}"
    for begin, until in pairwise(boundaries):
        tariff_index = bisect_right(tariff_starts, begin) - 1
        if tariff_index < 0 or evidence[tariff_index].end < until:
            raise InputsUnavailable("tariff_coverage_gap")
        price = evidence[tariff_index]
        duration = (until - begin).total_seconds() / SECONDS_PER_HOUR
        yield (
            replace(
                step,
                start=begin,
                duration_h=duration,
                buy_price=price.buy_price,
                sell_price=price.sell_price,
                load_kwh=step.load_kwh * duration / step.duration_h,
                pv_kwh=step.pv_kwh * duration / step.duration_h,
                pv_sources=tuple(
                    (key, value * duration / step.duration_h) for key, value in step.pv_sources
                ),
                control_group=group,
            ),
            replace(price, start=begin, end=until),
        )


def _terminal_tariffs(pricing, intervals):
    """Value remaining battery charge with a contiguous prefix of current later tariffs."""
    contract = pricing.contract
    planning_end = intervals[-1].start + timedelta(hours=intervals[-1].duration_h)
    hours = (planning_end - pricing.now).total_seconds() / SECONDS_PER_HOUR
    extended = pricing.timeline(hours + TERMINAL_VALUATION_HOURS)
    tariffs = []
    for entry in extended.entries:
        if entry.end <= planning_end:
            continue
        if entry.source_id in extended.stale_sources:
            break
        entry = replace(entry, start=max(entry.start, planning_end))
        try:
            additional = TariffCalculator().calculate(
                PriceTimeline(
                    entry.start,
                    entry.end,
                    contract.market_area,
                    contract.currency,
                    (entry,),
                ),
                contract,
            )
        except (ValueError, TypeError, OverflowError):
            # Later contract periods may be unconfigured even though commands are fully priced.
            break
        tariffs.extend(additional)
    return tuple(tariffs)


def _selected_tariff_segments(tariffs):
    """Represent effective selection without receipt hashes or moving equal-price boundaries."""
    # Issuance precedence can change the effective rates without changing the cache's version.
    selected = []
    for item in tariffs:
        identity = (
            item.market_price,
            item.buy_price,
            item.sell_price,
            item.price_kind,
            item.native_resolution_minutes,
            item.source_id,
            item.period_index,
        )
        segment = (item.end.isoformat(), *identity)
        if selected and selected[-1][1:] == identity:
            selected[-1] = segment
        else:
            selected.append(segment)
    return selected


def _provider_expiries(series, tariffs, now):
    """Find expiries of sources whose evidence was used, independent of planning ticks."""
    used_versions = {item.source_version for item in tariffs}
    return (
        (
            price_deadline(source, now, allow_stale=True),
            f"Tariff rates from {source.source_id}"
            if source.basis is PriceBasis.EFFECTIVE
            else f"Market prices from {source.source_id}",
        )
        for source in series
        if source.version in used_versions and source.expires_at is not None
    )
