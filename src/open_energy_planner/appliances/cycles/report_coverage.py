"""Track bounded periods of genuinely observed HA power reports independently of Recorder holds."""

from datetime import timedelta
from math import isfinite

from .model import MAX_CYCLE_POWER_W, instant

MAX_REPORT_GAP_SECONDS = 600
RETENTION_HOURS = 14


def _usable_reported_power(power_states):
    """Validate the latest reported power after converting W or kW to watts.

    Reject absent or malformed samples and values outside the finite, supported
    range from zero to the maximum cycle power.
    """
    value = power_states[-1] if power_states else None
    try:
        power = float(value["state"]) * {"W": 1, "kW": 1000}[value["unit"]]
    except (TypeError, KeyError, ValueError, OverflowError):
        return False
    return isfinite(power) and 0 <= power <= MAX_CYCLE_POWER_W


def _extends_window(previous, body, captured, reported):
    """Require a valid previous report from the same observer session and sensor.

    The capture must advance and the report must not move backwards. Both gaps
    must stay within the maximum interval for uninterrupted coverage.
    """
    return (
        previous.get("session") == body.get("observer_session")
        and previous.get("power_entity") == body["power_entity"]
        and previous.get("valid")
        and timedelta(0)
        < captured - instant(previous["captured_at"])
        <= timedelta(seconds=MAX_REPORT_GAP_SECONDS)
        and timedelta(0)
        <= reported - instant(previous["reported_at"])
        <= timedelta(seconds=MAX_REPORT_GAP_SECONDS)
    )


def _report_status(body, captured, session):
    """Validate the report clock and latest measurement independently of stored coverage."""
    reported = instant(body["power_reported_at"]) if body.get("power_reported_at") else None
    valid = (
        session is not None
        and reported is not None
        and timedelta(0) <= captured - reported <= timedelta(seconds=MAX_REPORT_GAP_SECONDS)
    )
    valid = _usable_reported_power(body["power_states"]) and valid
    return reported, valid


def _observer_session(body):
    """Accept an absent session or a bounded identity from the reporting integration."""
    session = body.get("observer_session")
    if session is not None and (not isinstance(session, str) or not 1 <= len(session) <= 64):
        raise ValueError("Invalid appliance observer session")
    return session


def _retained_windows(previous, captured):
    """Keep ordered windows whose observed end is within the retention horizon."""
    return [
        window
        for window in previous.get("windows", [])
        if instant(window[1]) >= captured - timedelta(hours=RETENTION_HOURS)
    ]


def _update_valid_windows(windows, previous, body, report_times):
    """Join a continuous report to the last window or establish a fresh boundary."""
    captured, reported = report_times
    if previous and windows and _extends_window(previous, body, captured, reported):
        windows[-1] = [windows[-1][0], max(instant(windows[-1][1]), reported).isoformat()]
    else:
        windows.append([captured.isoformat(), captured.isoformat()])


def advance(previous, body, *, continuous):
    """Extend coverage only within one live observer session and ten-minute report/capture gaps.

    The first capture establishes an observation boundary, never retrospective
    coverage. App restarts, HA reloads and invalid reports start a new period.
    Replayed captures cannot extend coverage or erase a recorded interruption.
    """
    captured = instant(body["end"])
    session = _observer_session(body)
    previous = previous or {}
    if previous.get("captured_at") and captured <= instant(previous["captured_at"]):
        return previous
    windows = _retained_windows(previous, captured)
    reported, valid = _report_status(body, captured, session)
    if valid:
        _update_valid_windows(windows, previous if continuous else None, body, (captured, reported))
    return {
        "power_entity": body["power_entity"],
        "session": session,
        "captured_at": captured.isoformat(),
        "reported_at": reported.isoformat() if reported else None,
        "valid": valid,
        "windows": windows[-168:],
    }


def covers(coverage, start, end):
    """Require one uninterrupted observation period covering the run and its quiet boundaries."""
    return any(
        instant(first) <= start and end <= instant(last)
        for first, last in coverage.get("windows", [])
    )


def covers_cycle(coverage, start, end):
    """Apply the same quiet flanks to raw training selection and archive admission."""
    flank = timedelta(minutes=30)
    return covers(coverage, start - flank, end + flank)
