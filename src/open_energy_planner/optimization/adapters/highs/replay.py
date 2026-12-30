"""Replay one frozen command against realized inputs using the existing physical model."""

from dataclasses import replace
from time import perf_counter

import highspy

from open_energy_planner.core.units import WATTS_PER_KW

from ....installation.validation import validate
from ...domain import DEFAULT_REPLAY_TIME_LIMIT_SECONDS
from .installation import InstallationModelFactory
from .recovery import prioritize_reserve, set_time_budget
from .solver import _configure_native

COMMAND_DEVIATION_TOLERANCE_KWH = 1e-8


def dispatch(problem, step, stored, commands):
    """Follow fixed battery targets first, then zero-grid regulation within all physical limits.

    Each call sees exactly one realized interval, never subsequent measurements or
    prices. Reserve recovery has its existing first priority. Targets are clamped
    by the unchanged AC/DC model. Archived directional ceilings bound reserve
    recovery. Infeasible or unproved recourse yields no evidence.
    Monetary settlement is separate. No solver monetary bound is exposed for this
    command-deviation objective.
    """
    physical = replace(
        problem,
        intervals=(replace(step, buy_price=0, sell_price=0),),
        batteries=tuple(
            replace(unit, battery=replace(unit.battery, initial_kwh=stored[unit.device_id]))
            for unit in problem.batteries
        ),
        export_bonuses=(),
        terminal_valuations=(),
    )
    # A previously published command can still be off when realized output is zero.
    model = InstallationModelFactory().build(physical, keep_idle_pv_enabled=False)
    native = model.context.native
    _configure_native(native, physical, DEFAULT_REPLAY_TIME_LIMIT_SECONDS)
    deadline = perf_counter() + DEFAULT_REPLAY_TIME_LIMIT_SECONDS
    deviations, following = _battery_deviations(model.context, physical, commands, step.duration_h)
    _lock_pv_commands(model.context, physical.pv_sources, commands)
    issue = prioritize_reserve(model, physical, deadline)
    if issue == "reserve_recovery_time_limit":
        raise TimeoutError("Replay reserve recovery time limit")
    if issue:
        raise ValueError(issue)

    fixed = sum(deviations, 0 * model.context.binding("grid").variables["import"][0])
    _prove_replay_objective(native, fixed, deadline)
    if following:
        if deviations:
            native.addConstr(fixed <= native.getObjectiveValue() + COMMAND_DEVIATION_TOLERANCE_KWH)
        grid = model.context.binding("grid").variables
        _prove_replay_objective(native, grid["import"][0] + grid["export"][0], deadline)
    plan = model.extract()
    costs = validate(physical, plan)
    return plan.flows[0], costs.wear_cost


def _lock_pv_commands(context, sources, commands):
    """Constrain only controllable sources to their retained on/off command."""
    native = context.native
    for source in sources:
        if source.can_curtail:
            enabled = commands[source.source_id]["enabled"]
            if type(enabled) is not bool:
                raise ValueError("Replay requires an explicit PV command")
            native.addConstr(
                context.binding("pv:" + source.source_id).variables["on"][0] == enabled
            )


def _battery_deviations(context, problem, commands, duration_h):
    """Separate fixed-target deviation from local correction before optimizing either."""
    deviations, following = [], False
    mapped_inverters = _phase_limited_inverters(problem)
    for unit in problem.batteries:
        command = commands[unit.device_id]
        if command["mode"] == "follow_grid_target" and unit.can_follow_grid:
            caps = _limit_replay_following(context, unit.device_id, command, duration_h)
            # Retained one-direction commands keep their original replay semantics.
            if caps and min(caps.values()) > 0 and unit.inverter_id in mapped_inverters:
                _guard_local_replay(context, unit.device_id, problem, caps)
            following = True
        else:
            deviations.append(_fixed_replay_deviation(context, unit.device_id, command, duration_h))
    return deviations, following


def _phase_limited_inverters(problem):
    """Identify inverters whose replay must respect local-only correction."""
    if problem.phase_import_limit_w is None:
        return set()
    return {inverter.inverter_id for inverter in problem.inverters if inverter.phase}


def _fixed_replay_deviation(context, identity, command, duration_h):
    """Measure deviation from the original signed fixed-power target."""
    if command["mode"] != "fixed_power":
        raise ValueError("Replay battery command mode is unsupported")
    target = command["power_w"] * duration_h / WATTS_PER_KW
    variables = context.binding("bat:" + identity).variables
    signed = variables["discharge"][0] - variables["charge"][0]
    native = context.native
    deviation = native.addVariable(lb=0)
    native.addConstr(deviation >= signed - target)
    native.addConstr(deviation >= target - signed)
    return deviation


def _limit_replay_following(context, identity, command, duration_h):
    """Apply archived directional ceilings, including the older surplus fallback shape."""
    if "fallback_power_w" in command:
        caps = {"charge": -command["fallback_power_w"], "discharge": 0}
    elif (dispatch := command.get("dispatch")) is not None:
        caps = {
            direction: dispatch[f"{direction}_limit_w"] for direction in ("charge", "discharge")
        }
    else:
        return None
    variables = context.binding("bat:" + identity).variables
    energy_caps = {
        direction: cap_w * duration_h / WATTS_PER_KW for direction, cap_w in caps.items()
    }
    for direction, cap in energy_caps.items():
        context.native.addConstr(variables[direction][0] <= cap)
    return energy_caps


def _guard_local_replay(context, identity, problem, caps):
    """Prevent local correction from drawing from the grid or transferring between batteries."""
    native = context.native
    variables = context.binding("bat:" + identity).variables
    importing = context.binding("grid").variables["direction"][0]
    native.addConstr(variables["charge"][0] <= caps["charge"] * (1 - importing))
    native.addConstr(variables["discharge"][0] <= caps["discharge"] * importing)
    others = [unit for unit in problem.batteries if unit.device_id != identity]
    if not others:
        return
    hours_per_kw = problem.intervals[0].duration_h / WATTS_PER_KW
    # An idle battery can have a forced direction below reserve.
    for direction, opposite in (("charge", "discharge"), ("discharge", "charge")):
        flowing = native.addBinary()
        native.addConstr(variables[direction][0] <= caps[direction] * flowing)
        for unit in others:
            other = context.binding("bat:" + unit.device_id).variables[opposite][0]
            other_cap = getattr(unit.battery, f"{opposite}_limit_w") * hours_per_kw
            native.addConstr(other <= other_cap * (1 - flowing))


def _prove_replay_objective(native, objective, deadline):
    """Require a proved current-step optimum before accepting any realized flow."""
    remaining = deadline - perf_counter()
    if remaining <= 0:
        raise TimeoutError("Replay time limit")
    native.setObjective(objective)
    set_time_budget(native, remaining)
    native_status = native.run()
    model_status = native.getModelStatus()
    if model_status == highspy.HighsModelStatus.kTimeLimit:
        raise TimeoutError("Replay native time limit")
    if (
        native_status == highspy.HighsStatus.kError
        or model_status != highspy.HighsModelStatus.kOptimal
    ):
        raise ValueError("Replay physical recourse was not proved")
