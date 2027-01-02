"""Archive Home Assistant boundary observations for the explanatory Savings chart."""

from datetime import date, datetime, timedelta
from itertools import batched
from math import fsum, isfinite
from zoneinfo import ZoneInfo

from open_energy_planner.core.calendar import day_window

SAMPLE_MAX_AGE = timedelta(hours=1)
ONE_DAY = timedelta(days=1)
PROGRESS = "battery-inventory-progress.json"
DOCUMENT_BATCH_SIZE = 128
MISSING_HISTORY = "Battery inventory history is unavailable for this period."
CHANGED_BATTERIES = "Historical battery configuration is unavailable or changed in this period."
NO_BATTERIES = "No home batteries were configured for this period."


def _month_document(day):
    """Keep archived observations in directly addressed calendar month documents."""
    return f"battery-inventory-{day[:7]}.json"


def _battery_bindings(plan):
    """Use only the original home battery identity, sensor and capacity."""
    bindings = (plan or {}).get("comparison_bindings")
    if bindings is None:
        return None
    return {
        battery["device_id"]: [battery["soc_entity"], battery["capacity_kwh"]]
        for battery in bindings["batteries"]
    }


def _historical_batteries(store, plans, start, end):
    """Require a stable archived battery configuration across the complete day."""
    plan_id = store.context_plan(start)
    initial = _battery_bindings(plans.get_context(plan_id)) if plan_id else None
    if initial is None:
        return None
    context_hashes = set()
    for activation in store.activations(start, end):
        context_hash = activation["context_hash"]
        plan_id = activation["plan_id"]
        if plan_id and context_hash not in context_hashes:
            context_hashes.add(context_hash)
            if _battery_bindings(plans.get_context(plan_id)) != initial:
                return None
    return initial


def inventory_request(store, documents, plans, first, now, timezone):
    """Capture the latest completed day first, then work through older retained days."""
    zone = ZoneInfo(timezone)
    latest = now.astimezone(zone).date() - ONE_DAY
    earliest = first.astimezone(zone).date()
    progress = documents.read_many([PROGRESS]).get(PROGRESS, {})
    if progress.get("timezone") != timezone:
        progress = {}
    next_day = date.fromisoformat(progress["forward"]) if progress else latest
    forward = next_day <= latest
    day = next_day if forward else date.fromisoformat(progress["older"])
    if day < earliest:
        return None
    start, end = day_window(day.isoformat(), timezone)
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "battery_inventory": {
            "day": day.isoformat(),
            "timezone": timezone,
            "batteries": _historical_batteries(store, plans, start, end),
            "forward": forward,
        },
    }


def _valid_sample(sample, boundary):
    """Admit only genuine percentage observations within the requested boundary window."""
    if sample is None:
        return False
    observed, value = sample
    observed = datetime.fromisoformat(observed)
    if (
        observed.utcoffset() is None
        or not boundary - SAMPLE_MAX_AGE <= observed <= boundary
        or type(value) not in (int, float)
        or not isfinite(value)
        or not 0 <= value <= 100
    ):
        raise ValueError("Invalid battery inventory response")
    return True


def _inventory_result(pending, observations):
    """Require both boundaries for every battery before exposing the sum in kWh."""
    batteries = pending["battery_inventory"]["batteries"]
    sensors = {sensor for sensor, _capacity in (batteries or {}).values()}
    if not isinstance(observations, dict) or set(observations) != sensors:
        raise ValueError("Invalid battery inventory response")
    if batteries is None:
        return {"issue": CHANGED_BATTERIES}
    if not batteries:
        return {"issue": NO_BATTERIES}
    edges = [datetime.fromisoformat(pending[key]) for key in ("start", "end")]
    missing = {}
    for sensor, readings in observations.items():
        absent = [
            key
            for key, reading, edge in zip(("start", "end"), readings, edges, strict=True)
            if not _valid_sample(reading, edge)
        ]
        if absent:
            missing[sensor] = absent
    if missing:
        return {"missing": missing}
    delta = fsum(
        (observations[sensor][1][1] - observations[sensor][0][1]) * capacity / 100
        for sensor, capacity in batteries.values()
    )
    return {"kwh": delta}


def retain_inventory(documents, pending, body):
    """Commit a compact day result and advance only an acknowledged backfill cursor."""
    if (
        set(body) != {"request_version", "battery_inventory"}
        or body["request_version"] != pending["version"]
    ):
        raise ValueError("Invalid battery inventory response")
    result = _inventory_result(pending, body["battery_inventory"])
    details = pending["battery_inventory"]
    day = date.fromisoformat(details["day"])
    name = _month_document(details["day"])
    with documents.transaction():
        existing = documents.read_many([name, PROGRESS])
        month = existing.get(name, {})
        month[details["day"]] = {**result, "start": pending["start"], "end": pending["end"]}
        documents.write(name, month)
        progress = existing.get(PROGRESS, {})
        if progress.get("timezone") != details["timezone"]:
            progress = {"timezone": details["timezone"], "older": (day - ONE_DAY).isoformat()}
        if details["forward"]:
            progress["forward"] = (day + ONE_DAY).isoformat()
        else:
            progress["older"] = (day - ONE_DAY).isoformat()
        documents.write(PROGRESS, progress)


def _bin_inventory(row, days):
    """Do not combine a partial set of days into a daily or monthly inventory total."""
    period = row["period"]
    left, right = datetime.fromisoformat(row["start"]), datetime.fromisoformat(row["end"])
    selected = [day for day in days if left <= datetime.fromisoformat(day["start"]) < right]
    if not selected or (len(period) == 10 and len(selected) != 1):
        return {"issue": MISSING_HISTORY}
    expected = left
    for day in sorted(selected, key=lambda day: day["start"]):
        if datetime.fromisoformat(day["start"]) != expected:
            return {"issue": MISSING_HISTORY}
        if "kwh" not in day:
            return {key: day[key] for key in ("issue", "missing") if key in day}
        expected = datetime.fromisoformat(day["end"])
    if expected != right:
        return {"issue": MISSING_HISTORY}
    return {"kwh": fsum(day["kwh"] for day in selected)}


def attach_inventory(documents, rows):
    """Read archived stock independently of the cash and its comparison coverage."""
    months = {}
    names = dict.fromkeys(_month_document(row["period"]) for row in rows)
    for batch in batched(names, DOCUMENT_BATCH_SIZE):
        months.update(documents.read_many(batch))
    for row in rows:
        period = row["period"]
        days = months.get(_month_document(period), {})
        candidates = [days[period]] if period in days else days.values()
        row["battery_inventory"] = _bin_inventory(row, candidates)
        row.pop("period")
