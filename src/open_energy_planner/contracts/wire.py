"""Strict JSON translation for app-owned contract settings and previews."""

from dataclasses import asdict
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from open_energy_planner.contracts.bonus import BonusRule, CounterBook, CounterSeed, nonnegative
from open_energy_planner.contracts.calculation.condition import (
    ComparisonCondition,
    ComparisonOperator,
)
from open_energy_planner.contracts.calculation.formula import Formula
from open_energy_planner.contracts.model import ContractPeriod, ContractSchedule
from open_energy_planner.contracts.windows import MONTHS_PER_YEAR, ClockWindow
from open_energy_planner.installation.location import ReferencePlace
from open_energy_planner.prices.adapters.home_assistant_tariffs import script_entity

MAX_CONTRACT_RULE_ITEMS = 64
RATE_EXAMPLE_PRICES_EUR_PER_KWH = (-0.2, -0.1, 0.0, 0.1, 0.2)
_INSTALLATION_TIMEZONE_REQUIRED = (
    "Home Assistant installation timezone is required for calendar dates"
)


class ContractFieldIssue(StrEnum):
    """Fixed correction messages for fields in submitted price and bonus rules."""

    IMPORT_FORMULA = "Price rule {0}: Correct the import formula."
    EXPORT_FORMULA = "Price rule {0}: Correct the export formula."
    START = "Price rule {0}: Enter a valid rule start date."
    END = "Price rule {0}: Enter a valid rule end date."
    CONTRACT_START = "Price rule {0}: Enter a valid contract start date."
    BONUS_START = "Bonus rule {0}: Enter a valid rule start date."
    BONUS_FORMULA = "Bonus rule {0}: Correct the extra export rate formula."
    BONUS_SETTINGS = "Bonus rule {0}: Check the bonus settings."
    PRICE_TIMEZONE = "Price rule {0}: The Home Assistant installation timezone is required."
    BONUS_TIMEZONE = "Bonus rule {0}: The Home Assistant installation timezone is required."
    BONUS_CAP = "Bonus rule {0}: Enter a valid annual export cap."
    BONUS_EXPORT_PROTECTION = "Bonus rule {0}: Battery export protection must be boolean."
    BONUS_LOCATION = "Bonus rule {0}: Only daylight windows accept a reference location."


_BONUS_FIELD_ISSUES = {
    "Battery export protection must be boolean": ContractFieldIssue.BONUS_EXPORT_PROTECTION,
    "Only daylight windows accept a reference location": ContractFieldIssue.BONUS_LOCATION,
}


class ContractFieldError(ValueError):
    """Identify a rejected input using a fixed message and its one-based rule number."""

    def __init__(self, issue: ContractFieldIssue, rule_number: int):
        """Keep field and rule context separate from the underlying exception."""
        self.issue = issue
        self.rule_number = rule_number
        super().__init__(self.public_message)

    @property
    def public_message(self):
        """Format only application-owned text and the position in the submitted list."""
        return self.issue.format(self.rule_number)


def effective_instant(value: str, timezone: str | None) -> datetime:
    """Resolve an HA-local calendar date or retain an explicit absolute timestamp.

    Args:
        value: ISO calendar date or timezone-aware timestamp.
        timezone: Discovered HA installation zone. Required for calendar dates.

    Raises:
        ValueError: The date has no known installation zone or no real midnight.
    """
    if isinstance(value, str) and len(value) == 10:
        if not timezone:
            raise ValueError(_INSTALLATION_TIMEZONE_REQUIRED)
        day = date.fromisoformat(value)
        local = datetime.combine(day, datetime.min.time(), ZoneInfo(timezone))
        if local.astimezone(UTC).astimezone(local.tzinfo).replace(tzinfo=None) != local.replace(
            tzinfo=None
        ):
            raise ValueError("The selected date has no midnight in the Home Assistant timezone")
        return local
    return datetime.fromisoformat(value)


def parse_contract(
    body: dict, recorded_at: datetime, *, installation_timezone=None, validate_examples=True
) -> ContractSchedule:
    """Validate complete dated price rules without silently dropping unsupported terms.

    Args:
        body: Contract document. Each period may carry its supplier contract start,
            separately from its rule start. Both accept calendar dates or absolute timestamps.
        recorded_at: Absolute recording instant of this immutable revision.
        installation_timezone: HA zone, required for calendar dates. Overrides bonus zones.
        validate_examples: Check all five current display samples for new admission.
            Archive restoration retains its original three-sample validation policy.

    Raises:
        ValueError: Unsupported fields, invalid dates/formulas, discontinuous periods or
            inconsistent bonus counter policies. Nonexistent local midnights are rejected.
    """
    allowed = {
        "contract_id",
        "market_area",
        "currency",
        "periods",
        "expected_version",
        "tariff_script",
        "bonuses",
    }
    if not isinstance(body, dict) or set(body) - allowed:
        raise ValueError("Unsupported contract fields")
    periods = body.get("periods")
    if not isinstance(periods, list) or not 1 <= len(periods) <= MAX_CONTRACT_RULE_ITEMS:
        raise ValueError("Expected 1-64 contract periods")
    converted = tuple(
        _parse_tariff_period(period, installation_timezone, rule_number)
        for rule_number, period in enumerate(periods, start=1)
    )
    result = ContractSchedule(
        body["contract_id"],
        body["market_area"],
        body["currency"],
        recorded_at,
        converted,
        parse_bonuses(
            body.get("bonuses", []),
            installation_timezone=installation_timezone,
            periods=converted,
            contract_id=body["contract_id"],
        ),
        tariff_script=script_entity(body["tariff_script"])
        if body.get("tariff_script") is not None
        else None,
    )
    # This mandatory preview catches undefined arithmetic at positive/zero/negative prices.
    # Every actual input is checked again. Samples cannot prove all prices valid.
    if result.tariff_script is None:
        if validate_examples:
            _validate_rate_examples(result)
        else:
            result.preview()
    return result


def _rule_date(value, timezone, issue, rule_number):
    """Decode a submitted boundary and report the exact date field on failure."""
    try:
        instant = effective_instant(value, timezone)
        if instant.utcoffset() is None:
            raise ValueError("An absolute timestamp requires a timezone")
        return instant
    except (ValueError, TypeError, KeyError, OverflowError) as error:
        if error.args == (_INSTALLATION_TIMEZONE_REQUIRED,):
            issue = (
                ContractFieldIssue.BONUS_TIMEZONE
                if issue is ContractFieldIssue.BONUS_START
                else ContractFieldIssue.PRICE_TIMEZONE
            )
        raise ContractFieldError(issue, rule_number) from error


def _rule_formula(value, issue, rule_number):
    """Compile a submitted expression without exposing its contents on failure."""
    try:
        return Formula(value)
    except ValueError as error:
        raise ContractFieldError(issue, rule_number) from error


def _parse_tariff_period(period, installation_timezone, rule_number):
    """Decode one period with its own rule and supplier start boundaries."""
    required = {
        "effective_from",
        "effective_until",
        "import_formula",
        "export_formula",
    }
    if (
        not isinstance(period, dict)
        or not required <= set(period)
        or set(period) - required - {"contract_start", "name"}
    ):
        raise ValueError("Unsupported contract period")
    return ContractPeriod(
        _rule_date(
            period["effective_from"], installation_timezone, ContractFieldIssue.START, rule_number
        ),
        _rule_date(
            period["effective_until"], installation_timezone, ContractFieldIssue.END, rule_number
        )
        if period["effective_until"] is not None
        else None,
        _rule_formula(period["import_formula"], ContractFieldIssue.IMPORT_FORMULA, rule_number),
        _rule_formula(period["export_formula"], ContractFieldIssue.EXPORT_FORMULA, rule_number),
        _rule_date(
            period["contract_start"],
            installation_timezone,
            ContractFieldIssue.CONTRACT_START,
            rule_number,
        )
        if period.get("contract_start") is not None
        else None,
        name=period.get("name"),
    )


def _validate_rate_examples(contract):
    """Reject undefined illustrative rates and identify the affected rule and formula."""
    document = contract_document(contract)
    for rule_number, samples in enumerate(document["preview"], start=1):
        for sample in samples:
            if sample["buy_price"] is None:
                raise ContractFieldError(ContractFieldIssue.IMPORT_FORMULA, rule_number)
            if sample["sell_price"] is None:
                raise ContractFieldError(ContractFieldIssue.EXPORT_FORMULA, rule_number)
    for rule_number, bonus in enumerate(document.get("bonus_preview", []), start=1):
        if any(sample.get("issue") for sample in bonus["samples"]):
            raise ContractFieldError(ContractFieldIssue.BONUS_SETTINGS, rule_number)


def rate_example(market, calculators):
    """Keep undefined illustrative rates unknown without hiding saved contract evidence.

    Existing contracts were validated at three prices. The two extra display
    samples must not make a previously readable or successfully saved rule fail.
    Actual planning prices still pass the existing independent validation.

    Args:
        market: Illustrative spot price in EUR/kWh.
        calculators: Output names mapped to callables that accept the spot price
            and calculate one rate in EUR/kWh.

    Returns:
        A mapping containing the market price and each calculated rate. If a
        calculator raises ValueError or ArithmeticError, its rate is None and
        issue is undefined_rate_example. A calculated zero remains zero.
    """
    sample = {"market": market}
    for name, calculate in calculators.items():
        try:
            sample[name] = calculate(market)
        except (ValueError, ArithmeticError):
            sample[name] = None
            sample["issue"] = "undefined_rate_example"
    return sample


def _tariff_period_document(period):
    """Preserve the editable period boundaries and original formula text."""
    return {
        "effective_from": period.effective_from.isoformat(),
        "effective_until": period.effective_until.isoformat()
        if period.effective_until
        else None,
        "import_formula": period.import_formula.text,
        "export_formula": period.export_formula.text,
        **({"name": period.name} if period.name else {}),
        **(
            {"contract_start": period.contract_start.isoformat()}
            if period.contract_start
            else {}
        ),
    }


def contract_document(contract: ContractSchedule | None) -> dict:
    """Expose original text, recorded/effective times, version and illustrative preview."""
    if contract is None:
        return {"status": "not_configured", "version": None}
    document = {
        "status": "configured",
        "version": contract.version,
        "contract_id": contract.contract_id,
        "market_area": contract.market_area,
        "currency": contract.currency,
        "recorded_at": contract.recorded_at.isoformat(),
        "periods": [_tariff_period_document(period) for period in contract.periods],
        "preview": [
            [
                rate_example(
                    market,
                    {
                        "buy_price": period.import_formula.evaluate,
                        "sell_price": period.export_formula.evaluate,
                    },
                )
                for market in RATE_EXAMPLE_PRICES_EUR_PER_KWH
            ]
            for period in (contract.periods if contract.tariff_script is None else ())
        ],
    }
    if contract.tariff_script is not None:
        document["tariff_script"] = contract.tariff_script
    if contract.bonuses:
        document["bonuses"] = [bonus_document(rule) for rule in contract.bonuses]
    if contract.bonuses and contract.tariff_script is None:
        document["bonus_preview"] = [
            {
                "rule_id": rule.rule_id,
                "effective_from": rule.effective_from.isoformat(),
                "scope": "rate_and_price_condition_only",
                "samples": [
                    rate_example(
                        market,
                        {
                            "extra_rate": lambda market, bonus_rule=rule: bonus_rule.extra_rate(
                                market, bonus_rule.effective_from, check_window=False
                            )
                        },
                    )
                    for market in RATE_EXAMPLE_PRICES_EUR_PER_KWH
                ],
            }
            for rule in contract.bonuses
        ]
    return document


_BONUS_RULE_FIELDS = {
    "rule_id",
    "effective_from",
    "rate_formula",
    "cap_kwh",
    "timezone",
    "reset_month",
    "reset_day",
    "price_condition",
    "window",
    "start_time",
    "end_time",
    "monthly_schedule",
    "daylight_location",
    "prevent_battery_export",
}


def parse_bonuses(values, *, installation_timezone=None, periods=(), contract_id=None):
    """Translate bonus rules using the owning price rule's supplier contract boundary.

    Args:
        values: Strict bonus dictionaries. Optional technical IDs retain archived provenance.
        installation_timezone: HA zone replacing client bonus zones, required for calendar dates.
        periods: Ordered typed price rules supplying contract-start context.
        contract_id: App-managed identity used to derive stable opaque IDs for a supplier contract.

    Raises:
        ValueError: Unsupported fields, invalid dates, formulas, comparisons or reset policies.
            Date-only values require a usable installation zone and a real local midnight.
    """
    if not isinstance(values, list) or len(values) > MAX_CONTRACT_RULE_ITEMS:
        raise ValueError("Expected at most 64 bonus rules")
    bonuses = []
    for rule_number, raw in enumerate(values, start=1):
        try:
            data = _parse_bonus_fields(raw, installation_timezone, rule_number)
            _bind_bonus_owner(data, periods, contract_id)
            bonuses.append(BonusRule(**data))
        except ContractFieldError:
            raise
        except (ValueError, TypeError, KeyError, OverflowError) as error:
            reason = error.args[0] if len(error.args) == 1 and type(error.args[0]) is str else None
            issue = _BONUS_FIELD_ISSUES.get(reason, ContractFieldIssue.BONUS_SETTINGS)
            raise ContractFieldError(issue, rule_number) from error
    return tuple(bonuses)


def _parse_bonus_fields(raw, installation_timezone, rule_number):
    """Decode the submitted fields before the caller binds the owning tariff."""
    if not isinstance(raw, dict) or set(raw) - _BONUS_RULE_FIELDS:
        raise ValueError("Unsupported bonus fields")
    data = dict(raw)
    if installation_timezone is not None:
        data["timezone"] = installation_timezone
    data["effective_from"] = _rule_date(
        data.get("effective_from"),
        installation_timezone,
        ContractFieldIssue.BONUS_START,
        rule_number,
    )
    data["rate_formula"] = _rule_formula(
        data.get("rate_formula"), ContractFieldIssue.BONUS_FORMULA, rule_number
    )
    try:
        data["cap_kwh"] = nonnegative(data.get("cap_kwh"))
    except ValueError as error:
        raise ContractFieldError(ContractFieldIssue.BONUS_CAP, rule_number) from error
    if data.get("price_condition") is not None:
        data["price_condition"] = _parse_bonus_condition(data["price_condition"])
    if "monthly_schedule" in data:
        data["monthly_schedule"] = _parse_monthly_bonus_schedule(data["monthly_schedule"])
    if data.get("daylight_location") is not None:
        data["daylight_location"] = ReferencePlace(**data["daylight_location"])
    return data


def _bind_bonus_owner(data, periods, contract_id):
    """Derive the supplier identity from the tariff owning this bonus start."""
    owner = next(
        (period for period in reversed(periods) if period.effective_from <= data["effective_from"]),
        None,
    )
    if owner is None or owner.contract_start is None:
        return
    data["contract_start"] = owner.contract_start
    if not data.get("rule_id"):
        data["rule_id"] = uuid5(
            NAMESPACE_URL, f"oep:{contract_id}:{owner.contract_start.isoformat()}"
        ).hex


def _parse_bonus_condition(condition):
    """Require an explicit decimal comparison without changing the authored formula."""
    if not isinstance(condition, dict) or set(condition) != {
        "expression",
        "operator",
        "threshold",
    }:
        raise ValueError("Expected an explicit price comparison")
    if type(condition["threshold"]) not in (str, int, float):
        raise ValueError("Comparison threshold must be a decimal price")
    try:
        return ComparisonCondition(
            Formula(condition["expression"]),
            ComparisonOperator(condition["operator"]),
            Decimal(str(condition["threshold"])),
        )
    except InvalidOperation as error:
        raise ValueError("Invalid comparison threshold") from error


def _parse_monthly_bonus_schedule(schedule):
    """Decode twelve exact local-clock entries while preserving disabled months."""
    if not isinstance(schedule, list) or len(schedule) != MONTHS_PER_YEAR:
        raise ValueError("Monthly schedule requires twelve months")
    entries = []
    for entry in schedule:
        if entry is not None and (
            not isinstance(entry, dict) or set(entry) != {"start_time", "end_time"}
        ):
            raise ValueError("Expected a monthly clock range or null")
        entries.append(ClockWindow(**entry) if entry is not None else None)
    return tuple(entries)


def bonus_document(rule):
    """Preserve the original separate extra-rate and comparison for a dated bonus rule."""
    data = asdict(rule)
    if not rule.prevent_battery_export:
        data.pop("prevent_battery_export")
    if rule.monthly_schedule:
        data["monthly_schedule"] = list(data["monthly_schedule"])
    else:
        data.pop("monthly_schedule")
    if rule.daylight_location is None:
        data.pop("daylight_location")
    data.pop("contract_start")  # Derived from the owning price rule, never an independent setting.
    data["effective_from"] = rule.effective_from.isoformat()
    data["rate_formula"] = rule.rate_formula.text
    data["price_condition"] = (
        {
            "expression": rule.price_condition.expression.text,
            "operator": rule.price_condition.operator.value,
            "threshold": str(rule.price_condition.threshold),
        }
        if rule.price_condition
        else None
    )
    return data


def parse_counters(body, recorded_at):
    """Require explicit confirmed per-rule/per-period seed and cumulative export-meter provenance."""
    if not isinstance(body, dict) or set(body) - {"seeds", "expected_version"}:
        raise ValueError("Unsupported counter fields")
    values = body.get("seeds")
    if not isinstance(values, list) or not 1 <= len(values) <= MAX_CONTRACT_RULE_ITEMS:
        raise ValueError("Expected 1-64 counter seeds")
    return CounterBook(recorded_at, tuple(_parse_counter_seed(raw) for raw in values))


def _parse_counter_seed(raw):
    """Normalize a single legacy or statistics-backed seed after checking its fields."""
    if not isinstance(raw, dict) or set(raw) - {"component_meters", "statistics"} != {
        "rule_id",
        "period_start",
        "used_kwh",
        "meter_kwh",
        "entity_id",
        "observed_at",
    }:
        raise ValueError("Invalid counter seed fields")
    data = dict(raw)
    if data.get("statistics") is not None:
        from open_energy_planner.contracts.bonus_statistics import StatisticsBasis

        data["statistics"] = StatisticsBasis.parse(data["statistics"])
    else:
        data.pop("statistics", None)
    for key in ("period_start", "observed_at"):
        data[key] = datetime.fromisoformat(data[key])
    return CounterSeed(**data)


def counter_document(book):
    """Expose the confirmed version and seeds without advancing them from a proposed plan."""
    if book is None:
        return {"status": "not_configured", "version": None}
    return {
        "status": "configured",
        "version": book.version,
        "recorded_at": book.recorded_at.isoformat(),
        "seeds": [
            {
                **{
                    key: value
                    for key, value in asdict(seed).items()
                    if key not in ("component_meters", "statistics") or value
                },
                "period_start": seed.period_start.isoformat(),
                "observed_at": seed.observed_at.isoformat(),
                **({"statistics": seed.statistics.document()} if seed.statistics else {}),
            }
            for seed in book.seeds
        ],
    }
