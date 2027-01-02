"""Archive Home Assistant boundary observations for the explanatory Savings chart."""

from datetime import date, datetime, timedelta
from itertools import pairwise
from math import fsum, isfinite
from zoneinfo import ZoneInfo

from open_energy_planner.core.calendar import day_window

from .battery_energy import (
    MISSING_ENERGY,
    bin_energy,
    energy_result,
)
from .model import DAILY_PROGRESS_DOCUMENT

ONE_DAY = timedelta(days=1)
PROGRESS = "battery-energy-progress.json"
INVENTORY_DOCUMENT_PREFIX = "battery-inventory-"
MISSING_HISTORY = "Battery inventory history is unavailable for this period."
CHANGED_BATTERIES = "Historical battery configuration is unavailable or changed in this period."
NO_BATTERIES = "No home batteries were configured for this period."


def _month_document(day):
    """Keep archived observations in directly addressed calendar month documents."""
    return f"{INVENTORY_DOCUMENT_PREFIX}{day[:7]}.json"


def _battery_bindings(plan, *, meters):
    """Use only the original home battery identity, sensor and capacity."""
    bindings = (plan or {}).get("comparison_bindings")
    if bindings is None:
        return None
    fields = ("charge_energy_entity", "energy_entity") if meters else ("soc_entity", "capacity_kwh")
    return {
        battery["device_id"]: [battery.get(field) for field in fields]
        for battery in bindings["batteries"]
    }


def _binding_groups(activations):
    """Reuse an original plan only for activations with identical recorded bindings."""
    groups = {}
    for item in activations:
        plan_id = item["plan_id"]
        groups.setdefault(item["context_hash"] or plan_id, []).append(plan_id)
    return groups.values()


def _surviving_bindings(plans, identities, day_plan_id):
    """Recover a compact projection or an independently verified original plan leaf."""
    ordered = list(reversed(identities))
    if day_plan_id in ordered:
        ordered.remove(day_plan_id)
        ordered.insert(0, day_plan_id)
    for plan_id in dict.fromkeys(ordered):
        if (context := plans.get_context(plan_id)) and "comparison_bindings" in context:
            return context
        original = plans.get_plan(plan_id, fields=("comparison_bindings",))
        if original and "comparison_bindings" in original:
            return original
    return None


def _unchanged_bindings(contexts, *, meters):
    """Return one verified binding map and distinguish an observed change from absent evidence."""
    values = [_battery_bindings(context, meters=meters) for context in contexts]
    if not values or None in values:
        return None, False
    if any(value != values[0] for value in values[1:]):
        return None, True
    return values[0], False


def historical_batteries(store, plans, window, retained):
    """Read sealed binding evidence or reconstruct it from each historical configuration."""
    if "battery_sources" in retained:
        return retained["battery_sources"]
    start, end = window
    activations = store.activations(start, end, planned_only=True)
    if not activations or datetime.fromisoformat(activations[0]["activated_at"]) > start:
        return {"batteries": None, "energy_meters": None, "meters_changed": False}
    contexts = [
        _surviving_bindings(plans, identities, retained.get("day_plan_id"))
        for identities in _binding_groups(activations)
    ]
    stock, _stock_changed = _unchanged_bindings(contexts, meters=False)
    energy, meters_changed = _unchanged_bindings(contexts, meters=True)
    return {"batteries": stock, "energy_meters": energy, "meters_changed": meters_changed}


def _calendar_matches(checkpoint, timezone):
    """Wait for Savings to choose its calendar and preserve it across timezone changes."""
    cash = checkpoint.get(DAILY_PROGRESS_DOCUMENT, {})
    inventory = checkpoint.get(PROGRESS, {})
    return cash.get("timezone") == timezone and inventory.get("timezone", timezone) == timezone


def inventory_request(documents, bounds, timezone):
    """Capture the latest completed day first, then work through older retained days."""
    first, now = bounds
    zone = ZoneInfo(timezone)
    latest = now.astimezone(zone).date() - ONE_DAY
    _, latest_end = day_window(latest.isoformat(), timezone)
    if latest_end.minute and now < latest_end + timedelta(minutes=60 - latest_end.minute):
        latest -= ONE_DAY
    earliest = first.astimezone(zone).date()
    checkpoint = documents.read_many([PROGRESS, DAILY_PROGRESS_DOCUMENT])
    if not _calendar_matches(checkpoint, timezone):
        return None
    progress = checkpoint.get(PROGRESS, {})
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
            "forward": forward,
        },
    }


def _valid_sample(sample, boundary):
    """Admit only genuine percentage observations within the requested boundary window."""
    if sample is None:
        return False
    observed, value = sample
    observed = datetime.fromisoformat(observed)
    if observed.utcoffset() is None or observed > boundary:
        raise ValueError("Invalid battery inventory response")
    if type(value) not in (int, float) or not 0 <= value <= 100:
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
    missing = _missing_boundaries(pending, observations)
    if missing:
        return {"missing": missing}
    delta = fsum(
        (observations[sensor][1][1] - observations[sensor][0][1]) * capacity / 100
        for sensor, capacity in batteries.values()
    )
    return {"kwh": delta}


def _missing_boundaries(pending, observations):
    """Identify every missing start or end sample in a validated sensor response."""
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
    return missing


def _inventory_results(pending, body, boundaries):
    """Validate the complete peer receipt before the archive transaction."""
    details = pending["battery_inventory"]
    fields = {"request_version", "battery_inventory"}
    if "energy_meters" in details:
        fields.add("battery_energy")
    if set(body) != fields or body["request_version"] != pending["version"]:
        raise ValueError("Invalid battery inventory response")
    result = _inventory_result(pending, body["battery_inventory"])
    energy = (
        energy_result(details, body["battery_energy"], boundaries)
        if "battery_energy" in body
        else None
    )
    return result, energy


def _retained_day(previous, result, energy, boundaries):
    """Keep archived stock when a meter backfill can no longer read the original SoC."""
    if energy is None:
        return {**result, **boundaries}
    if (
        "kwh" not in result
        and isinstance(previous, dict)
        and all(previous.get(key) == value for key, value in boundaries.items())
    ):
        archived = _archived_result(previous)
        if "kwh" in archived:
            result = archived
    return {**result, **boundaries, "energy": energy}


def retain_inventory(documents, pending, body):
    """Commit a compact day result and advance only an acknowledged backfill cursor."""
    details = pending["battery_inventory"]
    day = date.fromisoformat(details["day"])
    name = _month_document(details["day"])
    boundaries = {key: pending[key] for key in ("start", "end")}
    result, energy = _inventory_results(pending, body, boundaries)
    with documents.transaction():
        existing = documents.read_many([name, PROGRESS, DAILY_PROGRESS_DOCUMENT])
        if not _calendar_matches(existing, details["timezone"]):
            raise ValueError("Invalid battery inventory response")
        month = existing.get(name, {})
        month[details["day"]] = _retained_day(month.get(details["day"]), result, energy, boundaries)
        documents.write(name, month)
        progress = existing.get(PROGRESS, {})
        if not progress:
            progress = {"timezone": details["timezone"], "older": (day - ONE_DAY).isoformat()}
        if details["forward"]:
            progress["forward"] = (day + ONE_DAY).isoformat()
        else:
            progress["older"] = (day - ONE_DAY).isoformat()
        documents.write(PROGRESS, progress)


def _select_days(row, days):
    """Return all complete local days covered by this chart bin."""
    left, right = datetime.fromisoformat(row["start"]), datetime.fromisoformat(row["end"])
    selected = sorted(
        (day for day in days if left <= datetime.fromisoformat(day["start"]) < right),
        key=lambda day: datetime.fromisoformat(day["start"]),
    )
    return selected if _covers_bin(selected, left, right) else []


def _bin_inventory(selected):
    """Expose the total stock change only when every day has measured boundaries."""
    results = [_archived_result(day) for day in selected]
    for result in results:
        if "kwh" not in result:
            return result
    return {"kwh": fsum(result["kwh"] for result in results)}


def _archived_result(day):
    """Validate the stored result before exposing it to the chart and tooltip."""
    results = day.keys() - {"start", "end", "energy"}
    if results == {"kwh"} and type(day["kwh"]) in (int, float) and isfinite(day["kwh"]):
        return {"kwh": day["kwh"]}
    if results == {"issue"} and day["issue"] in (CHANGED_BATTERIES, NO_BATTERIES):
        return {"issue": day["issue"]}
    if results == {"missing"} and _valid_missing_boundaries(day["missing"]):
        return {"missing": day["missing"]}
    return {"issue": MISSING_HISTORY}


def _valid_missing_boundaries(missing):
    """Allow only nonempty sensor mappings with known, distinct day edges."""
    return (
        isinstance(missing, dict)
        and bool(missing)
        and all(
            isinstance(sensor, str)
            and sensor.startswith("sensor.")
            and isinstance(edges, list)
            and 0 < len(edges) <= 2
            and all(edge in ("start", "end") for edge in edges)
            and len(set(edges)) == len(edges)
            for sensor, edges in missing.items()
        )
    )


def _covers_bin(days, start, end):
    """Check that the dated records cover the entire requested bin with no gaps."""
    if not days:
        return False
    if (
        datetime.fromisoformat(days[0]["start"]) != start
        or datetime.fromisoformat(days[-1]["end"]) != end
    ):
        return False
    return all(
        datetime.fromisoformat(left["end"]) == datetime.fromisoformat(right["start"])
        for left, right in pairwise(days)
    )


def chart_inventory(row, days):
    """Keep the original inventory projection available independently of meter records."""
    return chart_battery_activity(row, days)[0]


def chart_battery_activity(row, days):
    """Read both battery explanations from the same optional Savings month."""
    period = row["period"]
    try:
        candidates = days.values() if len(period) == 7 else (days[period],)
        selected = _select_days(row, candidates)
    except (ValueError, TypeError, LookupError, AttributeError):
        selected = []
    stock = _project_bin(_bin_inventory, selected, MISSING_HISTORY)
    energy = _project_bin(bin_energy, selected, MISSING_ENERGY)
    return stock, energy


def _project_bin(project, days, issue):
    """A damaged optional record must never interfere with the cash result."""
    if days:
        try:
            return project(days)
        except (ValueError, TypeError, LookupError, AttributeError, OverflowError):
            pass
    return {"issue": issue}
