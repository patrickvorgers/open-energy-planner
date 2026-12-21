"""Validate the battery permissions carried by a complete executable plan."""

from dataclasses import asdict, dataclass

DISPATCH_FIELDS = frozenset(
    {"objective", "charge_source", "discharge_destination", "charge_limit_w", "discharge_limit_w"}
)
CHARGE_SOURCES = ("disabled", "surplus_only", "grid_allowed")
DISCHARGE_DESTINATIONS = ("disabled", "self_consumption_only", "export_allowed")
OBJECTIVES = ("follow_grid_target", "charge_from_surplus")


@dataclass(frozen=True)
class BatteryDispatch:
    """Keep local permissions and directional DC ceilings immutable together."""

    objective: str | None
    charge_source: str
    discharge_destination: str
    charge_limit_w: int
    discharge_limit_w: int

    @property
    def requires_grid(self):
        """Identify commands that depend on the grid during island-mode admission."""
        return (
            self.charge_source == "grid_allowed"
            or self.discharge_destination == "export_allowed"
            or self.objective == "follow_grid_target"
        )

    def record(self):
        """Return the battery permissions for Home Assistant command events."""
        return asdict(self)


def parse_dispatch(value, maximum_power_w):
    """Reject malformed or internally inconsistent planner permissions."""
    dispatch = BatteryDispatch(**{key: value[key] for key in DISPATCH_FIELDS})
    _validate_direction(
        dispatch.charge_source, dispatch.charge_limit_w, CHARGE_SOURCES, maximum_power_w
    )
    _validate_direction(
        dispatch.discharge_destination,
        dispatch.discharge_limit_w,
        DISCHARGE_DESTINATIONS,
        maximum_power_w,
    )
    if value["mode"] == "fixed_power":
        _validate_fixed(dispatch, value["power_w"])
    elif value["mode"] == "dynamic_power" and value["power_w"] is None:
        _validate_dynamic(dispatch)
    else:
        raise ValueError("Invalid explicit battery mode or target")
    return dispatch


def _validate_direction(permission, limit, permitted, maximum):
    """Require whole watt limits and agreement between permission and availability."""
    if permission not in permitted or type(limit) is not int or not 0 <= limit <= maximum:
        raise ValueError("Invalid battery direction permission or limit")
    if (permission == "disabled") != (limit == 0):
        raise ValueError("Battery permission and direction limit disagree")


def _validate_fixed(dispatch, target):
    """Require a single fixed direction or a genuinely idle command."""
    if dispatch.objective is not None or type(target) is not int:
        raise ValueError("Invalid fixed battery objective or power target")
    if (max(-target, 0), max(target, 0)) != (dispatch.charge_limit_w, dispatch.discharge_limit_w):
        raise ValueError("Fixed power and battery direction limits disagree")


def _validate_dynamic(dispatch):
    """Constrain dynamic following to the two supported local objectives."""
    if dispatch.objective not in OBJECTIVES:
        raise ValueError("Invalid dynamic battery objective")
    if (
        dispatch.charge_source == "grid_allowed"
        or dispatch.discharge_destination == "export_allowed"
    ):
        raise ValueError("Dynamic following cannot grant grid charging or export")
    if dispatch.objective == "charge_from_surplus" and (
        dispatch.charge_source != "surplus_only" or dispatch.discharge_limit_w != 0
    ):
        raise ValueError("Solar surplus following must be charge-only")


def body(target):
    """Publish one atomic battery instruction in its terminal DC boundary."""
    return {
        "mode": target.mode,
        "power_w": target.power_w,
        **target.dispatch.record(),
        "measurement_side": "battery_terminal_dc",
    }
