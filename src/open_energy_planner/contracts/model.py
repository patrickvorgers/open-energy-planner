"""Immutable effective-period rules and source-linked tariff calculations."""

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime
from functools import cached_property
from unicodedata import category

from open_energy_planner.contracts.calculation.formula import Formula
from open_energy_planner.prices.model import PriceBasis

from ..prices.model import PriceTimeline, aware
from .bonus import BonusRule

MAX_BONUS_FAMILIES = 8
MAX_CONTRACT_ITEMS = 64
MAX_CONTRACT_IDENTIFIER_LENGTH = 128
MAX_PRICE_RULE_NAME_LENGTH = 80
PRICE_RULE_NAME_ERROR = "Use a single-line price rule name of up to 80 characters."


def _omit_default_bonus_version_fields(bonus):
    """Keep archived bonus hashes stable when default-valued fields are added."""
    for field in ("prevent_battery_export", "monthly_schedule"):
        if not bonus[field]:
            bonus.pop(field)
    for field in ("daylight_location", "contract_start"):
        if bonus[field] is None:
            bonus.pop(field)


def _validate_bonus_family_calendars(families):
    """Keep the original provider start and annual reset calendar within each rule family."""
    for versions in families.values():
        first = versions[0]
        if any(
            (rule.timezone, rule.reset_month, rule.reset_day, rule.contract_start)
            != (first.timezone, first.reset_month, first.reset_day, first.contract_start)
            for rule in versions
        ):
            raise ValueError("Bonus versions must retain a unique date and the same counter period")


def _normalize_price_rule_name(value: str | None) -> str | None:
    """Normalize an optional label and reject values unsuitable for a single line."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(PRICE_RULE_NAME_ERROR)
    name = value.strip()
    if len(name) > MAX_PRICE_RULE_NAME_LENGTH or any(
        category(character) in {"Cc", "Cs", "Zl", "Zp"} for character in name
    ):
        raise ValueError(PRICE_RULE_NAME_ERROR)
    return name or None


@dataclass(frozen=True)
class ContractPeriod:
    """Half-open UTC rule period. Import is cost, export is revenue, both per kWh."""

    effective_from: datetime
    effective_until: datetime | None
    import_formula: Formula
    export_formula: Formula
    contract_start: datetime | None = None
    name: str | None = None

    def __post_init__(self):
        """Normalize the name and times and validate the period and formulas."""
        object.__setattr__(self, "name", _normalize_price_rule_name(self.name))
        object.__setattr__(self, "effective_from", aware(self.effective_from))
        if self.contract_start is not None:
            object.__setattr__(self, "contract_start", aware(self.contract_start))
            if self.contract_start > self.effective_from:
                raise ValueError("The contract start cannot be later than its price rule")
        if self.effective_until is not None:
            object.__setattr__(self, "effective_until", aware(self.effective_until))
            if self.effective_until <= self.effective_from:
                raise ValueError("Contract period must be positive")
        if not all(
            isinstance(formula, Formula) for formula in (self.import_formula, self.export_formula)
        ):
            raise TypeError("Contract periods require validated formulas")


@dataclass(frozen=True)
class ContractSchedule:
    """One immutable revision, containing dated rules for one area and currency.

    Replacements can correct past periods. Version identity includes the recorded
    instant and original formula text. Old revisions remain independently readable.
    Rules provide continuous coverage from their first start, with an open-ended last rule.
    """

    contract_id: str
    market_area: str
    currency: str
    recorded_at: datetime
    periods: tuple[ContractPeriod, ...]
    bonuses: tuple[BonusRule, ...] = ()
    tariff_script: str | None = None

    @property
    def price_basis(self):
        """Identify the requested price basis independently of its source identifier."""
        return PriceBasis.EFFECTIVE if self.tariff_script else PriceBasis.MARKET

    def __post_init__(self):
        """Require bounded, ordered continuous price rules with no independently configured expiry."""
        object.__setattr__(self, "recorded_at", aware(self.recorded_at))
        if not all(
            isinstance(value, str) and 1 <= len(value.strip()) <= MAX_CONTRACT_IDENTIFIER_LENGTH
            for value in (self.contract_id, self.market_area, self.currency)
        ):
            raise ValueError("Explicit bounded contract identity is required")
        self._validate_tariff_periods()
        self._validate_bonus_versions()

    def _validate_tariff_periods(self):
        """Require ordered, contiguous tariff periods with an open-ended last period."""
        if not isinstance(self.periods, tuple) or not 1 <= len(self.periods) <= MAX_CONTRACT_ITEMS:
            raise ValueError("Contract requires 1-64 immutable periods")
        if not all(isinstance(period, ContractPeriod) for period in self.periods):
            raise TypeError("Expected typed contract periods")
        for left, right in zip(self.periods, self.periods[1:]):
            if (
                left.effective_from >= right.effective_from
                or left.effective_until != right.effective_from
            ):
                raise ValueError(
                    "Price rules require increasing unique starts and continuous coverage"
                )
        if self.periods[-1].effective_until is not None:
            raise ValueError("The last price rule must remain active until replaced")

    def _validate_bonus_versions(self):
        """Check unique active dates and one counter calendar per bonus family."""
        if (
            not isinstance(self.bonuses, tuple)
            or len(self.bonuses) > MAX_CONTRACT_ITEMS
            or any(not isinstance(rule, BonusRule) for rule in self.bonuses)
        ):
            raise ValueError("Expected at most 64 immutable bonus versions")
        if len({rule.effective_from for rule in self.bonuses}) != len(self.bonuses):
            raise ValueError(
                "Bonus rules require unique effective dates. Only one rule can be active"
            )
        families = {}
        for rule in self.bonuses:
            families.setdefault(rule.rule_id, []).append(rule)
        if len(families) > MAX_BONUS_FAMILIES:
            raise ValueError("At most eight independent bonus rules are supported")
        _validate_bonus_family_calendars(families)

    def bonus_at(self, instant: datetime) -> BonusRule | None:
        """Return the latest effective rule, or None before the first. Historical rules never stack."""
        return max(
            (rule for rule in self.bonuses if rule.effective_from <= aware(instant)),
            key=lambda rule: rule.effective_from,
            default=None,
        )

    @cached_property
    def version(self) -> str:
        """Identify original rules and their recorded/effective instants by content hash."""
        body = asdict(self)
        for period in body["periods"]:
            period.pop("name")
            if period["contract_start"] is None:
                period.pop("contract_start")
        for bonus in body["bonuses"]:
            _omit_default_bonus_version_fields(bonus)
        if self.tariff_script is None:
            body.pop("tariff_script")
        if not self.bonuses:
            body.pop("bonuses")  # Existing immutable no-bonus archives retain their identity.
        return hashlib.sha256(json.dumps(body, default=str, sort_keys=True).encode()).hexdigest()

    def preview(self):
        """Show both rates at -0.1, zero and +0.1 currency/kWh for every rule period."""
        return tuple(
            tuple(
                (
                    market,
                    period.import_formula.evaluate(market),
                    period.export_formula.evaluate(market),
                )
                for market in (-0.1, 0.0, 0.1)
            )
            for period in self.periods
        )


@dataclass(frozen=True)
class TariffEvidence:
    """Retain one billing segment's wholesale origin and exact selected rule period.

    A negative buy price pays for import. A negative sell price charges for export.
    Source version references preserve the original published/forecast distinction.
    Rates are currency/kWh. No supplier-specific data or volume bonus is embedded.
    """

    start: datetime
    end: datetime
    market_price: float | None
    buy_price: float
    sell_price: float
    price_kind: str
    native_resolution_minutes: int
    source_id: str
    source_version: str
    contract_version: str
    period_index: int


def _effective_rates(price, period):
    """Apply contract formulas to wholesale prices or preserve supplied final rates."""
    if price.export_value is not None:
        return None, price.value, price.export_value
    spot = price.value
    return spot, period.import_formula.evaluate(spot), period.export_formula.evaluate(spot)


class TariffCalculator:
    """Translate market and effective price series into billing segments."""

    def calculate(
        self, timeline: PriceTimeline, contract: ContractSchedule
    ) -> tuple[TariffEvidence, ...]:
        """Split at effective boundaries. Reject missing contract coverage or identity mismatch."""
        if (timeline.market_area, timeline.currency) != (contract.market_area, contract.currency):
            raise ValueError("Contract area/currency mismatch")
        result = []
        for price in timeline.entries:
            cursor = price.start
            for index, period in enumerate(contract.periods):
                until = min(price.end, period.effective_until or price.end)
                if period.effective_from <= cursor < until:
                    market, buy, sell = _effective_rates(price, period)
                    result.append(
                        TariffEvidence(
                            cursor,
                            until,
                            market,
                            buy,
                            sell,
                            price.kind.value,
                            price.native_resolution_minutes,
                            price.source_id,
                            price.source_version,
                            contract.version,
                            index,
                        )
                    )
                    cursor = until
                if cursor == price.end:
                    break
            if cursor != price.end:
                raise ValueError("Contract coverage gap")
        return tuple(result)
