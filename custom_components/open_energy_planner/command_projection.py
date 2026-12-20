"""Apply local device guards and describe the resulting virtual command projection."""

from dataclasses import replace


def _guard_targets(projection, kind, unavailable):
    """Withdraw only the unavailable permissions belonging to one device kind."""
    command = projection.command
    targets = tuple(
        replace(target, power_w=None, buffer_mode=None, buffer_delivery_w=None)
        if target.kind == kind and unavailable(target)
        else target
        for target in command.devices
    )
    return replace(projection, command=replace(command, devices=targets))


def guard_local_commands(coordinator):
    """Apply the heater and EV guards in order before notifying virtual entities."""
    command = coordinator.projection.command
    if not command:
        return
    if any(target.kind == "thermal" for target in command.devices):
        from .thermal import command as thermal_command

        coordinator.projection = _guard_targets(
            coordinator.projection,
            "thermal",
            lambda target: thermal_command(coordinator, target.device_id) is None,
        )
    if any(target.kind == "ev" for target in coordinator.projection.command.devices):
        from .ev import command as ev_command

        points = {point["id"]: point for point in coordinator.ev.get("points", [])}

        def unavailable(target):
            """Require an admitted point and locally current session permission."""
            return (
                target.device_id not in points
                or ev_command(coordinator, points[target.device_id]) is None
            )

        coordinator.projection = _guard_targets(coordinator.projection, "ev", unavailable)


def command_event(coordinator):
    """Describe the completed shared projection without including physical source values."""
    command = coordinator.projection.command
    return {
        "entry_id": coordinator.entry.entry_id,
        "available": command is not None,
        "status": coordinator.projection.status,
        "mode": command.mode if command else None,
        "grid_control_mode": command.grid_control_mode if command else None,
        "devices": {
            target.device_id: {
                "kind": target.kind,
                "power_w": target.power_w,
                "enabled": target.enabled,
                **(
                    {"mode": target.mode, "fallback_power_w": target.fallback_power_w}
                    if target.mode == "follow_solar_surplus"
                    else {}
                ),
                **({"buffer_mode": target.buffer_mode} if target.buffer_mode is not None else {}),
                **(
                    {"buffer_delivery_w": target.buffer_delivery_w}
                    if target.buffer_delivery_w is not None
                    else {}
                ),
            }
            for target in command.devices
        }
        if command
        else {},
        "plan_id": coordinator.schedule.plan.plan_id if coordinator.schedule.plan else None,
    }
