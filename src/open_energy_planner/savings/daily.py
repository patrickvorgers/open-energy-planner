"""Close measured local days independently of retained complete plans.

Daily reports contain compact monetary/energy totals and calendar checkpoints.
Raw quarters remain temporary evidence during three complete local
recovery days. Missing evidence never becomes zero or a whole-day extrapolation.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from math import fsum
from zoneinfo import ZoneInfo

from open_energy_planner.core.calendar import day_window
from open_energy_planner.demand.calculation.model import EnergyTerm
from open_energy_planner.installation.location import SiteLocation
from open_energy_planner.prices.model import PriceBasis

from .accounting import bill, measured_cash_flows
from .inventory import historical_batteries
from .meter_timing import read_timing, timed_rows
from .model import (
    CASH_COMPONENTS,
    CASH_POLICY_VERSION,
    DAILY_PROGRESS_DOCUMENT,
    MISSING_MEASUREMENTS,
    PendingSettlement,
    parse_frame,
)
from .runtime import (
    INVALID_SETTLEMENT_EVIDENCE,
    PENDING_SETTLEMENT_MESSAGES,
    capture_start,
    settlement_issue,
    version,
)
from .storage.adapters.sqlalchemy import TOTAL_KEYS, stamp

RECOVERY_CALENDAR_DAYS = 3
DAILY_POLICY_VERSION = CASH_POLICY_VERSION
SCENARIOS = ("actual", "without_battery")
MISSING_ACCOUNT = "Required prices or physical evidence are unavailable."
TIMEZONE_PAUSE_MESSAGE = "Historical savings are paused because the Home Assistant timezone changed. Restore the original Home Assistant timezone to resume. Existing daily results are retained."
CONTRACT_PREREQUISITE_MESSAGE = "Contract configuration is required for settlement"
LOCATION_PREREQUISITE_MESSAGE = (
    "Installation location is required for settlement. Configure the location under Installation"
)
PREREQUISITE_MESSAGES = (CONTRACT_PREREQUISITE_MESSAGE, LOCATION_PREREQUISITE_MESSAGE)


class SavingsPrerequisiteMissing(ValueError):
    """Pause daily work with owned configuration guidance instead of reporting successful idle processing."""

    def __init__(self, *, contract_missing):
        """Select only a fixed owned message. Arbitrary exception values never become public guidance."""
        self.issue = (
            CONTRACT_PREREQUISITE_MESSAGE if contract_missing else LOCATION_PREREQUISITE_MESSAGE
        )
        super().__init__(self.issue)


class SavingsTimezoneChanged(ValueError):
    """Pause calendar-dependent processing until the original installation timezone is restored."""


@dataclass(frozen=True)
class DailyCalculation:
    """Group the calendar, contract and evaluation inputs for one measured day."""

    day: str
    timezone: str
    contract: object
    now: datetime
    initial: datetime


def finalization_time(day, timezone):
    """Allow three complete local calendar days after the measured day, including DST transitions."""
    following = datetime.fromisoformat(day).date() + timedelta(days=RECOVERY_CALENDAR_DAYS + 1)
    return day_window(following.isoformat(), timezone)[0]


def empty_scenario():
    """Keep absent totals distinct from a valid measured zero."""
    return {
        "totals": None,
        "coverage_seconds": 0.0,
        "estimated_seconds": 0.0,
        "missing": [],
    }


def missing(scenario, start, end, reason):
    """Coalesce adjacent missing ranges with the same owned reason without losing their coverage."""
    if end <= start:
        return
    ranges = scenario["missing"]
    if ranges and ranges[-1]["end"] == start.isoformat() and ranges[-1]["reason"] == reason:
        ranges[-1]["end"] = end.isoformat()
    else:
        ranges.append({"start": start.isoformat(), "end": end.isoformat(), "reason": reason})


def _record_missing_interval(scenarios, start, end, reason):
    """Mark the same input gap across all scenarios while keeping separate coverage."""
    for scenario in scenarios.values():
        missing(scenario, start, end, reason)


def include(scenario, result, frame, estimated):
    """Add accepted cash/energy totals with independent reconstruction coverage."""
    seconds = (frame.end - frame.start).total_seconds()
    scenario["totals"] = {
        key: fsum((scenario["totals"][key] if scenario["totals"] else 0.0, result[key]))
        for key in TOTAL_KEYS
        if key in result
    }
    scenario["coverage_seconds"] += seconds
    scenario["estimated_seconds"] += seconds if estimated else 0.0


@dataclass(slots=True)
class _FrameAccounting:
    """Hold tariff evidence and each scenario's independent outcome for one fragment."""

    price_versions: set[str]
    accepted: dict = field(default_factory=dict)
    missing_reasons: dict = field(default_factory=dict)
    comparison_estimated: bool = False


class _MeasuredTotals:
    """Collect independently covered energy and cash for one local day."""

    def __init__(self):
        """Initialize independent coverage and cash totals for one local day."""
        self.scenarios = {kind: empty_scenario() for kind in SCENARIOS}
        self.cash = {
            "actual_cost": None,
            "without_battery_cost": None,
            "savings": None,
            "coverage_seconds": 0.0,
            "estimated_seconds": 0.0,
        }
        self.matched_components = {kind: dict.fromkeys(CASH_COMPONENTS, 0.0) for kind in SCENARIOS}
        self.energy = {
            key: {"kwh": None, "coverage_seconds": 0.0}
            for key in ("grid_import", "grid_export", "household", "solar_ac")
        }
        self.price_versions = set()

    def _include_matched_cash(self, accepted, frame, estimated):
        """Count only time and cash shared by both valid scenarios."""
        if all(kind in accepted for kind in SCENARIOS):
            for kind, components in self.matched_components.items():
                for component in components:
                    components[component] = fsum((components[component], accepted[kind][component]))
            actual_cost = accepted["actual"]["grid_cash"]
            without_cost = accepted["without_battery"]["grid_cash"]
            for key, value in (
                ("actual_cost", actual_cost),
                ("without_battery_cost", without_cost),
                ("savings", without_cost - actual_cost),
            ):
                self.cash[key] = fsum((self.cash[key] or 0.0, value))
            seconds = (frame.end - frame.start).total_seconds()
            self.cash["coverage_seconds"] += seconds
            self.cash["estimated_seconds"] += seconds if estimated else 0.0

    def record(self, frame, priced):
        """Accumulate accepted scenario totals and track unmatched or reconstructed coverage."""
        accepted = priced.accepted
        estimated = frame.quality != "recorded" or any(
            len(result["tariffs"]) > 1 for result in accepted.values()
        )
        for kind, scenario in self.scenarios.items():
            if kind in accepted:
                include(
                    scenario,
                    accepted[kind],
                    frame,
                    estimated or (kind == "without_battery" and priced.comparison_estimated),
                )
            else:
                missing(
                    scenario,
                    frame.start,
                    frame.end,
                    priced.missing_reasons.get(kind, MISSING_ACCOUNT),
                )
        self._include_matched_cash(accepted, frame, estimated or priced.comparison_estimated)


def _complete_measured_coverage(scenarios, start, end):
    """Label each scenario against the actual duration of its local day."""
    expected = (end - start).total_seconds()
    for scenario in scenarios.values():
        covered = scenario["coverage_seconds"]
        if covered == expected:
            scenario["status"] = "complete"
        else:
            scenario["status"] = "partial" if covered else "unavailable"
    return expected


def _market_check(store, plans, start, end):
    """Validate a frame's market, reading historical plan metadata only when needed."""
    historical_market = _historical_market_lookup(store, plans, start, end)

    def check(context, frame_start, contract):
        """Reject unresolved or mismatched market identities before billing."""
        market = context.get("market_identity")
        if market is None:
            market = historical_market(frame_start)
        if not all(key in market for key in ("currency", "market_area")):
            raise PendingSettlement("Historical market identity is unresolved")
        if any(
            market.get(key, getattr(contract, key)) != getattr(contract, key)
            for key in ("currency", "market_area")
        ):
            raise PendingSettlement("Historical market identity changed")

    return check


def _historical_market_activations(store, start, end):
    """Keep the plan at day start and each later activation with a plan identity."""
    activations = [(start, store.context_plan(start))]
    for item in store.activations(start, end):
        if not item["plan_id"]:
            continue
        activated_at = datetime.fromisoformat(item["activated_at"])
        if activated_at > start:
            activations.append((activated_at, item["plan_id"]))
    return activations


def _historical_market_lookup(store, plans, start, end):
    """Reuse the first bounded activation read and each original plan's market metadata."""
    activations = None
    markets = {}

    def lookup(frame_start):
        """Find the active archived plan without guessing its market from prices."""
        nonlocal activations
        if activations is None:
            activations = _historical_market_activations(store, start, end)
        identity = next(
            (plan_id for instant, plan_id in reversed(activations) if instant <= frame_start),
            None,
        )
        if identity not in markets:
            original = plans.get_context(identity) if identity else None
            markets[identity] = (
                {key: original[key] for key in ("currency", "market_area") if key in original}
                if original
                else {}
            )
        return markets[identity]

    return lookup


def _measured_rows(store, cursor, end):
    """Page original rows in chronological order and reject overlaps before billing."""
    while cursor < end:
        rows = store.frames(cursor, end=end)
        if not rows:
            break
        for row in rows:
            frame = parse_frame(row["frame"])
            if frame.start < cursor or frame.end > end:
                raise ValueError("Daily settlement frames overlap calendar boundaries")
            yield frame, row
            cursor = frame.end


def _finalize_report(report, upgrade, previous, now):
    """Apply calendar finality to the durable evidence."""
    timezone = report["timezone"]
    report["finalizes_after"] = max(
        finalization_time(report["day"], timezone),
        finalization_time(upgrade["day"], timezone),
    ).isoformat()
    report["finalized_at"] = (
        now.isoformat()
        if (
            now >= datetime.fromisoformat(report["finalizes_after"])
            and (previous is None or previous["finalized_at"] is not None)
        )
        else None
    )


def _evidence_version(report):
    """Hash the complete report independently of evaluation and sealing times."""
    return version(
        {
            key: value
            for key, value in report.items()
            if key not in ("evaluated_at", "finalized_at", "evidence_version")
        }
    )


class DailySavings:
    """Serialize one completed calendar day per worker round using the existing settlement lock."""

    def __init__(self, runtime):
        """Borrow app-owned calculation services and stores. No independent engine or scheduler is created."""
        self.runtime = runtime
        self.store = runtime.store
        self.documents = runtime.documents

    def overview(self, start, end):
        """Read matching measured-cash totals without mixing legacy economic/reference policies."""
        cash, reports, count = self.store.daily_overview(start, end)
        reports = [
            {
                key: value
                for key, value in report.items()
                if key not in {"checkpoint", "battery_sources"}
            }
            for report in reports
        ]
        return {
            "daily": True,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "days": reports,
            "day_count": count,
            "details_truncated": len(reports) < count,
            "currency": cash["currency"],
            "cash": cash,
            "issue": self.runtime.issue,
        }

    def process(self, contract, now, location):
        """Revisit provisional days chronologically, then seal due days before any retention is allowed."""
        first = self.store.first_activation()
        if first is None:
            return None
        if contract is None or location is None:
            raise SavingsPrerequisiteMissing(contract_missing=contract is None)
        timezone = location.timezone
        zone = ZoneInfo(timezone)
        today = now.astimezone(zone).date()
        progress, upgrade = self._daily_progress(timezone, today)
        initial = capture_start(datetime.fromisoformat(first))
        day = self._settlement_day(progress, initial, zone, today)
        if day >= today:
            return None
        start, _end = day_window(day.isoformat(), timezone)
        previous = self.store.day(before=start, latest=True)
        if previous and previous["end"] != start.isoformat():
            raise ValueError("Daily savings calendar continuity is unavailable")
        calculation = DailyCalculation(day.isoformat(), timezone, contract, now, initial)
        report = self._report_for_day(calculation, start, _end)
        _finalize_report(report, upgrade, previous, now)
        self._retain_battery_sources(report, start, _end)
        report["evidence_version"] = _evidence_version(report)
        self._publish_day(day, _end, report)
        return report

    def _retain_battery_sources(self, report, start, end):
        """Seal compact battery bindings before temporary calculation contexts expire."""
        if report["finalized_at"] is None:
            return
        try:
            sources = historical_batteries(self.store, self.runtime.plans, (start, end), report)
        except (OSError, ValueError, TypeError, LookupError, AttributeError):
            return
        if sources["batteries"] is not None or sources["energy_meters"] is not None:
            report["battery_sources"] = sources

    def _report_for_day(self, calculation, start, end):
        """Refresh measured energy while preserving cash already priced under a market source."""
        current = self.calculate(calculation)
        if calculation.contract.price_basis is PriceBasis.EFFECTIVE:
            retained = self.store.day(after=start, before=end, finalized=False)
            if retained and (retained.get("cash") or {}).get("coverage_seconds"):
                return {
                    **retained,
                    "energy": current["energy"],
                    "evaluated_at": current["evaluated_at"],
                }
        return current

    def _daily_progress(self, timezone, today):
        """Prepare the chronological cursor and freeze the original local calendar."""
        progress = (
            self.documents.read(DAILY_PROGRESS_DOCUMENT)
            if self.documents.exists(DAILY_PROGRESS_DOCUMENT)
            else None
        )
        if progress and progress["timezone"] != timezone:
            # Historical calendar identities cannot be silently reassigned to another day.
            raise SavingsTimezoneChanged
        if (
            self.runtime.issue == TIMEZONE_PAUSE_MESSAGE
            or self.runtime.issue in PREREQUISITE_MESSAGES
        ):
            self.runtime.issue, self.runtime.attention = None, False
        if not self.documents.exists("daily-upgrade.json"):
            self.documents.write(
                "daily-upgrade.json", {"day": today.isoformat(), "timezone": timezone}
            )
        return progress, self.documents.read("daily-upgrade.json")

    def _settlement_day(self, progress, initial, zone, today):
        """Follow the checkpoint and revisit the oldest provisional day once caught up."""
        day = (
            datetime.fromisoformat(progress["next"]).date()
            if progress
            else initial.astimezone(zone).date()
        )
        if day >= today:
            provisional = self.store.day(finalized=False)
            latest = self.store.day(latest=True)
            day = (
                datetime.fromisoformat(provisional["day"]).date()
                if provisional
                else datetime.fromisoformat(latest["day"]).date() + timedelta(days=1)
                if latest
                else initial.astimezone(zone).date()
            )
        return day

    @staticmethod
    def _publication_message(report):
        """Give a single actionable daily summary once recovery has finalized a gap."""
        if not report["finalized_at"]:
            return "Provisional daily savings were updated. Missing evidence remains visible during recovery."
        if report["cash"]["coverage_seconds"] < report["expected_seconds"]:
            return "Daily savings were finalized with partial coverage. Open Savings to inspect the first recorded gap and check the corresponding Home Assistant statistics."
        return "Daily savings were finalized with their recorded coverage."

    def _publish_day(self, day, end, report):
        """Persist the report and next checkpoint before emitting a meaningful activity event."""
        current = self.store.day(before=end, latest=True)
        unchanged = (
            current
            and current["start"] == report["start"]
            and current.get("evidence_version") == report["evidence_version"]
        )
        if unchanged:
            report["evaluated_at"] = current["evaluated_at"]
        self.store.put_day(report, self.documents, (day + timedelta(days=1)).isoformat())
        if self.runtime.events and (
            not unchanged or bool(current["finalized_at"]) != bool(report["finalized_at"])
        ):
            from ..activities.events import Outcome

            with self.runtime.events.thread_attempt(
                "settlement",
                "settlement",
                "Publish daily savings",
                context={"start": report["start"], "end": report["end"]},
                failure="Daily savings publication could not be recorded. Check storage diagnostics.",
            ) as identity:
                self.runtime.events.finish_thread(
                    identity,
                    Outcome.COMPLETED,
                    self._publication_message(report),
                    usable=True,
                )

    def calculate(self, calculation):
        """Estimate costs independently for each measured quarter.

        Apply the dated bonus rate and payment conditions without the export
        volume cap. Missing evidence affects only the quarter that requires it.
        """
        day, timezone, contract, now, initial = (
            calculation.day,
            calculation.timezone,
            calculation.contract,
            calculation.now,
            calculation.initial,
        )
        self.runtime.issue, self.runtime.attention = None, False
        start, end = day_window(day, timezone)
        market_rows = (
            self.store.published(start, end, contract.market_area, contract.currency)
            if contract.price_basis is PriceBasis.MARKET
            else ()
        )
        totals = _MeasuredTotals()
        cursor = max(start, initial)
        if cursor > start:
            _record_missing_interval(
                totals.scenarios, start, min(end, cursor), "Comparison had not started yet."
            )
        tariff_evidence = (
            contract,
            market_rows,
            _market_check(self.store, self.runtime.plans, start, end),
        )
        rows = timed_rows(
            _measured_rows(self.store, cursor, end),
            read_timing(self.documents),
            lambda frame, context: self._timing_priceable(frame, context, tariff_evidence),
        )
        for frame, row, comparison_frame in rows:
            if frame.start > cursor:
                _record_missing_interval(
                    totals.scenarios, cursor, frame.start, MISSING_MEASUREMENTS
                )
            priced = self._price_frame(
                (frame, comparison_frame), row["context"], tariff_evidence, totals
            )
            totals.record(frame, priced)
            cursor = frame.end
        if cursor < end:
            _record_missing_interval(totals.scenarios, cursor, end, MISSING_MEASUREMENTS)
        expected = _complete_measured_coverage(totals.scenarios, start, end)
        return {
            "day": day,
            "timezone": timezone,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "expected_seconds": expected,
            "evaluated_at": now.isoformat(),
            "finalized_at": None,
            "policy": DAILY_POLICY_VERSION,
            "accounting_policy": DAILY_POLICY_VERSION,
            "day_plan_id": self.runtime.plans.day_plan(start, end),
            "contract_version": contract.version,
            "published_price_versions": sorted(totals.price_versions),
            "currency": contract.currency,
            "market_area": contract.market_area,
            "energy": totals.energy,
            "scenarios": totals.scenarios,
            "cash": totals.cash,
            "matched_components": totals.matched_components
            if totals.cash["coverage_seconds"]
            else None,
            "checkpoint": {"end": end.isoformat()},
        }

    @staticmethod
    def _timing_priceable(frame, context, tariff_evidence):
        """Admit an energy shift only when both sides can enter the cash comparison."""
        contract, market_rows, check_market = tariff_evidence
        try:
            check_market(context, frame.start, contract)
            prices, site = _frame_tariffs(frame, context, market_rows)
            flows = measured_cash_flows(frame, context["bindings"])
            for kind in ("actual", "without_battery"):
                bill(contract, frame, flows[kind], prices, site, bonus_usage=None)
        except (ValueError, KeyError, TypeError):
            return False
        return True

    def _price_frame(self, frames, context, tariff_evidence, totals):
        """Keep measured energy and price eligible scenarios, recording frame-wide evidence failures."""
        frame, comparison_frame = frames
        contract, market_rows, check_market = tariff_evidence
        priced = _FrameAccounting(
            totals.price_versions, comparison_estimated=comparison_frame is not None
        )
        try:
            bindings = context["bindings"]
            add_energy(totals.energy, frame, bindings)
            if contract.price_basis is PriceBasis.EFFECTIVE:
                raise PendingSettlement("Historical effective tariffs are unavailable")
            check_market(context, frame.start, contract)
            self._bill_frame(frames, context, (contract, market_rows), priced)
        except (ValueError, KeyError, TypeError) as error:
            reason = self._problem(error)
            priced.missing_reasons = dict.fromkeys(SCENARIOS, reason)
        return priced

    def _bill_frame(self, frames, context, tariff_evidence, priced):
        """Price each available scenario while retaining independent failures."""
        frame, comparison_frame = frames
        contract, market_rows = tariff_evidence
        bindings = context["bindings"]
        flows = {}
        flows["actual"] = (
            fsum(frame.channels[entity] for entity in bindings["imports"]),
            fsum(frame.channels[entity] for entity in bindings["exports"]),
        )
        try:
            flows["without_battery"] = measured_cash_flows(comparison_frame or frame, bindings)[
                "without_battery"
            ]
        except (ValueError, KeyError, TypeError) as error:
            priced.missing_reasons["without_battery"] = self._problem(error)
        prices, site = _frame_tariffs(frame, context, market_rows)
        for kind, (imported, exported) in flows.items():
            try:
                result = bill(
                    contract,
                    frame,
                    (imported, exported),
                    prices,
                    site,
                    bonus_usage=None,
                )
                result.update(import_kwh=imported, export_kwh=exported)
                priced.accepted[kind] = result
                priced.price_versions.update(
                    tariff["source_version"] for tariff in result["tariffs"]
                )
            except (ValueError, KeyError, TypeError) as error:
                priced.missing_reasons[kind] = self._problem(error)

    def _problem(self, error):
        """Return interval guidance and prioritize the first actionable issue."""
        issue = settlement_issue(error)
        attention = issue != INVALID_SETTLEMENT_EVIDENCE and not isinstance(
            error, PendingSettlement
        )
        if self.runtime.issue is None or (attention and not self.runtime.attention):
            self.runtime.issue, self.runtime.attention = issue, attention
        return PENDING_SETTLEMENT_MESSAGES.get(issue, MISSING_ACCOUNT)


def _frame_tariffs(frame, context, market_rows):
    """Select prices and the recorded site for this quarter only."""
    start, end = stamp(frame.start), stamp(frame.end)
    prices = [price for price in market_rows if price["start"] < end and price["end"] > start]
    site = SiteLocation(**context["location"]) if context["location"] else None
    return prices, site


def _measured_energy_terms(bindings):
    """Translate each configured metric into validated signed energy terms."""
    if not isinstance(bindings, dict) or any(
        not isinstance(bindings[name], list) for name in ("imports", "exports", "terms", "solar")
    ):
        raise ValueError("Invalid measured energy bindings")
    return {
        "grid_import": [EnergyTerm(identity, 1) for identity in bindings["imports"]],
        "grid_export": [EnergyTerm(identity, 1) for identity in bindings["exports"]],
        "household": [EnergyTerm(**term) for term in bindings["terms"]],
        "solar_ac": [EnergyTerm(source["entity_id"], 1) for source in bindings["solar"]],
    }


def _measured_energy_amounts(frame, bindings):
    """Admit all usable metrics for a frame before any total is updated."""
    amounts = {}
    for key, terms in _measured_energy_terms(bindings).items():
        if len({term.entity_id for term in terms}) != len(terms):
            raise ValueError("Duplicate measured energy bindings")
        if key == "solar_ac" and any(
            source.get("measurement_boundary", "ac") != "ac" for source in bindings["solar"]
        ):
            continue
        if terms and all(term.entity_id in frame.channels for term in terms):
            amount = fsum(frame.channels[term.entity_id] * term.sign for term in terms)
            if amount < 0:
                continue
            amounts[key] = amount
    return amounts


def add_energy(totals, frame, bindings):
    """Retain measured energy independently of monetary coverage. Each metric keeps its own missing-data coverage."""
    for key, amount in _measured_energy_amounts(frame, bindings).items():
        metric = totals[key]
        metric["kwh"] = fsum((metric["kwh"] or 0.0, amount))
        metric["coverage_seconds"] += (frame.end - frame.start).total_seconds()
