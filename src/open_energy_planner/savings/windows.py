"""Value a visible slice of frozen advice without changing its flows or valuation basis."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from itertools import chain
from math import fsum, isfinite

from ..appliances.ev.ere import BookingCredit, attributable_charge, solar_surplus
from ..core.units import SECONDS_PER_HOUR
from ..optimization.domain import Interval
from ..optimization.export_bonus import ExportBonus, settle
from .accounting import inventory
from .context import physical_context
from .model import ENERGY_TOLERANCE_KWH

WINDOW_COST_ISSUE = (
    "Expected costs for this period are unavailable. Original plan evidence is incomplete."
)


def _energy(value):
    """Reject missing or invalid archived quantities, allowing only physical roundoff below zero."""
    if type(value) not in (int, float) or not isfinite(value) or value < -ENERGY_TOLERANCE_KWH:
        raise ValueError(WINDOW_COST_ISSUE)
    return max(0, value)


def _optimizer_rows(plan, problem):
    """Read each original battery endpoint and independently account for discharge wear."""
    result = []
    for flow in plan["expected_flows"]:
        batteries = {row["device_id"]: row for row in flow["batteries"]}
        if len(batteries) != len(flow["batteries"]) or batteries.keys() != {
            unit.device_id for unit in problem.batteries
        }:
            raise ValueError(WINDOW_COST_ISSUE)
        result.append(
            {
                "import_kwh": flow["grid_import"],
                "export_kwh": flow["grid_export"],
                "stored": {key: row["end_kwh"] for key, row in batteries.items()},
                "wear": fsum(
                    unit.battery.wear_cost_per_kwh
                    * _energy(batteries[unit.device_id]["discharge_kwh"])
                    / unit.battery.discharge_efficiency
                    for unit in problem.batteries
                ),
            }
        )
    return result


@dataclass(frozen=True)
class _ProjectedCash:
    """Hold frozen interval rows and their chronological export quota allocation."""

    aligned: list
    exported: tuple
    bonuses: list


def _projected_cash(problem, rows, definitions, reference_start):
    """Match physical rows to the same frozen intervals before settling their export quota."""
    aligned = list(zip(problem.intervals, rows, strict=True))
    exported = tuple(_energy(row["export_kwh"]) for _, row in aligned)
    return _ProjectedCash(
        aligned, exported, _settled_bonuses(definitions, exported, reference_start)
    )


def _settled_bonuses(definitions, exported, reference_start):
    """Allocate quota in chronological order across the whole original plan."""
    bonuses = []
    for definition in definitions:
        prepared = ExportBonus(
            **{
                **definition,
                **{key: tuple(definition[key]) for key in ("rates", "caps_kwh", "periods")},
                "prevent_battery_export": tuple(definition.get("prevent_battery_export", ())),
            }
        )
        if reference_start and reference_start["stored"] is not None:
            prepared = replace(
                prepared,
                initial_kwh=reference_start["counters"][
                    prepared.rule_id + "|" + prepared.periods[0]
                ],
            )
        bonuses.append((prepared.rates, settle(prepared, exported).quota_kwh))
    return bonuses


def _interpolated_stock(previous, stored, fraction):
    """Value opening and closing energy on the original constant-flow interval."""
    return {
        key: previous[key] + (value - previous[key]) * fraction for key, value in stored.items()
    }


def _partial_bonus(bonuses, index, exported, bounds):
    """Value only the portion of the paid export quota within the slice."""
    begin_fraction, end_fraction = bounds
    return (
        rate[index]
        * (
            min(exported * end_fraction, credits[index])
            - min(exported * begin_fraction, credits[index])
        )
        for rate, credits in bonuses
    )


@dataclass(frozen=True)
class _IntervalSlice:
    """A covered fragment with the archived battery stock at the native interval edges."""

    index: int
    step: Interval
    row: dict
    begin: float
    end: float
    previous: dict
    stored: dict


def _window_slices(cash, initial, window):
    """Yield overlaps while verifying archived stock continuity across the whole plan."""
    start, end = window
    previous = dict(initial)
    for index, (step, row) in enumerate(cash.aligned):
        right = step.start + timedelta(hours=step.duration_h)
        stored = {key: _energy(value) for key, value in row["stored"].items()}
        if stored.keys() != previous.keys():
            raise ValueError(WINDOW_COST_ISSUE)
        left, stop = max(start, step.start), min(end, right)
        if left < stop:
            yield _IntervalSlice(
                index,
                step,
                row,
                (left - step.start) / (right - step.start),
                (stop - step.start) / (right - step.start),
                previous,
                stored,
            )
        previous = stored


def _costs(problem, cash, initial, window):
    """Value mean frozen flows and the original inventory curve at both window edges."""
    slices = _window_slices(cash, initial, window)
    first = next(slices, None)
    if first is None:
        raise ValueError(WINDOW_COST_ISSUE)
    purchase, sale, bonus, wear, imports, exports = [], [], [], [], [], []
    for item in chain((first,), slices):
        fraction = item.end - item.begin
        imports.append(_energy(item.row["import_kwh"]) * fraction)
        purchase.append(imports[-1] * item.step.buy_price)
        exported = cash.exported[item.index]
        exports.append(exported * fraction)
        sale.append(exports[-1] * item.step.sell_price)
        wear.append(_energy(item.row["wear"]) * fraction)
        bonus.extend(_partial_bonus(cash.bonuses, item.index, exported, (item.begin, item.end)))
    opening = _interpolated_stock(first.previous, first.stored, first.begin)
    closing = _interpolated_stock(item.previous, item.stored, item.end)
    paid, received, bonus, wear, imported, exported = map(
        fsum, (purchase, sale, bonus, wear, imports, exports)
    )
    electricity = paid - received - bonus
    change = inventory(problem, closing) - inventory(problem, opening)
    return {
        "purchase": paid,
        "sale": received,
        "import_kwh": imported,
        "export_kwh": exported,
        "average_import_rate": paid / imported if imported else None,
        "average_export_rate": received / exported if exported else None,
        "bonus": bonus,
        "wear": wear,
        "electricity_cost": electricity,
        "inventory_change": change,
        "economic_cost": electricity + wear - change,
    }


def _booking_step_energy(problem, step, flow, sessions):
    """Read participating EV energy and its attributable import from frozen flows."""
    charge = fsum(_energy(row["ac_kwh"]) for row in flow["ev"] if row["session_id"] in sessions)
    net_import = _energy(flow["grid_import"]) - fsum(
        _energy(row["import_kwh"]) for row in flow["inverters"]
    )
    return charge, attributable_charge(charge, net_import, solar_surplus(problem, step))


def _booking_income_for_window(booking, problem, steps, window):
    """Difference the cumulative booking values at the original window edges."""
    credit, sessions = booking
    start, end = window
    prior_charge = prior_import = end_charge = end_import = 0.0
    for step, flow in steps:
        if step.start >= end:
            break
        if not credit.applies(step):
            continue
        duration = timedelta(hours=step.duration_h)
        before = max(0.0, min(1.0, (start - step.start) / duration))
        through = min(1.0, (end - step.start) / duration)
        charge, attributable = _booking_step_energy(problem, step, flow, sessions)
        prior_charge += before * charge
        prior_import += before * attributable
        end_charge += through * charge
        end_import += through * attributable
    return credit.incremental_income(end_charge, end_import) - credit.incremental_income(
        prior_charge, prior_import
    )


def _booking_inputs(original):
    """Restore the original credits and their participating EV sessions."""
    for raw in original["ere_credits"]:
        credit = BookingCredit(
            **{
                **raw,
                "start": datetime.fromisoformat(raw["start"]),
                "end": datetime.fromisoformat(raw["end"]),
            }
        )
        sessions = {
            work["session_id"]
            for work in original["ev_work"]
            if work["point_id"] in credit.point_ids
        }
        yield credit, sessions


def _booking_steps(plan, original, problem):
    """Restore base load because reference physics folds EV and other services into it."""
    return tuple(
        (replace(step, load_kwh=_energy(raw["load_kwh"])), flow)
        for step, raw, flow in zip(
            problem.intervals, original["intervals"], plan["expected_flows"], strict=True
        )
    )


def _window_ere_income(plan, problem, window):
    """Allocate estimated ERE in chronological order across the original forecast."""
    original = plan["input_snapshot"]["problem"]
    if not original.get("ere_credits"):
        return {"ere_income": None} if plan.get("ere") else {}
    try:
        steps = _booking_steps(plan, original, problem)
        income = fsum(
            _booking_income_for_window(booking, problem, steps, window)
            for booking in _booking_inputs(original)
        )
        return {"ere_income": income}
    except (ValueError, KeyError, TypeError, OverflowError):
        return {"ere_income": None}


def _booking_interval_credits(credit, sessions, problem, steps):
    """Allocate each change in the cumulative booking estimate to its charging interval."""
    cumulative_charge = cumulative_import = previous_value = 0.0
    for index, (step, flow) in enumerate(steps):
        if not credit.applies(step):
            continue
        charge, attributable = _booking_step_energy(problem, step, flow, sessions)
        if charge <= 0:
            continue
        cumulative_charge += charge
        cumulative_import += attributable
        value = credit.incremental_income(cumulative_charge, cumulative_import)
        yield index, {"charging_kwh": charge, "estimated_income": value - previous_value}
        previous_value = value


def plan_ere_interval_credits(plan):
    """Project charging evidence for Planning using the same period cap as cost reporting."""
    try:
        original = plan["input_snapshot"]["problem"]
        if not original.get("ere_credits"):
            return {}
        problem = physical_context(plan)
        steps = _booking_steps(plan, original, problem)
        return {
            index: estimate
            for credit, sessions in _booking_inputs(original)
            for index, estimate in _booking_interval_credits(credit, sessions, problem, steps)
        }
    except (ValueError, KeyError, TypeError, OverflowError):
        return {}


def with_plan_ere_evidence(plan):
    """Attach the same conditional price evidence to every chart projection."""
    if not plan.get("ere"):
        return plan
    return {**plan, "ere": {**plan["ere"], "interval_credits": plan_ere_interval_credits(plan)}}


def _uses_forecast_prices(plan, start, end):
    """Identify forecast inputs overlapping this exact original plan window."""
    for tariff in plan["input_snapshot"].get("tariff_evidence") or ():
        if tariff.get("price_kind") != "forecast":
            continue
        try:
            if datetime.fromisoformat(tariff["start"]) < end and start < datetime.fromisoformat(
                tariff["end"]
            ):
                return True
        except (KeyError, TypeError, ValueError):
            continue
    return False


def window_summary(plan, scenarios, start, end):
    """Return comparable expected amounts for the covered part of an aware increasing window.

    Keep the original terminal valuation, bonus budgets, strategy and reference
    histories. No optimization, live prices, measurements or persistence is used.
    Missing scenario evidence stays unavailable independently of other scenarios.
    """
    start, end = _covered_window(plan, start, end)
    period = _period_document(start, end)
    uses_forecast_prices = period is not None and _uses_forecast_prices(plan, start, end)
    entries = {
        name: _scenario_summary(plan, scenarios, name, (start, end))
        for name in ("optimizer", "without_battery", "self_consumption")
    }
    _compare_window_costs(entries)
    return {
        "period": period,
        "scenarios": entries,
        "valuation_basis": "original_plan",
        "uses_forecast_prices": uses_forecast_prices,
    }


def _period_document(start, end):
    """Report the actual covered interval, or none for an empty intersection."""
    if start >= end:
        return None
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "duration_h": (end - start).total_seconds() / SECONDS_PER_HOUR,
    }


def _scenario_summary(plan, scenarios, name, window):
    """Keep missing evidence for one scenario from suppressing its peers."""
    start, end = window
    if start >= end:
        return {
            "issue": (
                "No planned intervals in the selected period. Select an earlier plan or wait for a new plan."
            )
        }
    try:
        return {"costs": _scenario_costs(plan, scenarios, name, window)}
    except (ValueError, KeyError, TypeError, OverflowError):
        return {"issue": WINDOW_COST_ISSUE}


def _compare_window_costs(entries):
    """Add savings only when both the scenario and its reference have costs."""
    baseline = entries["without_battery"].get("costs")
    for name in ("optimizer", "self_consumption"):
        entry = entries[name]
        costs = entry.get("costs")
        entry["benefit_vs_without_battery"] = (
            baseline["economic_cost"] - costs["economic_cost"] if baseline and costs else None
        )


def _covered_window(plan, start, end):
    """Validate aware bounds and intersect them with the retained plan intervals."""
    bounds = start, end
    are_datetimes = all(isinstance(bound, datetime) for bound in bounds)
    aware = are_datetimes and all(bound.utcoffset() is not None for bound in bounds)
    if not aware or start >= end:
        raise ValueError("Choose an increasing, timezone-aware planning period")
    intervals = plan["input_snapshot"]["problem"]["intervals"]
    first = datetime.fromisoformat(intervals[0]["start"])
    last = intervals[-1]
    final = datetime.fromisoformat(last["start"]) + timedelta(hours=last["duration_h"])
    return max(start, first), min(end, final)


def _scenario_costs(plan, scenarios, name, window):
    """Choose that strategy's frozen energy rows and initial valuation stock."""
    problem = physical_context(plan)
    initial = {unit.device_id: unit.battery.initial_kwh for unit in problem.batteries}
    reference_start = None
    if name == "optimizer":
        rows = _optimizer_rows(plan, problem)
    else:
        reference = scenarios[name]["comparison"]
        if reference.get("financial_issue"):
            raise ValueError(WINDOW_COST_ISSUE)
        rows = reference["reference"]
        reference_start = reference["reference_start"]
        initial = reference_start["stored"] if reference_start["stored"] is not None else initial
        if name == "without_battery":
            problem = replace(problem, batteries=(), terminal_valuations=())
            initial = {}
    definitions = plan["input_snapshot"]["problem"].get("export_bonuses", ())
    cash = _projected_cash(problem, rows, definitions, reference_start)
    costs = _costs(problem, cash, initial, window)
    if name == "optimizer":
        costs.update(_window_ere_income(plan, problem, window))
        if "ere_income" in costs:
            income = costs["ere_income"]
            costs["net_cost_including_ere"] = (
                costs["electricity_cost"] - income if income is not None else None
            )
    return costs
