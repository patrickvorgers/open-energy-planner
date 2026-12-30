"""Nominal phase voltages, physical phase assignments and wiring normalization."""

from .units import WATTS_PER_KW

LEGACY_THREE_PHASE_ABOVE_W = 9_200
DEFAULT_PHASE_VOLTAGE_V = 230
NOMINAL_PHASE_VOLTAGE_V = {"CA": 120, "JP": 100, "MX": 127, "TW": 110, "US": 120}
SINGLE_PHASE_COUNT = 1
THREE_PHASE_COUNT = 3
SUPPORTED_PHASE_COUNTS = (SINGLE_PHASE_COUNT, THREE_PHASE_COUNT)
THREE_PHASE_ASSIGNMENT = "3"
PHASE_L1 = "L1"
PHASES = (PHASE_L1, "L2", "L3")
ASSIGNMENTS = ("", *PHASES, THREE_PHASE_ASSIGNMENT)
PHASE_POWER_ROUNDING_W = 1e-9


def connection_phases(import_limit_w):
    """Infer an old installation's count from its permitted aggregate import in watts."""
    return THREE_PHASE_COUNT if import_limit_w > LEGACY_THREE_PHASE_ABOVE_W else SINGLE_PHASE_COUNT


def nominal_phase_voltage(country):
    """Return nominal line-to-neutral volts for the installation country."""
    return NOMINAL_PHASE_VOLTAGE_V.get(country, DEFAULT_PHASE_VOLTAGE_V)


def normalize_phase(value, *, connection=None):
    """Normalize an optional assignment and enforce single-phase inverter wiring when known."""
    if not isinstance(value, str):
        raise TypeError("Invalid phase assignment")
    phase = value.strip().upper()
    if phase not in ASSIGNMENTS or (
        connection == SINGLE_PHASE_COUNT and phase not in ("", PHASE_L1)
    ):
        raise ValueError("Invalid phase assignment for the grid connection")
    return phase


def effective_charge_phases(capability, assignment, connection):
    """Return the effective phase count and AC assignment for the selected vehicle and point."""
    if (
        type(capability) is not int
        or capability not in SUPPORTED_PHASE_COUNTS
        or assignment not in ASSIGNMENTS[1:]
    ):
        return None, ""
    if connection == SINGLE_PHASE_COUNT:
        return SINGLE_PHASE_COUNT, PHASE_L1
    if assignment == THREE_PHASE_ASSIGNMENT:
        return (
            (THREE_PHASE_COUNT, THREE_PHASE_ASSIGNMENT)
            if capability == THREE_PHASE_COUNT
            else (SINGLE_PHASE_COUNT, PHASE_L1)
        )
    return SINGLE_PHASE_COUNT, assignment


def ev_works_without_phase_room(problem, interval, limit_w):
    """Return requests whose minimum AC draw cannot fit alongside fixed demand."""
    base_w = interval.load_kwh * WATTS_PER_KW / interval.duration_h
    headroom_w = limit_w - base_w / problem.connection_phases
    return tuple(
        work for work in problem.ev_work if _needs_more_phase_room(work, interval.start, headroom_w)
    )


def _needs_more_phase_room(work, start, headroom_w):
    """Check only a requested, physically mapped EV and its minimum executable power."""
    if not work.phase or not work.ready_at <= start < work.deadline or not work.required_kwh:
        return False
    minimum = work.maximum_w if work.control == "on_off" else work.minimum_w
    count = THREE_PHASE_COUNT if work.phase == THREE_PHASE_ASSIGNMENT else SINGLE_PHASE_COUNT
    return minimum / count > max(0, headroom_w) + PHASE_POWER_ROUNDING_W


def phase_share(assignment, phase):
    """Return the fraction of total AC power assigned to this phase."""
    return 1 / len(PHASES) if assignment == THREE_PHASE_ASSIGNMENT else int(assignment == phase)
