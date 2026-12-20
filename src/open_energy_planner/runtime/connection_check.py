"""Read Home Assistant connection evidence without writing or controlling equipment."""

from datetime import UTC, datetime, timedelta

from aiohttp import web

from open_energy_planner.home_assistant.observations import capture_deadline
from open_energy_planner.home_assistant.plan_api import NO_STORE, command_mode
from open_energy_planner.solar.api import SOLAR_RUNTIME

POWER_COMPARISON_TOLERANCE_W = 100
SOLAR_HISTORY_INTERVAL = timedelta(hours=1)


def _reading(binding, report, observations, now):
    """Return one normalized measurement and preserve its provenance when stale."""
    sample = observations.get(binding.key)
    if sample is None:
        return {"entity": binding.entity_id, "status": "unavailable"}
    current = capture_deadline(binding, report) > now
    return {
        "entity": binding.entity_id,
        "status": "available" if current else "stale",
        "value": sample.value if current else None,
        "unit": sample.unit,
        "at": sample.observed_at.isoformat(),
    }


def _connection_readings(live, now):
    """Use only the accepted capture for the currently configured sensor revision."""
    if live is None or live.configuration is None:
        return {}
    configuration = live.configuration
    report = live.report
    if report is not None and report.config_revision != configuration.revision:
        report = None
    observations = {item.key: item for item in report.readings} if report else {}
    return {
        binding.key: _reading(binding, report, observations, now)
        for binding in configuration.bindings
        if binding.key.startswith(("grid.power", "battery."))
    }


def _current_step(plan, now):
    """Select the half-open execution interval from the same plan sent to Home Assistant."""
    return next(
        (
            step
            for step in (plan["steps"] if plan else ())
            if datetime.fromisoformat(step["start"]) <= now < datetime.fromisoformat(step["end"])
        ),
        None,
    )


def _comparable(reading, since):
    """Require fresh power evidence within the current plan and command interval."""
    return (
        reading
        and reading["status"] == "available"
        and datetime.fromisoformat(reading["at"]) >= since
    )


def _power_result(readings, target, since):
    """Compare like-signed normalized watts without interpreting unknown power as zero."""
    if not readings or not all(_comparable(reading, since) for reading in readings):
        return "unverified"
    actual = sum(reading["value"] for reading in readings)
    return "matches" if abs(actual - target) <= POWER_COMPARISON_TOLERANCE_W else "differs"


def _battery_result(command, readings, grid, since):
    """Keep acknowledgement, battery power, and shared grid evidence independent."""
    if not command:
        return "no_target"
    if since is None:
        return "unverified"
    if "fallback_power_w" in command:
        reading = readings.get("power")
        if _comparable(reading, since):
            tolerance = POWER_COMPARISON_TOLERANCE_W
            if not command["fallback_power_w"] - tolerance <= reading["value"] <= tolerance:
                return "differs"
        return "unverified"
    if command["mode"] == "follow_grid_target":
        result = _power_result(grid, 0, since)
        return f"grid_{result}"
    return _power_result((readings.get("power"),), command["power_w"], since)


def _battery_rows(readings, step, plan, acknowledged):
    """Group readings using the same stable battery identities as command publication."""
    batteries = {}
    grid = []
    for key, reading in readings.items():
        if key.startswith("grid.power"):
            grid.append(reading)
        else:
            identity, _, quantity = key.removeprefix("battery.").rpartition(".")
            batteries.setdefault(identity, {})[quantity] = reading
    commands = step["devices"] if step else {}
    since = (
        max(datetime.fromisoformat(step["start"]), datetime.fromisoformat(plan["generated_at"]))
        if step and acknowledged
        else None
    )
    return grid, [
        {
            "id": identity,
            "readings": sensors,
            "command": command,
            "response": _battery_result(command, sensors, grid, since),
        }
        for identity, sensors in batteries.items()
        if (command := commands.get(identity)) is None or command.get("kind") == "battery"
    ]


def _solar_reading(history, now):
    """Read the most recent complete pair of cumulative records as hourly energy."""
    hours = history.hours[-2:] if history else ()
    if len(hours) != 2:
        return None
    previous, current = hours
    end = current.start + SOLAR_HISTORY_INTERVAL
    if (
        end > now
        or current.start - previous.start != SOLAR_HISTORY_INTERVAL
        or current.total_kwh < previous.total_kwh
    ):
        return None
    return {"value": current.total_kwh - previous.total_kwh, "unit": "kWh", "at": end.isoformat()}


def _solar_rows(solar, now):
    """Expose recorded solar evidence as hourly energy. Forecasts are not live power."""
    return [
        {
            "entity": source.entity_id,
            "reading": _solar_reading(solar.histories.get(source.entity_id), now),
        }
        for source in (solar.configuration.sources if solar.configuration else ())
    ]


def connection_evidence(repository, live, solar, *, now=None):
    """Project read-only installation evidence from committed commands and accepted observations."""
    if live is None:
        return None
    now = datetime.now(UTC) if now is None else now
    state, _, plan = command_mode(repository, live)
    acknowledged = bool(plan and plan["plan_id"] == state["acknowledged_plan"])
    step = _current_step(plan, now)
    grid, batteries = _battery_rows(_connection_readings(live, now), step, plan, acknowledged)
    return {
        "checked_at": now.isoformat(),
        "plan_id": plan["plan_id"] if plan else None,
        "acknowledged": acknowledged,
        "interval": {key: step[key] for key in ("start", "end")} if step else None,
        "grid": grid,
        "batteries": batteries,
        "solar": _solar_rows(solar, now),
    }


def register_connection_check(app, repository, live):
    """Register the authenticated read-only diagnostic shared by Installation and Planning."""

    async def check(request):
        """Read only the current evidence and prevent caching of stale targets."""
        evidence = connection_evidence(repository, live, request.app[SOLAR_RUNTIME])
        return web.json_response({"connection": evidence}, headers=NO_STORE)

    app.router.add_get("/v1/connection-check", check)
