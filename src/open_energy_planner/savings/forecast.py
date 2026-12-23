"""Comparable original expectations using frozen plan inputs, never hindsight optimization."""

import json
from dataclasses import asdict, replace

from ..optimization.export_bonus import ExportBonus, settle
from .accounting import inventory
from .context import physical_context
from .flexible import REFERENCE_POLICY, reference_context, service_issue
from .model import POLICY_VERSION
from .reference import dispatch, phase_issue


def _replay_reference(problem, stored):
    """Replay reference dispatch in chronological order and accumulate energy cash and wear."""
    purchase = sale = wear = 0.0
    reference = []
    for step in problem.intervals:
        flow = dispatch(problem, step, stored)
        stored = flow["stored"]
        purchase += flow["import_kwh"] * step.buy_price
        sale += flow["export_kwh"] * step.sell_price
        wear += flow["wear"]
        reference.append({"start": step.start.isoformat(), "duration_h": step.duration_h, **flow})
    return reference, stored, purchase, sale, wear


def _reference_bonus(plan, reference, reference_start, financial_issue):
    """Settle original export bonuses against the reference's own continuous counter when one exists."""
    bonus = 0.0
    for definition in plan["input_snapshot"]["problem"].get("export_bonuses", ()):
        prepared = ExportBonus(
            **{
                **definition,
                **{key: tuple(definition[key]) for key in ("rates", "caps_kwh", "periods")},
                "prevent_battery_export": tuple(definition.get("prevent_battery_export", ())),
            }
        )
        if reference_start["stored"] is not None:
            key = prepared.rule_id + "|" + prepared.periods[0]
            if key not in reference_start["counters"]:
                financial_issue = "Continuous reference bonus state is missing"
                continue
            prepared = replace(prepared, initial_kwh=reference_start["counters"][key])
        settled = settle(prepared, tuple(row["export_kwh"] for row in reference))
        bonus += sum(
            rate * volume for rate, volume in zip(prepared.rates, settled.quota_kwh, strict=True)
        )
    return bonus, financial_issue


def comparison(plan, reference_start=None, *, without_battery=False):
    """Compare future strategies from the plan's measured stock and frozen inputs.

    An explicit reference_start replays legacy archived expectations. New plans
    share the EMS initial stock and bonus budgets, independently of settlement.
    Versioned new references schedule their own price-independent flexible loads.
    Archives without that version retain the original optimized EV/thermal loads.
    """
    actual_problem, problem, services = _comparison_context(plan, without_battery)
    if without_battery:
        reference_start = None
    actual_start = {battery.device_id: battery.battery.initial_kwh for battery in problem.batteries}
    reference_start = reference_start or {
        "stored": None,
        "counters": {},
        "status": "measured_common_start",
        "estimated": False,
    }
    stored = (
        dict(reference_start["stored"]) if reference_start["stored"] is not None else actual_start
    )
    start_value = inventory(problem, stored)
    actual_start_value = inventory(
        actual_problem,
        {unit.device_id: unit.battery.initial_kwh for unit in actual_problem.batteries},
    )
    reference, stored, purchase, sale, wear = _replay_reference(problem, stored)
    financial_issue = reference_start.get("financial_issue") or (
        service_issue(plan, services) if services is not None else None
    )
    ev_assignments = {
        row["session_id"]: row.get("phase", "")
        for row in plan["input_snapshot"]["problem"].get("ev_work", ())
    }
    financial_issue = financial_issue or phase_issue(
        problem,
        ev_assignments,
        services if services is not None else plan.get("expected_flows"),
        reference,
    )
    bonus, financial_issue = _reference_bonus(plan, reference, reference_start, financial_issue)
    costs = _comparison_costs(
        plan["independent_costs"],
        (purchase, sale, wear),
        bonus,
        inventory(problem, stored) - start_value,
        actual_start_value,
        financial_issue,
    )
    return {
        "policy": POLICY_VERSION,
        **(
            {"service_flows": services, "reference_policy": REFERENCE_POLICY}
            if services is not None
            else {}
        ),
        "scenario": "without_battery" if without_battery else "self_consumption",
        "reference_start": reference_start,
        "reference": reference,
        **costs,
        "intervals": json.loads(
            json.dumps(
                [asdict(interval) for interval in problem.intervals],
                default=lambda value: value.isoformat(),
            )
        ),
    }


def _comparison_costs(actual, replay_costs, bonus, inventory_change, actual_start_value, issue):
    """Present original EMS costs even if equivalent reference service is unavailable."""
    purchase, sale, wear = replay_costs
    ref_cost = purchase - sale - bonus + wear - inventory_change
    ems_cost = actual["cash_cost"] - (actual["terminal_value"] - actual_start_value)
    return {
        "financial_issue": issue,
        "expected_savings": None if issue else ref_cost - ems_cost,
        "reference_costs": None
        if issue
        else {
            "purchase": purchase,
            "sale": sale,
            "bonus": bonus,
            "wear": wear,
            "electricity_cost": purchase - sale - bonus,
            "inventory_change": inventory_change,
            "economic_cost": ref_cost,
        },
        "ems_costs": {
            "purchase": actual["import_cost"],
            "sale": actual["export_income"],
            "bonus": actual["bonus_income"],
            "wear": actual["wear_cost"],
            "electricity_cost": actual["import_cost"]
            - actual["export_income"]
            - actual["bonus_income"],
            "inventory_change": actual["terminal_value"] - actual_start_value,
            "economic_cost": ems_cost,
        },
    }


def _comparison_context(plan, without_battery):
    """Resolve the original Planning policy and its matching physical reference inputs."""
    if {work["task_id"] for work in plan["input_snapshot"]["problem"].get("appliances", [])} != {
        row["task_id"] for row in plan.get("appliance_schedule", [])
    }:
        raise ValueError("Unscheduled appliance work is not a comparable completed service")
    actual_problem = physical_context(plan)
    services = None
    if plan.get("reference_policy") not in (None, REFERENCE_POLICY):
        raise ValueError("Unsupported Planning reference policy")
    if plan.get("reference_policy") == REFERENCE_POLICY:
        problem, services = reference_context(plan)
    else:
        problem = physical_context(plan, immediate_appliances=True)
    if without_battery:
        problem = replace(problem, batteries=(), terminal_valuations=())
    return actual_problem, problem, services
