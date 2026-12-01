"""Compare committed battery and EV advice with accepted measurements."""

from datetime import UTC, datetime

from ..home_assistant.plan_api import command_mode
from .live import _battery_readings
from .planning import PlanningToolError, _instant

_MAX_DEVICES = 24


def _battery_evidence(live, now):
    """Match normalized battery readings by the configured device identity."""
    capture = _battery_readings(live, now)
    grouped = {}
    for reading in capture["readings"]:
        identity, _, quantity = reading["key"].removeprefix("battery.").rpartition(".")
        grouped.setdefault(identity, {"captured_at": capture["captured_at"]})[quantity] = {
            key: reading[key] for key in ("value", "unit", "observed_at")
        }
    for issue in capture.get("issues", ()):
        identity, _, quantity = issue["key"].removeprefix("battery.").rpartition(".")
        grouped.setdefault(identity, {"captured_at": capture["captured_at"]})[quantity] = {
            "value": None,
            "issue": issue["reason"],
        }
    return grouped


def _next_ev_charge(steps, identity, session, now):
    """Select the next positive command on the same known EV connection."""
    for step in steps:
        if _instant(step["start"]) <= now:
            continue
        command = step["devices"].get(identity, {})
        if (
            command.get("kind") == "ev"
            and command["power_w"] > 0
            and (session is None or command.get("session_id") == session)
        ):
            return step["start"]
    return None


def _device_row(kind, identity, command, observed):
    """Project the exact device command, preserving zero and grid-following modes."""
    return {
        "kind": kind,
        "device_id": identity,
        "planned_now": {key: command[key] for key in ("mode", "power_w") if key in command}
        if command is not None
        else None,
        "observed": observed,
    }


def _ev_rows(ev, steps, commands, now):
    """Match fresh EV captures to their active and upcoming connection-session advice."""
    points = {point["id"]: point for point in ev.live(now)}
    for identity in sorted(commands.keys() | points.keys()):
        command, actual = commands.get(identity), points.get(identity, {})
        session = actual.get("session_id")
        planned_session = command.get("session_id") if command else None
        matches = session == planned_session if session and planned_session else None
        running = bool(command and command["power_w"] > 0 and matches is not False)
        observed = (
            {
                "captured_at": ev.report["at"],
                "connected": actual.get("connected"),
                "power_w": actual.get("power_w"),
            }
            if actual
            else None
        )
        yield {
            **_device_row("ev", identity, command, observed),
            "observed_session_matches_command": matches,
            "next_planned_charge_at": _next_ev_charge(steps, identity, session, now)
            if actual.get("connected") is not False and not running
            else None,
        }


def _command_rows(step, kind):
    """Read the selected device class from the committed Home Assistant step."""
    return {
        identity: command
        for identity, command in (step["devices"] if step else {}).items()
        if command["kind"] == kind
    }


def _current_step(steps, now):
    """Use the half-open interval from the same command envelope sent to Home Assistant."""
    return next(
        (step for step in steps if _instant(step["start"]) <= now < _instant(step["end"])),
        None,
    )


def execution_status(planning, *, device_id=None, now=None):
    """Read one current plan and fresh evidence without scheduling or applying commands."""
    state, _, plan = command_mode(planning.repository, planning.live)
    now = datetime.now(UTC) if now is None else now
    steps = plan.get("steps", ()) if plan else ()
    step = _current_step(steps, now)
    battery_observations = _battery_evidence(planning.live, now)
    battery_commands = _command_rows(step, "battery")
    batteries = [
        _device_row(
            "battery", identity, battery_commands.get(identity), battery_observations.get(identity)
        )
        for identity in sorted(battery_commands.keys() | battery_observations.keys())
    ]
    rows = [*batteries, *_ev_rows(planning.ev, steps, _command_rows(step, "ev"), now)]
    selected = [row for row in rows if device_id is None or row["device_id"] == device_id]
    if device_id is not None and not selected:
        raise PlanningToolError("No current plan or measurement evidence for that device ID.")
    plan_id = plan["plan_id"] if plan else None
    acknowledged = state["acknowledged_plan"]
    return {
        "installation_id": state["instance_id"],
        "as_of": now.isoformat(),
        "control_enabled": state["enabled"],
        "command_suspended": state["command_suspended"],
        "plan": {key: plan[key] for key in ("plan_id", "generated_at", "valid_until")}
        if plan
        else None,
        "home_assistant_acknowledged_plan_id": acknowledged,
        "current_plan_acknowledged": acknowledged == plan_id if plan_id else None,
        "command_step": {key: step[key] for key in ("start", "end", "grid_control_mode")}
        if step
        else None,
        "automation_result": None,
        "devices": selected[:_MAX_DEVICES],
        "truncated": len(selected) > _MAX_DEVICES,
    }
