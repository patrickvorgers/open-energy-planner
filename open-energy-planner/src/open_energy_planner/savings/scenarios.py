"""Read-only reference chart projections using frozen physics, never another optimizer."""

from copy import deepcopy
from math import isclose, isfinite
from threading import Lock

from .context import appliance_schedule, physical_context
from .forecast import comparison
from .model import ENERGY_TOLERANCE_KWH
from .reference import dispatch


class ScenarioViews:
    """Reuse one detached read-only result after fresh archive validation.

    Exact plan and reference contents own invalidation, including original stocks,
    tariffs, service loads and physics. The app owns this bounded cache. Restart
    discards it. Current valuations are read separately on every request. A lock
    joins simultaneous reads without exposing mutable cached documents.
    """

    def __init__(self):
        """Start empty without retaining another app or database's evidence."""
        self._lock = Lock()
        self._inputs = None
        self._result = None

    def read(self, plan, reference):
        """Return isolated chart data, recalculating when any frozen input changes."""
        inputs = plan, reference
        with self._lock:
            if inputs != self._inputs:
                result = scenarios(plan, reference)
                self._inputs = deepcopy(inputs)
                self._result = result
            return deepcopy(self._result)


def scenario(plan, reference, *, without_battery=False, calculated=False):
    """Expose physical bars only when deterministic replay matches retained reference quantities.

    Old reference documents lack converter flows. Replay their original starting
    stocks and validate every retained grid/stock outcome before presenting them.
    Never overwrite original plans, costs, counters or continuous reference state.
    Only a reference just returned by comparison may set calculated to reuse its
    complete physical flows. Archived references always retain replay validation.
    """
    view, service_flows = _reference_chart_inputs(plan, reference, without_battery)
    view["expected_flows"] = _reference_chart_flows(view, reference, service_flows, calculated)
    _restore_appliance_chart(plan, view)
    reference = _comparison_with_electricity_cost(reference)
    result = {"comparison": reference, "chart": view}
    if reference.get("financial_issue"):
        result["issue"] = reference["financial_issue"]
    return result


def _reference_chart_flows(view, reference, service_flows, calculated):
    """Validate archived replay and project the original physical and service rows."""
    basis = view["input_snapshot"]["problem"]
    physics = physical_context(view)
    stored = {unit.device_id: unit.battery.initial_kwh for unit in physics.batteries}
    physical_flows = []
    for index, (step, recorded) in enumerate(
        zip(physics.intervals, reference["reference"], strict=True)
    ):
        flow = recorded if calculated else dispatch(physics, step, stored)
        _validate_reference_flow(flow, recorded)
        stored = flow["stored"]
        physical_flows.append(
            {
                "grid_import": flow["import_kwh"],
                "grid_export": flow["export_kwh"],
                "batteries": [
                    {"device_id": identity, **values}
                    for identity, values in flow["batteries"].items()
                ],
                "inverters": flow["inverters"],
                "solar": flow["solar"],
                "ev": deepcopy(service_flows[index]["ev"]) if basis.get("ev_work") else [],
                "thermal": deepcopy(service_flows[index]["thermal"])
                if basis.get("thermal_work")
                else [],
            }
        )
    return physical_flows


def _comparison_with_electricity_cost(reference):
    """Detach the comparison and derive the chart's electricity subtotal from finite amounts."""
    reference = deepcopy(reference)
    for costs in (reference.get("reference_costs"), reference.get("ems_costs")):
        if costs is not None:
            amounts = [costs.get(key) for key in ("purchase", "sale", "bonus")]
            costs["electricity_cost"] = (
                amounts[0] - amounts[1] - amounts[2]
                if all(type(value) in (int, float) and isfinite(value) for value in amounts)
                else None
            )
    return reference


def _reference_chart_inputs(plan, reference, without_battery):
    """Detach the physical chart inputs and align them with the reference service schedule."""
    view = {
        "input_snapshot": {
            "problem": deepcopy(plan["input_snapshot"]["problem"]),
            "load_components": deepcopy(plan["input_snapshot"].get("load_components", [])),
            "ev_evidence": deepcopy(plan["input_snapshot"].get("ev_evidence", [])),
            "ev_power_bounds": deepcopy(plan["input_snapshot"].get("ev_power_bounds", [])),
        }
    }
    basis = view["input_snapshot"]["problem"]
    service_flows = reference.get("service_flows", plan.get("expected_flows", ()))
    _align_reference_services(view, reference, service_flows)
    if without_battery:
        basis["batteries"] = []
        basis["terminal_valuations"] = []
    initial = reference["reference_start"]["stored"]
    if initial is not None:
        for unit in basis["batteries"]:
            unit["battery"]["initial_kwh"] = initial[unit["device_id"]]
    return view, service_flows


def _align_reference_services(view, reference, service_flows):
    """Align the chart's physical basis with the original device-service schedule."""
    basis = view["input_snapshot"]["problem"]
    has_electrical_services = basis.get("ev_work") or basis.get("thermal_work")
    if basis.get("appliances") or has_electrical_services:
        basis["intervals"] = deepcopy(reference["intervals"])
        basis.pop("appliances", None)
    if has_electrical_services:
        view["expected_flows"] = deepcopy(service_flows)
        for step, flow in zip(basis["intervals"], service_flows, strict=True):
            step["load_kwh"] -= sum(
                row["ac_kwh"] for key in ("ev", "thermal") for row in flow.get(key, [])
            )


def _validate_reference_flow(flow, recorded):
    """Reject grid or stock outcomes that do not agree with the original quantities."""
    if (
        any(
            not isclose(flow[key], recorded[key], rel_tol=0, abs_tol=ENERGY_TOLERANCE_KWH)
            for key in ("import_kwh", "export_kwh")
        )
        or flow["stored"].keys() != recorded["stored"].keys()
        or any(
            not isclose(
                value, recorded["stored"][identity], rel_tol=0, abs_tol=ENERGY_TOLERANCE_KWH
            )
            for identity, value in flow["stored"].items()
        )
    ):
        raise ValueError("Original reference physics cannot be reproduced. Bars are unavailable")


def _restore_appliance_chart(plan, view):
    """Group immediate appliance usage separately from the remaining household demand."""
    basis = view["input_snapshot"]["problem"]
    if plan["input_snapshot"]["problem"].get("appliances"):
        basis["appliances"] = deepcopy(plan["input_snapshot"]["problem"]["appliances"])
        view["appliance_schedule"] = appliance_schedule(plan, immediate=True)
        for index, interval in enumerate(basis["intervals"]):
            interval["load_kwh"] -= sum(
                row["interval_kwh"][index] for row in view["appliance_schedule"]
            )


def _scenario_outcome(plan, reference, *, without_battery=False):
    """Return one chart and its financial evidence, or its existing isolated failure."""
    try:
        if without_battery:
            reference = comparison(plan, without_battery=True)
        if reference is None:
            raise ValueError("Continuous self-consumption reference is unavailable")
        return scenario(
            plan, reference, without_battery=without_battery, calculated=without_battery
        )
    except (ValueError, KeyError, TypeError, OverflowError) as error:
        return {"issue": str(error)}


def scenarios(plan, self_consumption):
    """Keep independent reference results and compare costs only when both exist."""
    baseline = _scenario_outcome(plan, None, without_battery=True)
    reference = _scenario_outcome(plan, self_consumption)
    baseline_costs = (baseline.get("comparison") or {}).get("reference_costs")
    reference_costs = (reference.get("comparison") or {}).get("reference_costs")
    if baseline_costs is not None and reference_costs is not None:
        reference["expected_savings_vs_without_battery"] = (
            baseline_costs["economic_cost"] - reference_costs["economic_cost"]
        )
    return {"without_battery": baseline, "self_consumption": reference}
