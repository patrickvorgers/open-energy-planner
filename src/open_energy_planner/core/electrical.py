"""Nominal phase voltages, physical phase assignments and wiring normalization."""

from .units import WATTS_PER_KW

LEGACY_THREE_PHASE_ABOVE_W = 9_200
DEFAULT_PHASE_VOLTAGE_V = 230
NOMINAL_PHASE_VOLTAGE_V = {"CA": 120, "JP": 100, "MX": 127, "TW": 110, "US": 120}
PHASES = ("L1", "L2", "L3")
ASSIGNMENTS = ("", *PHASES, "3")
BATTERY_PHASE_MARGIN_A = 1


def connection_phases(import_limit_w):
    """Infer an old installation's count from its permitted aggregate import in watts."""
    return 3 if import_limit_w > LEGACY_THREE_PHASE_ABOVE_W else 1


def nominal_phase_voltage(country):
    """Return nominal line-to-neutral volts for the installation country."""
    return NOMINAL_PHASE_VOLTAGE_V.get(country, DEFAULT_PHASE_VOLTAGE_V)


def normalize_phase(value, *, connection=None):
    """Normalize an optional assignment and enforce single-phase inverter wiring when known."""
    if not isinstance(value, str):
        raise TypeError("Invalid phase assignment")
    phase = value.strip().upper()
    if phase not in ASSIGNMENTS or (connection == 1 and phase not in ("", "L1")):
        raise ValueError("Invalid phase assignment for the grid connection")
    return phase


def phase_limit_w(import_limit_w, count, voltage_v, fuse_a):
    """Return the lower of equal aggregate allocation and optional fuse capacity."""
    allocation = import_limit_w / count
    return min(allocation, fuse_a * voltage_v) if fuse_a else allocation


def effective_charge_phases(capability, assignment, connection):
    """Return the effective phase count and AC assignment for the selected vehicle and point."""
    if type(capability) is not int or capability not in (1, 3) or assignment not in ASSIGNMENTS[1:]:
        return None, ""
    if connection == 1:
        return 1, "L1"
    if assignment == "3":
        return (3, "3") if capability == 3 else (1, "L1")
    return 1, assignment


def fixed_ev_phase_unavailable(problem, interval, limit_w):
    """Detect admitted EV work whose minimum AC draw cannot fit alongside fixed demand."""
    base_w = interval.load_kwh * WATTS_PER_KW / interval.duration_h
    headroom_w = limit_w - base_w / problem.connection_phases
    return any(_needs_more_phase_room(work, interval.start, headroom_w) for work in problem.ev_work)


def _needs_more_phase_room(work, start, headroom_w):
    """Check only a requested, physically mapped EV and its minimum executable power."""
    if not work.phase or not work.ready_at <= start < work.deadline or not work.required_kwh:
        return False
    minimum = work.maximum_w if work.control == "on_off" else work.minimum_w
    count = 3 if work.phase == "3" else 1
    return minimum / count > max(0, headroom_w) and minimum > 0


def phase_share(assignment, phase):
    """Return the fraction of total AC power assigned to this phase."""
    return 1 / len(PHASES) if assignment == "3" else int(assignment == phase)
