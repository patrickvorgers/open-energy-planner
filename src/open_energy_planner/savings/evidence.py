"""Read original plan facts without optimizing, attributing AC routes or inventing causal explanations."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite

from open_energy_planner.core.units import WATTS_PER_KW
from open_energy_planner.forecast_quality.policy import FORECAST_MODELS
from open_energy_planner.optimization.domain import Interval

from .context import physical_context

PERCENT = 100
LIMIT_TOLERANCE_W = 0.001
STOCK_TOLERANCE_KWH = 0.0000001
EVIDENCE_VERSION = "plan-facts-v1"


def recorded_number(value):
    """Keep finite recorded numbers. Absent/invalid numerical evidence is not a zero reading."""
    return type(value) in (int, float) and isfinite(value)


def fact(label, value, unit=""):
    """Keep numbers and units separate for locale-aware accessible presentation. None means unrecorded."""
    return {"label": label, "value": value, "unit": unit}


def card(title, facts, observations=(), *, group=None, generated_name=False):
    """Group recorded facts, optionally by their archived inverter. Never infer source routes."""
    result = {"title": title, "facts": facts, "observations": list(observations)}
    if generated_name:
        result["generated_name"] = True
    if group is not None:
        result["group"] = group
    return result


def power_limit(label, energy_kwh, duration_h, limit_w):
    """Describe a reached positive rating only within numerical tolerance, not merely above it."""
    if (
        recorded_number(energy_kwh)
        and limit_w > 0
        and abs(energy_kwh * WATTS_PER_KW / duration_h - limit_w) <= LIMIT_TOLERANCE_W
    ):
        return [label + " reached in this interval."]
    return []


def forecast_facts(plan, kind, source_id=None):
    """Read only the forecast actually recorded in this plan. Shadow/current models must not replace it."""
    entries = plan["input_snapshot"].get(kind + "_evidence", [])
    if source_id is not None:
        entries = [entry for entry in entries if source_id in entry.get("source_ids", [])]
    if not entries:
        return [fact("Forecast model", None), fact("Forecast quality", None)]
    if any(not isinstance(entry.get("quality", "Not recorded"), str) for entry in entries):
        raise ValueError("Archived forecast quality must be text")
    return [
        fact(
            "Forecast model",
            ": ".join(
                dict.fromkeys(
                    FORECAST_MODELS.get(entry.get("model"), entry.get("model") or "Not recorded")
                    for entry in entries
                )
            ),
        ),
        fact(
            "Forecast quality",
            ": ".join(
                dict.fromkeys(
                    entry.get("quality", "Not recorded").replace("_", " ").capitalize()
                    for entry in entries
                )
            ),
        ),
    ]


def recorded_total(values):
    """Sum a whole-period series only when every interval has a finite recorded value."""
    values = tuple(values)
    return sum(values) if values and all(recorded_number(value) for value in values) else None


def grid_quantities(flow):
    """Prefer recorded aggregates, including zero, or sum complete original legacy components."""
    imported, exported = flow.get("grid_import"), flow.get("grid_export")
    return (
        imported
        if imported is not None
        else recorded_total((flow.get("grid_to_load"), flow.get("grid_to_battery"))),
        exported
        if exported is not None
        else recorded_total((flow.get("pv_to_grid"), flow.get("battery_to_grid"))),
    )


def evidence_names(plan, problem):
    """Keep original names and the frontend's archived-order ordinal for duplicate battery names."""
    names = dict(plan.get("comparison_names", {}))
    captured_generated = set(plan.get("comparison_generated_names", ()))
    for identity in captured_generated:
        names.pop(identity, None)
    generated = set()
    labels = []
    for index, unit in enumerate(problem.batteries):
        configured = names.get(unit.device_id)
        label = configured or f"Battery {index + 1}"
        if not configured:
            generated.add(unit.device_id)
        labels.append(label)
    for index, unit in enumerate(problem.batteries):
        label = labels[index]
        names[unit.device_id] = f"{label}: {index + 1}" if labels.count(label) > 1 else label
    return names, generated


def evidence_name(names, generated_names, identity, fallback):
    """Return an archived name and whether the app generated its leading label."""
    label = names.get(identity)
    if not label:
        return fallback, True
    return label, identity in generated_names


def evidence(plan):
    """Project immutable installation inputs and planned quantities into a read-only evidence document.

    Legacy/incomplete physical snapshots explicitly lack evidence. Missing flow
    intervals stay missing and retain their original index. No current settings,
    corrected tariffs, new forecasts or solver calls participate. Reached bounds
    are observations only: this layer cannot establish why an alternative lost.
    """
    result = {
        "version": EVIDENCE_VERSION,
        "plan_id": plan["plan_id"],
        "summary": [],
        "intervals": [],
    }
    try:
        problem = physical_context(plan)
        result["summary"] = summary_cards(plan, problem)
        result["period"] = {
            "start": problem.intervals[0].start.isoformat(),
            "end": (
                problem.intervals[-1].start + timedelta(hours=problem.intervals[-1].duration_h)
            ).isoformat(),
            "duration_h": sum(interval.duration_h for interval in problem.intervals),
        }
        result["intervals"] = [
            interval_evidence(plan, problem, index) for index in range(len(problem.intervals))
        ]
    except (KeyError, IndexError, TypeError, ValueError, OverflowError):
        return {
            "version": EVIDENCE_VERSION,
            "plan_id": plan["plan_id"],
            "summary": [],
            "intervals": [],
            "issue": "Original plan evidence is incomplete or unavailable for this plan.",
        }

    return result


def summary_cards(plan, problem):
    """Assemble original plan facts in their published card order."""
    currency = plan.get("currency") or ""
    names, generated_names = evidence_names(plan, problem)
    cards = [_planning_basis_card(plan, problem), *_forecast_summary_cards(plan, problem)]
    flows = plan.get("expected_flows", [])
    interval_flows = [
        flows[index] or {} if index < len(flows) else {} for index in range(len(problem.intervals))
    ]
    cards.append(_grid_summary_card(interval_flows))
    for index, source in enumerate(problem.pv_sources):
        label, generated = evidence_name(
            names, generated_names, source.source_id, f"Solar {index + 1}"
        )
        cards.append(
            _solar_summary_card(plan, source, problem.intervals, label, generated_name=generated)
        )
    for index, unit in enumerate(problem.batteries):
        label, generated = evidence_name(
            names, generated_names, unit.device_id, f"Battery {index + 1}"
        )
        cards.extend(
            _battery_summary_cards(unit, interval_flows, label, currency, generated_name=generated)
        )
    for curve in problem.terminal_valuations:
        label, generated = evidence_name(names, generated_names, curve.device_id, "Battery")
        cards.append(_inventory_summary_card(curve, label, currency, generated_name=generated))
    cards.append(_financial_summary_card(plan, currency))
    return cards


def _planning_basis_card(plan, problem):
    """Present the original strategy, solution status and grid limits."""
    status = {
        "optimal": "Optimal within solver tolerance",
        "feasible": "Feasible: Financial optimality is not proved.",
    }.get(plan.get("solution_status"), "Not recorded")
    strategy = {
        "minimize cost": "Minimize cost",
        "minimize consumption": "Minimize consumption: corrected import first, financial cost second",
    }.get(plan.get("strategy"), "Not recorded")
    return card(
        "Planning basis",
        [
            fact("Strategy", strategy),
            fact("Solution", status),
            fact("Currency", plan.get("currency")),
            fact("Grid import limit", problem.grid_import_limit_w, "W"),
            fact("Grid export limit", problem.grid_export_limit_w, "W"),
        ],
    )


def _forecast_summary_cards(plan, problem):
    """Keep horizon totals with the explanation of what demand includes."""
    return [
        card(
            "Forecast totals: Full planning horizon",
            [
                fact(
                    "Total demand forecast: AC"
                    if plan["input_snapshot"].get("load_components")
                    else "Household demand forecast: AC",
                    sum(interval.load_kwh for interval in problem.intervals),
                    "kWh",
                ),
                fact(
                    "Available solar forecast: DC",
                    sum(interval.pv_kwh for interval in problem.intervals),
                    "kWh",
                ),
                fact(
                    "Forecast horizon",
                    sum(interval.duration_h for interval in problem.intervals),
                    "h",
                ),
            ],
        ),
        card(
            "Household forecast: Whole period",
            forecast_facts(plan, "demand"),
            [
                "The original load breakdown records expected and remaining device use. Scheduled cycles, EV charging and heating come from the plan. Each contribution is counted once."
                if plan["input_snapshot"].get("load_components")
                else "This forecast includes household baseload. Separately controlled loads are excluded only when recorded in the demand configuration."
            ],
        ),
    ]


def _grid_summary_card(interval_flows):
    """Report a total only when the entire horizon has recorded grid outcomes."""
    return card(
        "Planned grid exchange: Whole period",
        [
            fact(
                "Total import",
                recorded_total(grid_quantities(flow)[0] for flow in interval_flows),
                "kWh",
            ),
            fact(
                "Total export",
                recorded_total(grid_quantities(flow)[1] for flow in interval_flows),
                "kWh",
            ),
        ],
    )


def _solar_summary_card(plan, source, intervals, label, *, generated_name=False):
    """Attribute archived solar forecast to one named source across the horizon."""
    return card(
        label + ": Whole-period forecast",
        [
            fact(
                "Available forecast: DC: Whole period",
                sum(dict(interval.pv_sources)[source.source_id] for interval in intervals),
                "kWh",
            ),
            *forecast_facts(plan, "solar", source.source_id),
        ],
        generated_name=generated_name,
    )


def _battery_summary_cards(unit, interval_flows, label, currency, *, generated_name=False):
    """Pair a battery's whole-period dispatch with its original starting conditions."""
    battery = unit.battery
    dispatches = [
        next(
            (item for item in flow.get("batteries", []) if item["device_id"] == unit.device_id),
            {},
        )
        for flow in interval_flows
    ]
    return (
        card(
            label + ": Whole-period plan",
            [
                fact(
                    "Total charge: DC terminal",
                    recorded_total(item.get("charge_kwh") for item in dispatches),
                    "kWh",
                ),
                fact(
                    "Total discharge: DC terminal",
                    recorded_total(item.get("discharge_kwh") for item in dispatches),
                    "kWh",
                ),
                fact("Starting SoC", battery.initial_kwh / battery.capacity_kwh * PERCENT, "%"),
                fact(
                    "Final SoC",
                    dispatches[-1]["end_kwh"] / battery.capacity_kwh * PERCENT
                    if recorded_number(dispatches[-1].get("end_kwh"))
                    else None,
                    "%",
                ),
            ],
            generated_name=generated_name,
        ),
        _battery_starting_conditions_card(battery, label, currency, generated_name=generated_name),
    )


def _battery_starting_conditions_card(battery, label, currency, *, generated_name=False):
    """Expose the frozen storage, reserve, efficiency and wear inputs."""
    return card(
        label + ": Starting conditions",
        [
            fact("Initial stored energy", battery.initial_kwh, "kWh"),
            fact("Usable capacity", battery.capacity_kwh, "kWh"),
            fact("Configured reserve", battery.minimum_kwh, "kWh"),
            fact("Charge efficiency", battery.charge_efficiency * PERCENT, "%"),
            fact("Discharge efficiency", battery.discharge_efficiency * PERCENT, "%"),
            {
                **fact(
                    "Wear per internal kWh discharged",
                    battery.wear_cost_per_kwh,
                    currency + "/kWh",
                ),
                "key": "wear_cost_per_kwh",
            },
        ],
        ["Reserve recovery is required."]
        if battery.recover_reserve and battery.initial_kwh < battery.minimum_kwh
        else [],
        generated_name=generated_name,
    )


def _inventory_summary_card(curve, label, currency, *, generated_name=False):
    """Describe the stored-energy estimate separately from cash and commands."""
    return card(
        label + ": Remaining energy valuation",
        [
            fact("Net value per internal kWh", curve.rate, currency + "/kWh"),
            fact("Maximum useful volume", curve.usable_kwh, "kWh"),
            fact(
                "Price basis",
                "Later forecast prices"
                if curve.price_basis == "post_horizon_prices"
                else "Estimated from a repeated trailing price window.",
            ),
        ],
        ["Inventory estimate, not cash income or an extra charging command."],
        generated_name=generated_name,
    )


def _financial_summary_card(plan, currency):
    """Expose the original recorded components with their archived currency."""
    costs = plan.get("independent_costs", {})
    return card(
        "Original expected financial components",
        [
            fact(label, costs.get(key), currency)
            for label, key in (
                ("Import cost", "import_cost"),
                ("Export income", "export_income"),
                ("Bonus income", "bonus_income"),
                ("Battery wear", "wear_cost"),
                ("Remaining inventory value", "terminal_value"),
            )
        ],
    )


@dataclass(frozen=True)
class _IntervalRecord:
    """Keep the original interval duration, physical outcome and virtual command together."""

    interval: Interval
    flow: dict | None
    command: dict


def _battery_observations(battery, dispatch, duration_h):
    """Report only the reached ratings and storage bounds of this dispatch."""
    observations = power_limit(
        "Charge power limit", dispatch.get("charge_kwh"), duration_h, battery.charge_limit_w
    ) + power_limit(
        "Discharge power limit",
        dispatch.get("discharge_kwh"),
        duration_h,
        battery.discharge_limit_w,
    )
    stored = dispatch.get("end_kwh")
    if recorded_number(stored):
        if abs(stored - battery.minimum_kwh) <= STOCK_TOLERANCE_KWH:
            observations.append("Stored energy ends at the configured reserve.")
        if abs(stored - battery.capacity_kwh) <= STOCK_TOLERANCE_KWH:
            observations.append("Stored energy ends at usable capacity.")
    return observations


def _battery_cards(batteries, record, names, generated_names, inverter_groups):
    """Show only recorded battery dispatch and original virtual commands."""
    cards = []
    for unit_index, unit in enumerate(batteries):
        dispatch = next(
            (
                item
                for item in record.flow.get("batteries", [])
                if item["device_id"] == unit.device_id
            ),
            None,
        )
        if dispatch is None:
            continue
        battery = unit.battery
        target = record.command.get("devices", {}).get(unit.device_id, {})
        mode = {
            "fixed_power": "Fixed power",
            "follow_grid_target": "Zero on the meter: Local regulation is active.",
        }.get(target.get("mode"))
        if "fallback_power_w" in target:
            mode = "Solar surplus: Local charge-only regulation is active."
        observations = _battery_observations(battery, dispatch, record.interval.duration_h)
        stored = dispatch.get("end_kwh")
        label, generated = evidence_name(
            names, generated_names, unit.device_id, f"Battery {unit_index + 1}"
        )
        cards.append(
            card(
                label + ": Planned battery",
                [
                    fact("Control mode", mode),
                    fact(
                        "Fixed power target (+ discharge)",
                        "Not applicable"
                        if target.get("mode") == "follow_grid_target"
                        else target.get("power_w"),
                        "W",
                    ),
                    fact("Charge: DC terminal", dispatch.get("charge_kwh"), "kWh"),
                    fact("Discharge: DC terminal", dispatch.get("discharge_kwh"), "kWh"),
                    fact("Stored energy", stored, "kWh"),
                    fact(
                        "End SoC",
                        stored / battery.capacity_kwh * PERCENT
                        if recorded_number(stored)
                        else None,
                        "%",
                    ),
                    fact("Charge limit", battery.charge_limit_w, "W"),
                    fact("Discharge limit", battery.discharge_limit_w, "W"),
                ],
                observations,
                group=inverter_groups[unit.inverter_id],
                generated_name=generated,
            )
        )
    return cards


def _solar_production(command, source_id):
    """Describe the archived virtual command independently of physical dispatch."""
    enabled = command.get("devices", {}).get(source_id, {}).get("enabled")
    if enabled is False:
        return "Curtailment requested"
    if enabled is True:
        return "Production allowed"
    return "Fixed production"


def _solar_cards(plan, sources, record, names, generated_names, inverter_groups):
    """Describe solar availability and retained curtailment even when dispatch is absent."""
    cards = []
    for source_index, source in enumerate(sources):
        solar = next(
            (
                item
                for item in (record.flow or {}).get("solar", [])
                if item["source_id"] == source.source_id
            ),
            {},
        )
        label, generated = evidence_name(
            names, generated_names, source.source_id, f"Solar {source_index + 1}"
        )
        cards.append(
            card(
                label + ": Solar",
                [
                    fact(
                        "Available forecast: DC",
                        dict(record.interval.pv_sources)[source.source_id],
                        "kWh",
                    ),
                    fact("Planned use: DC", solar.get("used_kwh"), "kWh"),
                    fact("Solar production", _solar_production(record.command, source.source_id)),
                    fact("Curtailment permitted", "Yes" if source.can_curtail else "No"),
                    *forecast_facts(plan, "solar", source.source_id),
                ],
                ["Production disabled in this plan."] if solar.get("enabled") is False else [],
                group=inverter_groups[source.inverter_id],
                generated_name=generated,
            )
        )
    return cards


def _converter_cards(problem, interval, flow, inverter_groups):
    """Report all archived converters, with missing outcomes kept unknown."""
    cards = []
    for converter in problem.inverters:
        dispatch = next(
            (
                item
                for item in (flow or {}).get("inverters", [])
                if item["inverter_id"] == converter.inverter_id
            ),
            {},
        )
        cards.append(
            card(
                "Connection and limits",
                [
                    fact("AC import", dispatch.get("import_kwh"), "kWh"),
                    fact("AC export", dispatch.get("export_kwh"), "kWh"),
                    fact("Shared AC limit", converter.ac_limit_w, "W"),
                    fact(
                        "Physical clipping recorded",
                        "Yes"
                        if dispatch.get("clipping") is True
                        else "No"
                        if dispatch.get("clipping") is False
                        else None,
                    ),
                    fact("Conversion efficiency", converter.efficiency * PERCENT, "%"),
                ],
                power_limit(
                    "Shared AC import limit",
                    dispatch.get("import_kwh"),
                    interval.duration_h,
                    converter.ac_limit_w,
                )
                + power_limit(
                    "Shared AC export limit",
                    dispatch.get("export_kwh"),
                    interval.duration_h,
                    converter.ac_limit_w,
                ),
                group=inverter_groups[converter.inverter_id],
            )
        )
    return cards


def _complete_interval_outcomes(problem, flow):
    """Require all expected devices and their known physical quantities."""
    complete = flow is not None and all(recorded_number(value) for value in grid_quantities(flow))
    if complete:
        complete = all(
            {item.get(key) for item in flow.get(collection, [])} == expected
            and all(
                recorded_number(item.get(field))
                for item in flow.get(collection, [])
                for field in fields
            )
            for collection, key, expected, fields in (
                (
                    "batteries",
                    "device_id",
                    {unit.device_id for unit in problem.batteries},
                    ("charge_kwh", "discharge_kwh", "end_kwh"),
                ),
                (
                    "solar",
                    "source_id",
                    {source.source_id for source in problem.pv_sources},
                    ("used_kwh",),
                ),
                (
                    "inverters",
                    "inverter_id",
                    {converter.inverter_id for converter in problem.inverters},
                    ("import_kwh", "export_kwh"),
                ),
            )
        )
    return complete


def _covering_entry(rows, start, default):
    """Select the first archived row whose half-open range covers the interval."""
    return next(
        (
            row
            for row in rows
            if datetime.fromisoformat(row["start"]) <= start < datetime.fromisoformat(row["end"])
        ),
        default,
    )


def _interval_forecast_card(plan, interval, interval_index):
    """Report the frozen forecast quantities separately from prices."""
    return card(
        "Forecast inputs",
        [
            fact(
                "Household demand: AC",
                plan["input_snapshot"]["problem"]["intervals"][interval_index]["load_kwh"],
                "kWh",
            ),
            fact("Available solar: DC", interval.pv_kwh, "kWh"),
        ],
    )


def _interval_rate_card(plan, interval, currency):
    """Describe the archived tariff and its source together."""
    tariff = _covering_entry(plan["input_snapshot"].get("tariff_evidence", []), interval.start, {})
    return card(
        "Electricity rates",
        [
            fact("Import rate before conditional bonuses", interval.buy_price, currency + "/kWh"),
            fact("Export rate before conditional bonuses", interval.sell_price, currency + "/kWh"),
            fact(
                "Market price evidence",
                {"published": "Published", "forecast": "Forecast"}.get(
                    tariff.get("price_kind"), "Not recorded"
                ),
            ),
            fact("Native resolution", tariff.get("native_resolution_minutes"), "minutes"),
        ],
    )


def _interval_grid_card(problem, interval, flow):
    """Describe recorded grid quantities and reached bounds for one interval."""
    imported, exported = grid_quantities(flow)
    return card(
        "Planned grid exchange: AC",
        [
            fact("Import", imported, "kWh"),
            fact("Export", exported, "kWh"),
        ],
        power_limit(
            "Grid import limit",
            imported,
            interval.duration_h,
            problem.grid_import_limit_w,
        )
        + power_limit(
            "Grid export limit",
            exported,
            interval.duration_h,
            problem.grid_export_limit_w,
        ),
    )


def interval_evidence(plan, problem, interval_index):
    """Project one archived interval without allocating shared-bus energy to an invented source route."""
    currency = plan.get("currency") or ""
    names, generated_names = evidence_names(plan, problem)
    flows = plan.get("expected_flows", [])
    interval = problem.intervals[interval_index]
    command = _covering_entry(plan.get("steps", []), interval.start, {})
    flow = flows[interval_index] if interval_index < len(flows) else None
    record = _IntervalRecord(interval, flow, command)
    inverter_groups = {}
    for converter_index, converter in enumerate(problem.inverters):
        label, generated = evidence_name(
            names,
            generated_names,
            converter.inverter_id,
            f"Inverter {converter_index + 1}",
        )
        group = {"id": converter.inverter_id, "title": label}
        if generated:
            group["generated_name"] = True
        inverter_groups[converter.inverter_id] = group
    cards = [
        _interval_forecast_card(plan, interval, interval_index),
        _interval_rate_card(plan, interval, currency),
        card("Household forecast", forecast_facts(plan, "demand")),
    ]
    if flow is not None:
        cards.append(_interval_grid_card(problem, interval, flow))
        cards.extend(
            _battery_cards(problem.batteries, record, names, generated_names, inverter_groups)
        )
    cards.extend(
        _solar_cards(plan, problem.pv_sources, record, names, generated_names, inverter_groups)
    )
    cards.extend(_converter_cards(problem, interval, flow, inverter_groups))
    cards.extend(bonus_cards(plan, interval_index))
    complete = _complete_interval_outcomes(problem, flow)
    return {
        "start": interval.start.isoformat(),
        "end": (interval.start + timedelta(hours=interval.duration_h)).isoformat(),
        "cards": cards,
        "issue": None
        if complete
        else "Some planned physical outcomes were not recorded for this interval.",
    }


def _bonus_counter_before(rule, counters, interval_index):
    """Use a recorded prior counter unless the frozen bonus period has reset."""
    if interval_index == 0:
        return rule["initial_kwh"]
    if rule["periods"][interval_index] != rule["periods"][interval_index - 1]:
        return 0
    return counters[interval_index - 1] if interval_index <= len(counters) else None


def bonus_cards(plan, interval_index):
    """Show frozen compiled bonus rates, caps and original counters without settling or guessing absent credits."""
    cards = []
    rules = plan["input_snapshot"]["problem"].get("export_bonuses", [])
    for rule_index, rule in enumerate(rules):
        outcome = next(
            (
                entry
                for entry in plan.get("expected_bonuses", [])
                if entry["rule_id"] == rule["rule_id"]
            ),
            {},
        )
        credits = outcome.get("quota_kwh", [])
        counters = outcome.get("counters_kwh", [])
        before = _bonus_counter_before(rule, counters, interval_index)
        cards.append(
            card(
                "Export bonus" if len(rules) == 1 else f"Export bonus {rule_index + 1}",
                [
                    fact(
                        "Effective bonus rate",
                        rule["rates"][interval_index],
                        (plan.get("currency") or "") + "/kWh",
                    ),
                    fact("Period cap", rule["caps_kwh"][interval_index], "kWh"),
                    fact("Counter before this interval", before, "kWh"),
                    fact(
                        "Planned credited volume",
                        credits[interval_index] if interval_index < len(credits) else None,
                        "kWh",
                    ),
                ],
                generated_name=True,
            )
        )
    return cards
