"""Project dated bonuses and confirmed measured baselines onto plain billing segments."""

from dataclasses import dataclass, replace
from datetime import datetime
from itertools import pairwise

from ..home_assistant.observations import SourceConfiguration
from ..installation.location import SiteLocation
from ..optimization.export_bonus import ExportBonus
from .bonus import CounterBook
from .export_meter import export_identity, required_export_sources
from .model import TariffEvidence


@dataclass(frozen=True)
class PriceInput:
    """One current tariff segment and potential extra export rate before any volume cap.

    Missing window/location evidence leaves the bonus unknown without hiding the
    known base tariff. This is a read-only rate preview, never a planning input.
    """

    tariff: TariffEvidence
    bonus_rate: float | None
    issue: str | None


@dataclass(frozen=True)
class BonusEvidence:
    """Retain starting volume and the sum or physical endpoint basis used by this candidate."""

    rule_id: str
    counter_version: str
    period_start: datetime
    initial_kwh: float
    seed_used_kwh: float
    seed_meter_kwh: float
    meter_kwh: float
    meter_observed_at: datetime
    entity_id: str


@dataclass(frozen=True)
class BonusPlanningEvidence:
    """Bind the current export configuration and counter book to the planned tariff horizon."""

    now: datetime
    counters: CounterBook | None
    configuration: SourceConfiguration | None
    location: SiteLocation | None


class BonusCompiler:
    """Compile only arithmetic/time/counter semantics. No provider, transport or native solver."""

    def families(self, contract):
        """Group dated revisions by stable identity in deterministic order."""
        result = {}
        for rule in contract.bonuses:
            result.setdefault(rule.rule_id, []).append(rule)
        return {
            identity: tuple(sorted(rules, key=lambda item: item.effective_from))
            for identity, rules in sorted(result.items())
        }

    def boundaries(self, contract, start, end, location, *, include_resets=True):
        """Collect rule/window edges and annual resets when using a volume counter."""
        return {
            edge
            for rule in contract.bonuses
            if rule.effective_from < end
            for edge in rule.boundaries(
                start, end, location=location, include_resets=include_resets
            )
        }

    def preview(self, contract, prices, *, location=None):
        """Project saved bonus formulas/eligibility onto tariffs without plans or counters.

        Split exactly at rule and paid-window edges. Unknown bonus eligibility is
        represented by None. Never substitute zero or consume an annual budget.
        """
        if not prices:
            return ()
        edges, unknown_windows = _preview_windows(contract.bonuses, prices, location)
        result = []
        for price in prices:
            boundaries = sorted(
                {
                    price.start,
                    price.end,
                    *(edge for edge in edges if price.start < edge < price.end),
                }
            )
            result.extend(
                _preview_segment(
                    contract, replace(price, start=start, end=end), unknown_windows, location
                )
                for start, end in pairwise(boundaries)
            )
        return tuple(result)

    def current_evidence(self, contract, now, book, configuration, *, identities=None):
        """Match confirmed statistics to the configured meters for planning and the budget view."""
        policies = tuple(_started_policies(self.families(contract), now, identities))
        if not policies:
            return ()
        if book is None or book.recorded_at > now:
            raise ValueError("bonus_counter_baseline_required")
        specs = required_export_sources(configuration)
        if not specs:
            raise ValueError("bonus_export_measurement_required")
        source_identity = export_identity(spec.entity_id for spec in specs)
        seeds = {
            (seed.rule_id, seed.period_start): seed
            for seed in book.seeds
            if seed.entity_id == source_identity
        }
        version = book.version
        return tuple(_project_counter_evidence(policy, now, version, seeds) for policy in policies)

    def compile(self, contract, intervals, prices, opening: BonusPlanningEvidence):
        """Use all-grid-export annual counters and per-segment extra rates without mutating actual state."""
        if not contract.bonuses:
            return (), ()
        segments = []
        for price in prices:
            middle = price.start + (price.end - price.start) / 2
            segments.append((price, middle, contract.bonus_at(middle)))
        identities = {chosen.rule_id for _, _, chosen in segments if chosen is not None}
        evidence = self.current_evidence(
            contract, opening.now, opening.counters, opening.configuration, identities=identities
        )
        current = {item.rule_id: item for item in evidence}
        compiled = []
        for identity, versions in self.families(contract).items():
            if identity not in identities:
                continue
            policy = versions[0]
            # A future supplier contract has not accumulated exports. Existing periods still require evidence.
            initial = current[identity].initial_kwh if identity in current else 0.0
            compiled.append(
                _prepare_bonus_family(
                    policy,
                    zip(intervals, segments, strict=True),
                    initial,
                    opening.location,
                )
            )
        return tuple(compiled), tuple(evidence)


def _preview_windows(rules, prices, location):
    """Collect segment edges and identify revisions with unavailable window evidence."""
    start, end = prices[0].start, prices[-1].end
    edges, unknown_windows = set(), set()
    for rule in rules:
        if rule.effective_from >= end:
            continue
        edges.add(rule.effective_from)
        try:
            edges.update(rule.boundaries(start, end, location=location))
        except (ValueError, TypeError, KeyError):
            unknown_windows.add(rule.effective_from)
    return edges, unknown_windows


def _preview_segment(contract, tariff, unknown_windows, location):
    """Keep the known tariff while distinguishing an unavailable window from an invalid rate."""
    middle = tariff.start + (tariff.end - tariff.start) / 2
    chosen = contract.bonus_at(middle)
    if chosen is None:
        return PriceInput(tariff, 0.0, None)
    try:
        rate = chosen.extra_rate(tariff.market_price, middle, location=location)
    except (ValueError, TypeError, KeyError, OverflowError):
        issue = (
            "bonus_window_unavailable"
            if chosen.effective_from in unknown_windows
            else "bonus_rate_unavailable"
        )
        return PriceInput(tariff, None, issue)
    return PriceInput(tariff, rate, None)


def _started_policies(families, now, identities):
    """Yield the opening rule of each requested family that has reached both start dates."""
    for identity, versions in families.items():
        if identities is not None and identity not in identities:
            continue
        policy = versions[0]
        if policy.effective_from > now:
            continue
        if policy.contract_start is not None and policy.contract_start > now:
            continue
        yield policy


def _project_counter_evidence(policy, now, counter_version, seeds):
    """Require a confirmed statistics seed for this policy and period from the matching meters."""
    period_start = policy.period_start(now)
    seed = seeds.get((policy.rule_id, period_start))
    if seed is None or seed.statistics is None:
        raise ValueError("bonus_counter_baseline_required")
    basis = seed.statistics
    return BonusEvidence(
        policy.rule_id,
        counter_version,
        period_start,
        basis.used(now),
        basis.prefix_kwh or 0,
        sum(item.reference_sum for item in basis.series),
        sum(item.latest_sum for item in basis.series),
        basis.latest_at,
        seed.entity_id,
    )


def _prepare_bonus_family(policy, aligned_segments, initial, location):
    """Prepare one immutable, interval-aligned rule with its original reset and opening quantity."""
    identity = policy.rule_id
    rates, caps, periods, protected = [], [], [], []
    for _, (price, middle, chosen) in aligned_segments:
        if chosen is not None and chosen.rule_id != identity:
            chosen = None
        rates.append(
            chosen.extra_rate(price.market_price, middle, location=location) if chosen else 0
        )
        protected.append(
            bool(
                chosen
                and chosen.prevent_battery_export
                and chosen.payment_window.contains(
                    middle,
                    timezone=chosen.timezone,
                    location=location,
                )
            )
        )
        caps.append(chosen.cap_kwh if chosen else 0)
        periods.append(policy.period_start(middle).isoformat())
    return ExportBonus(
        identity, tuple(rates), tuple(caps), tuple(periods), initial, tuple(protected)
    )
