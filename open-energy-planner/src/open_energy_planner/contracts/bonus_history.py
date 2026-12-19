"""Request annual sum references and retain separate physical settlement history."""

import hashlib
import json
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from open_energy_planner.contracts.bonus import CounterBook, CounterSeed
from open_energy_planner.contracts.compilation import BonusCompiler
from open_energy_planner.contracts.export_meter import export_identity, required_export_sources
from open_energy_planner.planning_policy import PLANNING_HORIZON_HOURS


@dataclass(frozen=True)
class BaselineRequest:
    """Bind a bounded history read to the exact contract, sources and confirmed counters."""

    contract_version: str
    config_revision: str
    counter_version: str | None
    entity_id: str
    periods: tuple[tuple[str, datetime], ...]
    active_periods: tuple[tuple[str, datetime], ...]
    end: datetime
    entity_ids: tuple[str, ...] = ()
    statistics_sum: bool = False

    @property
    def version(self):
        """Detect delayed reports after configuration changes or a manual counter update."""
        return hashlib.sha256(json.dumps(self.document(), sort_keys=True).encode()).hexdigest()

    def document(self):
        """Serialize only normalized read instructions, without HA metadata or database details."""
        return {
            **({"entity_ids": list(self.entity_ids)} if len(self.entity_ids) > 1 else {}),
            "contract_version": self.contract_version,
            "config_revision": self.config_revision,
            "counter_version": self.counter_version,
            **({"basis": "statistics_sum"} if self.statistics_sum else {}),
            "entity_id": self.entity_id,
            "start": (min(start for _, start in self.periods) - timedelta(hours=1)).isoformat(),
            "end": self.end.isoformat(),
            "periods": [[identity, start.isoformat()] for identity, start in self.periods],
            "active_periods": [
                [identity, start.isoformat()] for identity, start in self.active_periods
            ],
        }


def _relevant_rule_ids(contract, now):
    """Select bonus rules that can apply now or before the planning horizon ends."""
    horizon = now + timedelta(hours=PLANNING_HORIZON_HOURS)
    starts = (
        rule.effective_from for rule in contract.bonuses if now < rule.effective_from < horizon
    )
    return {
        rule.rule_id
        for instant in (now, *starts)
        if (rule := contract.bonus_at(instant)) is not None
    }


def _active_periods(contract, now):
    """Retain the current period of families whose terms and supplier have started."""
    return tuple(
        (identity, versions[0].period_start(now))
        for identity, versions in BonusCompiler().families(contract).items()
        if versions[0].effective_from <= now
        and (versions[0].contract_start is None or versions[0].contract_start <= now)
    )


def _history_periods(contract, now):
    """Keep all active periods for retention and request only those in the planning horizon."""
    relevant = _relevant_rule_ids(contract, now)
    active = _active_periods(contract, now)
    requested = tuple((identity, start) for identity, start in active if identity in relevant)
    return active, requested


def _validated_periods(book, entity_id, end):
    """Only matching statistics with a valid checkpoint can suppress a new history request."""
    periods = set()
    for seed in book.seeds:
        if seed.entity_id != entity_id or seed.statistics is None:
            continue
        if seed.statistics.latest_at >= end and not seed.statistics.issue:
            periods.add((seed.rule_id, seed.period_start))
    return periods


def _validate_history_source(request, history):
    """Require the requested history identity and component evidence for an aggregate."""
    if history.entity_id != request.entity_id:
        raise ValueError("History source changed")
    components = {entity for entity, _value in history.component_meters}
    sources = set(request.entity_ids or (request.entity_id,))
    # The history identity proves a lone source. Aggregates need component evidence too.
    if (components or len(sources) > 1) and components != sources:
        raise ValueError("History components changed")


def _needs_history(book, entity_id, periods, end):
    """Require a complete hour and skip periods with matching compiled statistics."""
    if book and _validated_periods(book, entity_id, end).issuperset(periods):
        return False
    return bool(periods) and not any(
        start > end or start.minute or start.second for _, start in periods
    )


class BonusHistory:
    """Request missing references and refresh annual statistics checkpoints outside HA."""

    def request(self, contract, configuration, book, now):
        """Select the configured export source and allow one hour for HA statistics compilation."""
        if contract is None or configuration is None or not contract.bonuses:
            return None
        specs = required_export_sources(configuration)
        if not specs:
            return None
        entity_ids = tuple(spec.entity_id for spec in specs)
        entity_id = export_identity(entity_ids)
        active_periods, periods = _history_periods(contract, now)
        end = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
        if not _needs_history(book, entity_id, periods, end):
            return None
        return BaselineRequest(
            contract.version,
            configuration.revision,
            book.version if book else None,
            entity_id,
            periods,
            active_periods,
            end,
            entity_ids,
            True,
        )

    def derive(self, request, history, book, now):
        """Retain relevant confirmed seeds. Prior periods and removed rules stay in immutable archives."""
        _validate_history_source(request, history)
        active = set(request.active_periods)
        seeds = {
            (seed.rule_id, seed.period_start): seed
            for seed in (book.seeds if book else ())
            if (seed.rule_id, seed.period_start) in active and seed.entity_id == request.entity_id
        }
        for identity, start in request.periods:
            used, meter = history.baseline(start, request.end)
            seeds[identity, start] = CounterSeed(
                identity,
                start,
                used,
                meter,
                history.entity_id,
                request.end,
                history.component_meters,
            )
        return CounterBook(now, tuple(seeds.values()))


BONUS_DRAFT_LIFETIME = timedelta(minutes=5)


def _draft_periods(contract, now):
    """Find draft periods without letting an invalid reset hide other budget rows."""
    periods = {}
    for identity, rules in BonusCompiler().families(contract).items():
        try:
            periods[identity] = rules[0].period_start(now)
        except ValueError:
            # The budget view reports an invalid reset on its own row.
            continue
    return periods


class BonusBudgetPreview:
    """Own one bounded, expiring draft/history cache. Never publish rules or confirmed counters."""

    def __init__(self):
        """Start without a candidate, temporary baseline or history failure."""
        self.contract = None
        self.book = None
        self.seen_at = None
        self.issue = None

    def update(self, candidate, now):
        """Keep an unchanged draft request stable across UI polling. Discard only its former error on edits."""
        if self.seen_at is not None and now - self.seen_at > BONUS_DRAFT_LIFETIME:
            self.book = None
            self.issue = None
        if (
            self.contract is None
            or replace(candidate, recorded_at=self.contract.recorded_at) != self.contract
        ):
            self.contract = candidate
            self.issue = None
        self.seen_at = now

    def baselines(self, stored, now):
        """Merge only relevant current-period seeds. Persisted confirmations override temporary history."""
        if self.contract is None:
            return stored
        periods = _draft_periods(self.contract, now)
        books = [book for book in (self.book, stored) if book]
        seeds = {
            (seed.rule_id, seed.period_start): seed
            for book in books
            for seed in book.seeds
            if periods.get(seed.rule_id) == seed.period_start
        }
        return (
            CounterBook(max(book.recorded_at for book in books), tuple(seeds.values()))
            if seeds
            else None
        )

    def request(self, configuration, stored, now):
        """Reuse the normal all-export history request while the editor is active and evidence is missing."""
        if self.contract is None or now - self.seen_at > BONUS_DRAFT_LIFETIME or self.issue:
            return None
        try:
            return BonusHistory().request(
                self.contract, configuration, self.baselines(stored, now), now
            )
        except ValueError as error:
            self.issue = str(error)
            return None

    def receive(self, request, history, stored, now):
        """Derive a temporary baseline with the same completeness/component checks as saved rules."""
        from open_energy_planner.contracts.bonus_statistics import derive_statistics

        self.book = derive_statistics(request, history, self.baselines(stored, now), now)
        self.issue = None
