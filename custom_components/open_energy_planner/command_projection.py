"""Apply local device guards and describe the resulting virtual command projection."""

from dataclasses import replace

from .battery_dispatch import body as battery_dispatch_body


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
    plan = coordinator.schedule.plan
    event = {
        "entry_id": coordinator.entry.entry_id,
        "available": command is not None,
        "status": coordinator.projection.status,
        "mode": None,
        "grid_control_mode": None,
        "devices": {},
        "plan_id": plan.plan_id if plan else None,
    }
    if command is not None:
        event.update(
            mode=command.automation_mode,
            grid_control_mode=command.automation_grid_mode,
            devices={target.device_id: _device_event(target) for target in command.devices},
        )
        if command.solar_surplus:
            event["solar_surplus"] = True
    return event


def _device_event(target):
    """Include optional capability evidence only for the affected device."""
    event = {
        "kind": target.kind,
        "power_w": target.automation_power_w,
        "enabled": target.enabled,
    }
    if target.solar_surplus:
        event["solar_surplus"] = True
    if target.dispatch is not None:
        event.update(battery_dispatch_body(target))
    if target.buffer_mode is not None:
        event["buffer_mode"] = target.buffer_mode
    if target.buffer_delivery_w is not None:
        event["buffer_delivery_w"] = target.buffer_delivery_w
    return event
