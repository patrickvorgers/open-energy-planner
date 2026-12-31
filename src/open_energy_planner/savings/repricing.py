"""Revalue frozen plan flows under corrected contracts without rerunning an optimizer."""

import json
import logging
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from hashlib import sha256

from open_energy_planner.installation.location import SiteLocation
from open_energy_planner.prices.model import PriceBasis
from open_energy_planner.runtime.diagnostics.logging import request_error_message

from ..activities.events import Outcome
from ..contracts.compilation import BonusCompiler
from ..contracts.export_meter import export_identity
from ..contracts.model import TariffEvidence
from ..installation.model import slice_interval
from ..installation.valuation import derive
from .accounting import BonusUsage, bill, find_counter_seed, inventory
from .context import physical_context
from .forecast import comparison

REPRICING_BATCH_SIZE = 20
METHOD = "frozen-flow-contract-reprice-v1"
_LOGGER = logging.getLogger(__name__)
REPRICING_FAILURE_MESSAGE = (
    "Plan repricing evidence is unavailable. Check archived inputs and contract coverage. "
    "The last successful valuation is retained."
)
REPRICING_ACTIVITY_FAILURE = (
    "Could not update the financial estimate for this archived plan. "
    "Its last successful estimate is retained. This does not change the active energy plan "
    "or its device commands. Open the corresponding plan under Planning to check its cost "
    "information and review Contract settings. If the cause is still unclear, report this "
    "activity for investigation."
)


def plan_activity_context(plan):
    """Identify the captured plan horizon without exposing opaque IDs or assuming valid archive inputs."""
    context = {"label": "Archived plan"}
    if plan.get("plan_id"):
        context["plan_id"] = plan["plan_id"]
    if plan.get("generated_at"):
        context.update(plan_generated_at=plan["generated_at"], plan_strategy=plan.get("strategy"))
    context.update(_activity_horizon(plan.get("input_snapshot")))
    return context


def _activity_horizon(snapshot):
    """Treat unavailable optional horizon information as absent."""
    problem = snapshot.get("problem") if isinstance(snapshot, dict) else None
    intervals = problem.get("intervals") if isinstance(problem, dict) else None
    if not isinstance(intervals, list) or not intervals:
        return {}
    first, last = intervals[0], intervals[-1]
    if not isinstance(first, dict) or not isinstance(last, dict):
        return {}
    try:
        end = datetime.fromisoformat(last["start"]) + timedelta(hours=last["duration_h"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return {}
    return {"start": first.get("start"), "end": end.isoformat()}


@dataclass(frozen=True)
class BillingWindow:
    """Exact bounds of one archived flow interval."""

    start: datetime
    end: datetime


def key(value):
    """Use bounded content identities for immutable valuation versions and lookup pointers."""
    return sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def corrected_tariffs(evidence, contract):
    """Keep original published/forecast wholesale knowledge and split only at corrected retail period boundaries."""
    result = []
    for item in evidence:
        row = dict(item)
        start, end = (
            datetime.fromisoformat(row[name]) if isinstance(row[name], str) else row[name]
            for name in ("start", "end")
        )
        cursor = start
        for index, period in enumerate(contract.periods):
            right = min(end, period.effective_until or end)
            if period.effective_from <= cursor < right:
                result.append(
                    TariffEvidence(
                        **{
                            **row,
                            "start": cursor,
                            "end": right,
                            "buy_price": period.import_formula.evaluate(row["market_price"]),
                            "sell_price": period.export_formula.evaluate(row["market_price"]),
                            "contract_version": contract.version,
                            "period_index": index,
                        }
                    )
                )
                cursor = right
        if cursor != end:
            raise ValueError("Corrected contract does not cover original plan prices")
    return tuple(result)


def _opening_export_reading(input_snapshot):
    """Read the original aggregate and keep its component meters for reset checks."""
    components = [
        row
        for row in input_snapshot.get("measurement_evidence", ())
        if row.get("key") == "grid.export_energy"
        or row.get("key", "").startswith("grid.export_energy.")
    ]
    captured_at = input_snapshot.get("measured_at")
    reading = (
        {
            "entity_id": export_identity(row["entity_id"] for row in components),
            "value": sum(row["value"] for row in components),
            "observed_at": min(captured_at or row["observed_at"] for row in components),
        }
        if components
        else None
    )
    return reading, components


def _seed_counter(seed, reading, components):
    """Require a compatible historical seed when the plan did not freeze a bonus baseline."""
    if not _seed_matches_opening(seed, reading):
        raise ValueError("Original bonus baseline is unavailable for this corrected rule")
    amount = seed.used_kwh + reading["value"] - seed.meter_kwh
    _require_component_baselines(seed, components)
    if amount < 0:
        raise ValueError("Meter reset prevents historical expected bonus valuation")
    return amount


def _seed_matches_opening(seed, reading):
    """Check that the seed identifies the original meter and is old enough."""
    if not seed or not reading:
        return False
    if seed.statistics and not seed.statistics.physical_settlement_ready:
        return False
    return seed.entity_id == reading["entity_id"] and seed.observed_at <= datetime.fromisoformat(
        reading["observed_at"]
    )


def _require_component_baselines(seed, components):
    """Detect individual resets that an increasing aggregate can hide."""
    if len(components) <= 1:
        return
    meters = dict(seed.component_meters)
    if set(meters) != {row["entity_id"] for row in components} or any(
        row["value"] < meters[row["entity_id"]] for row in components
    ):
        raise ValueError("Original component meter baseline is unavailable or reset")


def _original_bonus_counters(input_snapshot, contract, book):
    """Use frozen original EMS counters, seeding any newly applicable rule."""
    start = datetime.fromisoformat(input_snapshot["problem"]["intervals"][0]["start"])
    actual = {}
    evidence = input_snapshot.get("bonus_evidence", ())
    seeds = book.seeds if book else ()
    reading, components = _opening_export_reading(input_snapshot)
    for identity, versions in BonusCompiler().families(contract).items():
        if start < versions[0].effective_from:
            continue
        period = versions[0].period_start(start)
        original = next(
            (
                row_item
                for row_item in evidence
                if row_item["rule_id"] == identity
                and datetime.fromisoformat(row_item["period_start"]) == period
            ),
            None,
        )
        if original:
            amount = original["initial_kwh"]
        else:
            seed = find_counter_seed(seeds, identity, period)
            amount = _seed_counter(seed, reading, components)
        actual[identity + "|" + period.isoformat()] = amount
    return actual


def initial_counters(plan, contract, book, original_reference):
    """Reuse original actual/reference budgets. New bonus families require historical seed evidence."""
    actual = _original_bonus_counters(plan["input_snapshot"], contract, book)
    origin = original_reference.get("reference_start", {}) if original_reference else {}
    if origin.get("stored") is not None:
        reference = origin.get("counters", {})
        if not actual.keys() <= reference.keys():
            raise ValueError("Original continuous reference bonus baseline is unavailable")
        return actual, {name: reference[name] for name in actual}
    return actual, dict(actual)


def _corrected_interval_slices(step, tariffs):
    """Apply corrected rates across the complete original interval without gaps or overlaps."""
    cursor = step.start
    end = step.start + timedelta(hours=step.duration_h)
    for rate in tariffs:
        left, right = max(step.start, rate.start), min(end, rate.end)
        if left < right:
            if left != cursor:
                raise ValueError("Original tariff evidence has a gap or overlap")
            yield replace(
                slice_interval(step, left, right),
                buy_price=rate.buy_price,
                sell_price=rate.sell_price,
            )
            cursor = right
    if cursor != end:
        raise ValueError("Original price evidence cannot cover plan flows")


def corrected_problem(plan, contract):
    """Revalue original physical inputs and future wholesale evidence under corrected retail rules."""
    if plan.get("currency") and plan["currency"] != contract.currency:
        raise ValueError("A contract currency change cannot reinterpret original market prices")
    if plan.get("market_area") and plan["market_area"] != contract.market_area:
        raise ValueError("A market area change cannot reinterpret original market prices")
    problem = physical_context(plan)
    evidence = plan["input_snapshot"].get("tariff_evidence", ())
    if not evidence:
        raise ValueError("Original wholesale tariff evidence is missing")
    tariffs = corrected_tariffs(evidence, contract)
    intervals = tuple(
        interval
        for step in problem.intervals
        for interval in _corrected_interval_slices(step, tariffs)
    )
    adjusted = replace(problem, intervals=intervals, terminal_valuations=())
    original_curves = plan["input_snapshot"]["problem"].get("terminal_valuations", ())
    future = (
        corrected_tariffs(original_curves[0].get("tariff_evidence", ()), contract)
        if original_curves
        else ()
    )
    adjusted = replace(adjusted, terminal_valuations=derive(adjusted, future))
    return adjusted, tariffs


def _archived_billing(plan, contract, tariffs):
    """Reuse the original location and corrected archived wholesale prices on every interval."""
    location_data = plan["input_snapshot"].get("site_location")
    location = SiteLocation(**location_data) if location_data else None
    prices = [
        {
            "start": row_item.start.isoformat(),
            "end": row_item.end.isoformat(),
            "price": row_item.market_price,
            "version": row_item.source_version,
        }
        for row_item in tariffs
    ]
    return partial(bill, contract, market_rows=prices, location=location)


def _reprice_flow_costs(expected_intervals, bill_interval, original_reference, counters):
    """Bill saved EMS and reference flows with independent chronological bonus counters.

    Billing advances the EMS and reference counter mappings in place. Discard both
    mappings if billing fails.
    """
    totals = {
        name: {"purchase": 0.0, "sale": 0.0, "bonus": 0.0, "grid_cash": 0.0}
        for name in ("ems", "reference")
    }
    usage = {name: BonusUsage(state, (), {}) for name, state in counters.items()}
    for index, (step, flow) in enumerate(expected_intervals):
        window = BillingWindow(step.start, step.start + timedelta(hours=step.duration_h))
        actual = bill_interval(
            window, (flow["grid_import"], flow["grid_export"]), bonus_usage=usage["ems"]
        )
        for name in totals["ems"]:
            totals["ems"][name] += actual[name]
        if original_reference:
            ref = original_reference["reference"][index]
            result = bill_interval(
                window, (ref["import_kwh"], ref["export_kwh"]), bonus_usage=usage["reference"]
            )
            for name in totals["reference"]:
                totals["reference"][name] += result[name]
    return totals


def _original_reference(plan):
    """Use the archived reference or recover it only for plans without a recorded issue."""
    original_reference = plan.get("reference_forecast")
    if original_reference is None and not plan.get("reference_forecast_issue"):
        original_reference = comparison(plan)
    if original_reference and original_reference.get("financial_issue"):
        return None
    return original_reference


def _reprice_inventory(plan, adjusted, original_reference, totals):
    """Apply corrected stored energy valuation to the original dispatch endpoints."""
    actual_start = {
        battery.device_id: battery.battery.initial_kwh for battery in adjusted.batteries
    }
    actual_end = {
        battery["device_id"]: battery["end_kwh"]
        for battery in plan["expected_flows"][-1].get("batteries", ())
    }
    totals["ems"].update(
        wear=plan["independent_costs"]["wear_cost"],
        inventory_change=inventory(adjusted, actual_end) - inventory(adjusted, actual_start),
    )
    if original_reference:
        start = original_reference.get("reference_start", {}).get("stored")
        ref_start = start if start is not None else actual_start
        totals["reference"].update(
            wear=original_reference["reference_costs"]["wear"],
            inventory_change=inventory(adjusted, original_reference["reference"][-1]["stored"])
            - inventory(adjusted, ref_start),
        )
    scenarios = ("ems",) if original_reference is None else ("ems", "reference")
    for name in scenarios:
        costs = totals[name]
        costs["economic_cost"] = costs["grid_cash"] + costs["wear"] - costs["inventory_change"]


def _repricing_inputs(plan, contract, book):
    """Resolve the actual and reference counter balances used by this original plan."""
    reference = _original_reference(plan)
    actual, baseline = initial_counters(plan, contract, book, reference)
    return reference, {"ems": actual, "reference": baseline}


def reprice(plan, contract, book, now, *, prepared=None):
    """Price identical original EMS/reference quantities using corrected rules, original prices and revalued inventory."""
    problem = physical_context(plan)
    adjusted, tariffs = corrected_problem(plan, contract)
    original_reference, starting_counters = (
        _repricing_inputs(plan, contract, book) if prepared is None else prepared
    )
    counters = {name: dict(values) for name, values in starting_counters.items()}
    bill_interval = _archived_billing(plan, contract, tariffs)
    expected_intervals = zip(problem.intervals, plan["expected_flows"], strict=True)
    totals = _reprice_flow_costs(expected_intervals, bill_interval, original_reference, counters)
    _reprice_inventory(plan, adjusted, original_reference, totals)
    return {
        "plan_id": plan["plan_id"],
        "contract_version": contract.version,
        "original_contract_version": plan["input_snapshot"].get("contract_version"),
        "counter_version": book.version if book else None,
        "evaluated_at": now.isoformat(),
        "method": METHOD,
        "currency": contract.currency,
        "ems_costs": totals["ems"],
        "reference_costs": totals["reference"] if original_reference else None,
        "expected_savings": totals["reference"]["economic_cost"] - totals["ems"]["economic_cost"]
        if original_reference
        else None,
        "initial_counters": starting_counters,
        "ending_counters": counters,
        "terminal_values": [
            {
                name: getattr(terminal_valuation, name)
                for name in (
                    "device_id",
                    "reserve_kwh",
                    "usable_kwh",
                    "rate",
                    "window_start",
                    "window_end",
                    "price_basis",
                    "method",
                )
            }
            for terminal_valuation in adjusted.terminal_valuations
        ],
    }


class PlanValuations:
    """Bounded background contract-correction queue with immutable outcomes and success-only pointers."""

    def __init__(self, documents, plans):
        """Borrow the active database document adapter and original plan archive."""
        self.documents, self.plans = documents, plans
        self.events = None

    def process(self, contract, book, now):
        """Reprice newest plans first, at most twenty per round. Never replace a successful result with failure."""
        if contract is None or contract.price_basis is PriceBasis.EFFECTIVE:
            return
        generation = key(
            [contract.version, book.version if book else None, METHOD, "effective-inputs"]
        )
        queue = self._queue_for(generation)
        if queue["complete"]:
            return
        rows = self.plans.list_plans(limit=REPRICING_BATCH_SIZE, before=queue["before"])
        versions = self._archive_contract_versions(rows)
        outcomes = Counter()
        try:
            for row in rows:
                if versions.get(row["plan_id"]) != contract.version:
                    outcomes[self._process_plan(row, contract, book, now)] += 1
            queue.update(
                before=rows[-1]["plan_id"] if rows else queue["before"],
                complete=len(rows) < REPRICING_BATCH_SIZE,
            )
            self.documents.write("repricing.json", queue)
        finally:
            self._summarize_successes(outcomes)

    def _summarize_successes(self, outcomes):
        """Report committed valuations even if a later archive operation interrupted the batch."""
        if outcomes["valued"] and self.events:
            with self.events.thread_attempt(
                "contract-valuations",
                "settlement",
                "Recalculate plan values",
                failure=REPRICING_ACTIVITY_FAILURE,
            ) as activity:
                self.events.finish_thread(
                    activity,
                    Outcome.COMPLETED,
                    f"Updated {outcomes['valued']} plan valuations. "
                    f"Reused {outcomes['reused']}. Failed {outcomes['failed']}.",
                    usable=True,
                )

    def _queue_for(self, generation):
        """Resume the saved cursor only for the same contract and counter generation."""
        if self.documents.exists("repricing.json"):
            queue = self.documents.read("repricing.json")
            if queue.get("generation") == generation:
                return queue
        return {"generation": generation, "before": None, "complete": False}

    def _archive_contract_versions(self, rows):
        """Read contract versions in bulk and isolate corrupt evidence for per-plan handling."""
        try:
            versions = self.plans.contract_versions(row["plan_id"] for row in rows)
        except ValueError:
            # Isolate corrupt evidence through the normal per-plan failure path.
            versions = {}
            for row in rows:
                try:
                    versions.update(self.plans.contract_versions((row["plan_id"],)))
                except ValueError:
                    continue
        return versions

    def _process_plan(self, row, contract, book, now):
        """Reuse matching evidence while keeping failures separate from the last successful result."""
        plan_id = row["plan_id"]
        plan = None
        try:
            plan = self.plans.get_plan(plan_id)
            if plan is None:
                raise ValueError("Archived plan unavailable")
            evidence = plan["input_snapshot"].get("tariff_evidence", ())
            if any(row["market_price"] is None for row in evidence):
                return "unchanged"
            prepared = _repricing_inputs(plan, contract, book)
            _, counters = prepared
            if self._reuse_latest(plan_id, contract.version, counters):
                return "reused"
            name = "valuation-" + key([plan_id, contract.version, METHOD, counters]) + ".json"
            result = self._new_valuation(name, plan, contract, book, now, prepared)
        except (ValueError, KeyError, TypeError, FileNotFoundError) as error:
            self._save_failure(plan_id, contract.version, now, error)
            self._report_failed_valuation(plan or row)
            return "failed"
        self._publish_valuation(plan_id, contract.version, name, result)
        return "valued" if result is not None else "reused"

    def _new_valuation(self, name, plan, contract, book, now, prepared):
        """Calculate only when the exact immutable valuation is absent."""
        _, counters = prepared
        plan_id = plan["plan_id"]
        result = None
        if not self._has_matching_valuation(name, plan_id, contract.version, counters):
            result = reprice(plan, contract, book, now, prepared=prepared)
            result = json.loads(
                json.dumps(result, default=lambda value: value.isoformat(), allow_nan=False)
            )
        return result

    def _report_failed_valuation(self, plan):
        """Record a failed repricing attempt in the plan activity thread."""
        if self.events:
            context = plan_activity_context(plan)
            with self.events.thread_attempt(
                "contract-valuations",
                "settlement",
                "Recalculate plan value",
                context=context,
                failure=REPRICING_ACTIVITY_FAILURE,
            ) as activity:
                self.events.finish_thread(activity, Outcome.FAILED, REPRICING_ACTIVITY_FAILURE)

    def _has_matching_valuation(self, name, plan_id, contract_version, counters):
        """Validate an archived result before reusing its immutable valuation identity."""
        if not self.documents.exists(name):
            return False
        cached = self.documents.read(name)
        if (
            not self._matches_inputs(cached, contract_version, counters)
            or cached["plan_id"] != plan_id
        ):
            raise ValueError("Archived valuation does not match the plan inputs")
        return True

    def _reuse_latest(self, plan_id, contract_version, counters):
        """Keep a matching valuation, including results saved before effective keys."""
        previous = self.latest(plan_id)
        if not self._matches_inputs(previous["valuation"], contract_version, counters):
            return False
        if (previous["valuation_status"] or {}).get("issue"):
            self._clear_issue(plan_id, contract_version)
        return True

    @staticmethod
    def _matches_inputs(valuation, contract_version, counters):
        """Compare the effective inputs recorded with a successful valuation."""
        return (
            isinstance(valuation, dict)
            and valuation.get("contract_version") == contract_version
            and valuation.get("method") == METHOD
            and valuation.get("initial_counters") == counters
        )

    def _save_failure(self, plan_id, contract_version, now, error):
        """Record the failed attempt without changing the last successful valuation."""
        self.documents.write(
            "valueissue-" + key(plan_id) + ".json",
            {
                "contract_version": contract_version,
                "issue": request_error_message(
                    error,
                    logger=_LOGGER,
                    operation="Plan repricing",
                    fallback=REPRICING_FAILURE_MESSAGE,
                ),
                "evaluated_at": now.isoformat(),
            },
        )

    def _clear_issue(self, plan_id, contract_version):
        """Clear an earlier failed correction after a result is available."""
        self.documents.write(
            "valueissue-" + key(plan_id) + ".json",
            {"contract_version": contract_version, "issue": None},
        )

    def _publish_valuation(self, plan_id, contract_version, name, result):
        """Publish the immutable value and its success pointer in one transaction."""
        with self.documents.transaction():
            if result is not None:
                self.documents.write(name, result)
            self.documents.write("planvalue-" + key(plan_id) + ".json", name)
            self._clear_issue(plan_id, contract_version)

    def latest(self, plan_id):
        """Read the latest successful repricing separately from the latest attempted correction."""
        pointer = "planvalue-" + key(plan_id) + ".json"
        status_document = "valueissue-" + key(plan_id) + ".json"
        status = (
            self.documents.read(status_document) if self.documents.exists(status_document) else None
        )
        if status and status.get("issue"):
            status = {**status, "issue": REPRICING_FAILURE_MESSAGE}
        return {
            "valuation": self.documents.read(self.documents.read(pointer))
            if self.documents.exists(pointer)
            else None,
            "valuation_status": status,
        }
