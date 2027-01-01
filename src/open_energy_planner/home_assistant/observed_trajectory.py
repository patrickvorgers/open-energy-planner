"""Compare live measurements with the already-published planning trajectory."""

from datetime import timedelta

from open_energy_planner.core.units import FULL_SOC_PERCENT, SECONDS_PER_HOUR, WATTS_PER_KW

GRID_DEVIATION_W = 1000
BATTERY_DEVIATION_FRACTION = 0.05
THERMAL_DEVIATION_C = 2


def trajectory_deviates(published, observed, report, now, *, startup_allowance=0):
    """Advance the published device states to the active interval before comparing measurements."""
    original, document = published
    trajectory = _Trajectory(original.problem, observed.problem)
    for interval, flow in zip(original.problem.intervals, document["expected_flows"], strict=True):
        end = interval.start + timedelta(hours=interval.duration_h)
        battery_ends = {row["device_id"]: row["end_kwh"] for row in flow["batteries"]}
        if interval.start <= now < end:
            fraction = (now - interval.start).total_seconds() / (
                interval.duration_h * SECONDS_PER_HOUR
            )
            return trajectory.deviates(flow, battery_ends, fraction) or _grid_deviated(
                report.readings, flow, interval.duration_h, startup_allowance
            )
        trajectory.advance(flow, battery_ends)
    return False


class _Trajectory:
    """Retain the observed stocks and walk the earlier published interval endpoints."""

    def __init__(self, planned, observed):
        """Bind each measured and planned storage device to its own identity."""
        self.batteries = {item.device_id: item.battery for item in observed.batteries}
        self.battery_before = {
            item.device_id: item.battery.initial_kwh for item in planned.batteries
        }
        self.vehicles = {work.session_id: work for work in observed.ev_work}
        self.vehicle_before = {
            work.session_id: work.initial_soc * work.capacity_kwh / FULL_SOC_PERCENT
            for work in planned.ev_work
        }
        self.thermal = {work.device_id: work for work in observed.thermal_work}
        self.thermal_before = {work.device_id: work.initial_c for work in planned.thermal_work}

    def deviates(self, flow, battery_ends, fraction):
        """Check storage observations in the same battery, EV, thermal order."""
        return (
            _battery_stock_deviated(self.batteries, self.battery_before, battery_ends, fraction)
            or _ev_stock_deviated(self.vehicles, self.vehicle_before, flow.get("ev", ()), fraction)
            or _thermal_stock_deviated(
                self.thermal, self.thermal_before, flow.get("thermal", ()), fraction
            )
        )

    def advance(self, flow, battery_ends):
        """Apply one completed published interval before testing a later clock interval."""
        self.battery_before = battery_ends
        for row in flow.get("ev", ()):
            self.vehicle_before[row["session_id"]] += row["stored_kwh"]
        for row in flow.get("thermal", ()):
            self.thermal_before[row["device_id"]] = row["end_c"]


def _battery_stock_deviated(batteries, before, ends, fraction):
    """Compare each battery with its interpolated, published energy in kWh."""
    for key, battery in batteries.items():
        if key not in before or key not in ends:
            return True
        expected = before[key] + fraction * (ends[key] - before[key])
        if abs(battery.initial_kwh - expected) >= BATTERY_DEVIATION_FRACTION * battery.capacity_kwh:
            return True
    return False


def _ev_stock_deviated(vehicles, vehicle_before, flows, fraction):
    """Compare each observed EV session with the published energy added so far."""
    for row in flows:
        identity = row["session_id"]
        vehicle = vehicles.get(identity)
        if vehicle is not None:
            expected = vehicle_before[identity] + fraction * row["stored_kwh"]
            actual = vehicle.initial_soc * vehicle.capacity_kwh / FULL_SOC_PERCENT
            if abs(actual - expected) >= BATTERY_DEVIATION_FRACTION * vehicle.capacity_kwh:
                return True
    return False


def _thermal_stock_deviated(thermal, thermal_before, flows, fraction):
    """Compare observed temperatures with the published trajectory in degrees Celsius."""
    for row in flows:
        identity = row["device_id"]
        if identity in thermal and identity in thermal_before:
            expected = thermal_before[identity] + fraction * (
                row["end_c"] - thermal_before[identity]
            )
            if abs(thermal[identity].initial_c - expected) >= THERMAL_DEVIATION_C:
                return True
    return False


def _grid_deviated(readings, flow, duration_h, startup_allowance):
    """Compare signed grid W with the published interval's mean power."""
    grid_readings = [
        reading_item.value
        for reading_item in readings
        if reading_item.key == "grid.power" or reading_item.key.startswith("grid.power.")
    ]
    imported = flow.get("grid_import", flow.get("grid_to_load", 0) + flow.get("grid_to_battery", 0))
    exported = flow.get("grid_export", flow.get("pv_to_grid", 0) + flow.get("battery_to_grid", 0))
    expected_w = (imported - exported) / duration_h * WATTS_PER_KW
    difference = sum(grid_readings) - expected_w
    return bool(grid_readings) and (
        difference >= GRID_DEVIATION_W or difference <= -GRID_DEVIATION_W - startup_allowance
    )
