"""Convert validated battery flows into explicit, bounded execution permissions."""

from math import floor

from .validation import DEFAULT_VALIDATION_TOLERANCE


def fixed_dispatch(power_w, routes, *, grid_connected):
    """Grant exchange only where the validated route uses the grid."""
    charge_w = max(0, -power_w)
    discharge_w = max(0, power_w)
    charge_source = "disabled"
    if charge_w:
        imports = routes.get("charge", {}).get("grid_import", 0)
        charge_source = (
            "grid_allowed"
            if grid_connected and imports > DEFAULT_VALIDATION_TOLERANCE
            else "surplus_only"
        )
    discharge_destination = "disabled"
    if discharge_w:
        exports = routes.get("discharge", {}).get("grid_export", 0)
        discharge_destination = (
            "export_allowed"
            if grid_connected and exports > DEFAULT_VALIDATION_TOLERANCE
            else "self_consumption_only"
        )
    return _dispatch(
        "fixed_power", None, charge_source, discharge_destination, charge_w, discharge_w
    )


def grid_dispatch(battery):
    """Publish the directional ceilings for a battery admitted to local grid following."""
    charge_w = floor(battery.charge_limit_w)
    discharge_w = floor(battery.discharge_limit_w)
    return _dispatch(
        "dynamic_power",
        "follow_grid_target",
        "surplus_only" if charge_w else "disabled",
        "self_consumption_only" if discharge_w else "disabled",
        charge_w,
        discharge_w,
    )


def surplus_dispatch(charge_w):
    """Use only the admitted PV charge cap and leave discharge unavailable."""
    return _dispatch(
        "dynamic_power", "charge_from_surplus", "surplus_only", "disabled", charge_w, 0
    )


def _dispatch(mode, objective, charge_source, destination, charge_w, discharge_w):
    """Keep the plan and execution representations on the same JSON field names."""
    return {
        "mode": mode,
        "objective": objective,
        "charge_source": charge_source,
        "discharge_destination": destination,
        "charge_limit_w": charge_w,
        "discharge_limit_w": discharge_w,
    }


def project_battery_dispatch(step, *, explicit, solar_surplus_following):
    """Keep archived compatibility fields outside the modern executable command."""
    from .surplus_following import project_solar_surplus

    if not explicit:
        project_solar_surplus(step, solar_surplus_following)
    for target in step["devices"].values():
        if target["kind"] == "battery":
            _project_target(target, explicit)
    if explicit and step["grid_control_mode"] == "solar_surplus":
        step["grid_control_mode"] = "inactive"


def _project_target(target, explicit):
    """Remove redundant archive fields and grant no unverified fallback."""
    dispatch = target.pop("dispatch", None)
    if not explicit or dispatch is None:
        return
    fallback = target.pop("fallback_power_w", None)
    if fallback is not None:
        dispatch = surplus_dispatch(-fallback)
    target.update(dispatch)
