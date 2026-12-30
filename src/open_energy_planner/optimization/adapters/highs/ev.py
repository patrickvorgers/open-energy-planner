"""Exact EV power windows and early stops. Native expressions never enter the app domain."""

from datetime import timedelta
from itertools import pairwise
from time import perf_counter

import highspy

from open_energy_planner.appliances.ev.model import (
    EV_ENERGY_TOLERANCE_KWH,
    EV_SWITCH_ACTIVITY_W,
    EVFlow,
    delivered_power,
    tail_options,
    windows,
)
from open_energy_planner.core.units import SECONDS_PER_HOUR, WATTS_PER_KW

from .ev_start import offer_ev_start
from .recovery import set_time_budget


def overlap_hours(left, right, start, end):
    """Integrate an explicit active period over a billing segment without averaging its command."""
    return max(0, (min(right, end) - max(left, start)).total_seconds()) / SECONDS_PER_HOUR


def full_power(context, work):
    """Declare a fixed on/off level or continuous AC watts within one physical conversion band."""
    native = context.native
    on = native.addBinary()
    if work.control == "on_off":
        return on, work.maximum_w * on, delivered_power(work.maximum_w, work.delivery_points) * on
    power = native.addVariable(lb=0, ub=work.maximum_w)
    selected, powers, stored = [], [], []
    for (left, delivered_left), (right, delivered_right) in pairwise(work.delivery_points):
        lower, upper = max(work.minimum_w, left), min(work.maximum_w, right)
        if lower > upper:
            continue
        choice = native.addBinary()
        band_power = native.addVariable(lb=0, ub=upper)
        native.addConstr(band_power >= lower * choice)
        native.addConstr(band_power <= upper * choice)
        slope = (delivered_right - delivered_left) / (right - left)
        intercept = delivered_left - slope * left
        selected.append(choice)
        powers.append(band_power)
        stored.append(slope * band_power + intercept * choice)
    native.addConstr(sum(selected) == on)
    native.addConstr(power == sum(powers))
    if work.switch_cost > 0:
        # A zero command must read as off so switching avoidance cannot hide behind an idle selection.
        native.addConstr(power >= EV_SWITCH_ACTIVITY_W * on)
    return on, power, sum(stored)


def _declare_windows(context, work, intervals):
    """Choose a full command or one exact final pulse on the physical command grid."""
    native = context.native
    options = tail_options(work, intervals)
    controls = []
    tail_choices = []
    for window in windows(work, intervals):
        full_on, power, stored_power = full_power(context, work)
        tails = tuple(
            (tail_power, seconds, native.addBinary())
            for tail_power, seconds in options
            if seconds <= window.duration_h * SECONDS_PER_HOUR
        )
        native.addConstr(full_on + sum(choice for _power, _seconds, choice in tails) <= 1)
        tail_choices.extend(choice for _power, _seconds, choice in tails)
        controls.append((window, full_on, power, stored_power, tails))
    if tail_choices:
        native.addConstr(sum(tail_choices) <= 1)
    return controls


def _window_activity(controls):
    """Return each window's binary charging state, whether by a full command or one final pulse."""
    return [
        full_on + sum(choice for _power, _seconds, choice in tails)
        for _window, full_on, _power, _stored, tails in controls
    ]


def switching_penalty(native, controls, switch_cost):
    """Charge a monetary penalty for every on/off transition between adjacent charging windows."""
    if switch_cost <= 0:
        return 0
    transitions = []
    for previous, current in pairwise(_window_activity(controls)):
        start, stop = native.addBinary(), native.addBinary()
        native.addConstr(start >= current - previous)
        native.addConstr(stop >= previous - current)
        transitions.append(start + stop)
    return switch_cost * sum(transitions)


def _interval_ports(step, work, controls):
    """Project an already refined billing segment onto energy and command expressions."""
    end = step.start + timedelta(hours=step.duration_h)
    ac, stored, command, active_controls = [], [], [], []
    for window, full_on, power, stored_power, tails in controls:
        hours = overlap_hours(step.start, end, window.start, window.end)
        if hours == 0:
            continue
        if abs(hours - step.duration_h) > EV_ENERGY_TOLERANCE_KWH:
            raise ValueError("EV active window is not exactly refined")
        ac.append(power * hours / WATTS_PER_KW)
        stored.append(stored_power * hours / WATTS_PER_KW)
        command.append(power)
        active_controls.append(full_on)
        for tail_power, seconds, choice in tails:
            active = overlap_hours(
                step.start, end, window.start, window.start + timedelta(seconds=seconds)
            )
            if active and abs(active - step.duration_h) > EV_ENERGY_TOLERANCE_KWH:
                raise ValueError("EV stop is not exactly refined")
            ac.append(tail_power * active / WATTS_PER_KW * choice)
            stored.append(
                delivered_power(tail_power, work.delivery_points) * active / WATTS_PER_KW * choice
            )
            if active:
                command.append(tail_power * choice)
                active_controls.append(choice)
    return sum(ac), sum(stored), sum(command), sum(active_controls)


def declare(context, problem):
    """Own each session's full-window controls plus at most one explicitly timed final pulse."""
    native = context.native
    for work in problem.ev_work:
        binding = context.register("ev:" + work.session_id)
        if work.required_kwh <= EV_ENERGY_TOLERANCE_KWH:
            binding.ports.update(
                ac=(0,) * len(problem.intervals),
                stored=(0,) * len(problem.intervals),
                power=(0,) * len(problem.intervals),
                on=(0,) * len(problem.intervals),
                switch_penalty=0,
            )
            continue
        controls = _declare_windows(context, work, problem.intervals)
        binding.ports["controls"] = tuple(controls)
        binding.ports["switch_penalty"] = switching_penalty(native, controls, work.switch_cost)
        ac_rows, stored_rows, power_rows, on_rows = [], [], [], []
        for step in problem.intervals:
            ac, stored, power, on = _interval_ports(step, work, controls)
            ac_rows.append(ac)
            stored_rows.append(stored)
            power_rows.append(power)
            on_rows.append(on)
        binding.ports.update(
            ac=tuple(ac_rows), stored=tuple(stored_rows), power=tuple(power_rows), on=tuple(on_rows)
        )
        if controls:
            native.addConstr(sum(stored_rows) <= work.required_kwh)


def energy(context, problem, interval_index):
    """Join each connected vehicle's AC consumption to the common bus exactly once."""
    return sum(
        context.binding("ev:" + work.session_id).ports["ac"][interval_index]
        for work in problem.ev_work
    )


def switch_penalty(context, problem):
    """Sum each session's configured on/off switching penalty exactly once."""
    return sum(
        context.binding("ev:" + work.session_id).ports["switch_penalty"] for work in problem.ev_work
    )


def extract(context, problem, interval_index, values):
    """Detach selected controls. Round binary off choices to zero, including their numerical leakage."""

    def value(expression):
        """Avoid asking the native evaluator to resolve a constant empty/off expression."""
        return (
            float(expression)
            if isinstance(expression, (int, float))
            else float(expression.evaluate(values))
        )

    flows = []
    for work in problem.ev_work:
        ports = context.binding("ev:" + work.session_id).ports
        if value(ports["on"][interval_index]) > 0.5:
            flows.append(
                EVFlow(
                    work.session_id,
                    value(ports["ac"][interval_index]),
                    value(ports["stored"][interval_index]),
                    value(ports["power"][interval_index]),
                )
            )
        else:
            flows.append(EVFlow(work.session_id, 0.0, 0.0, 0.0))
    return tuple(flows)


def _lock_ev_priority(
    native, expression, maximum_service, deadline, *, retain=None, candidate=None
):
    """Lock proved useful charge for one departure group and preserve its incumbent."""
    remaining = deadline - perf_counter()
    if remaining <= 0:
        return "ev_service_time_limit"
    native.setObjective(-expression)
    if (
        native.setOptionValue("objective_target", -maximum_service + EV_ENERGY_TOLERANCE_KWH)
        != highspy.HighsStatus.kOk
    ):
        raise ValueError("EV service objective target was rejected")
    set_time_budget(native, remaining)
    _offer_ev_candidate(native, candidate)
    if native.run() == highspy.HighsStatus.kError:
        return "ev_service_error"
    solution = native.getSolution()
    complete = _useful_charge_maximum_proven(native, solution, maximum_service)
    status = native.getModelStatus()
    if status != highspy.HighsModelStatus.kOptimal and not complete:
        return (
            "ev_service_time_limit"
            if status == highspy.HighsModelStatus.kTimeLimit
            else "ev_service_unproven"
        )
    _lock_proved_ev_priority(native, expression, solution, retain)
    return None


def _lock_proved_ev_priority(native, expression, solution, retain):
    """Constrain the proved charge and reseed the incumbent after adding the lock."""
    columns = list(solution.col_value)
    if retain is not None:
        retain(columns if _feasible_ev_solution(native, solution) else None)
    native.addConstr(expression >= -native.getObjectiveValue() - EV_ENERGY_TOLERANCE_KWH)
    if _set_ev_seed(native, columns) != highspy.HighsStatus.kOk:
        raise ValueError("EV priority incumbent was rejected")


def _set_ev_seed(native, columns):
    """Submit the complete native column vector as a starting point."""
    seed = highspy.HighsSolution()
    seed.col_value, seed.value_valid = columns, True
    return native.setSolution(seed)


def _offer_ev_candidate(native, candidate):
    """Discard a rejected start before attempting the ordinary EV proof."""
    if candidate is not None and _set_ev_seed(native, candidate) != highspy.HighsStatus.kOk:
        native.clearSolver()


def _useful_charge_maximum_proven(native, solution, maximum_service):
    """Recognize a feasible incumbent that reaches the independent departure target."""
    return (
        _feasible_ev_solution(native, solution)
        and -native.getObjectiveValue() >= maximum_service - EV_ENERGY_TOLERANCE_KWH
    )


def _feasible_ev_solution(native, solution):
    """Require native primal feasibility before treating the stored values as a witness."""
    return (
        solution.value_valid
        and native.getInfo().primal_solution_status
        == highspy.SolutionStatus.kSolutionStatusFeasible
    )


def _departure_priorities(context, ev_work):
    """Yield the useful energy objective and target for each active departure group."""
    for departure in sorted({work.deadline for work in ev_work}):
        matching = tuple(work for work in ev_work if work.deadline == departure)
        expression = sum(
            sum(context.binding("ev:" + work.session_id).ports["stored"]) for work in matching
        )
        if not isinstance(expression, (int, float)):
            yield expression, sum(work.required_kwh for work in matching)


def prioritize_service(model, problem, deadline, *, retain=None):
    """Prove maximum useful charge by earliest departure before consumption/money optimization.

    Existing stationary reserve recovery and admitted appliance service retain
    their priority. Equal-departure vehicles maximize total useful battery kWh.
    All stages share the same solver deadline and preserve the financial objective.
    """
    if not problem.ev_work:
        return None
    native = model.context.native
    objective, sense = native.getObjective()
    option_status, previous_target = native.getOptionValue("objective_target")
    if option_status != highspy.HighsStatus.kOk:
        raise ValueError("EV service objective target is unavailable")
    try:
        for expression, maximum_service in _departure_priorities(model.context, problem.ev_work):
            candidate = offer_ev_start(
                model.context, problem, (expression, maximum_service), deadline
            )
            seed_options = {"candidate": candidate} if candidate is not None else {}
            issue = _lock_ev_priority(
                native, expression, maximum_service, deadline, retain=retain, **seed_options
            )
            if issue is not None:
                return issue
    finally:
        native.setOptionValue("objective_target", previous_target)
        native.setObjective(objective, sense)
    return None
