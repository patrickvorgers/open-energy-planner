"""Describe the frozen evidence that made a planning candidate unusable."""

from datetime import timedelta

from open_energy_planner.installation.forecast_policy import HOUSEHOLD_DEMAND_EXPIRY_SOURCE
from open_energy_planner.notifications.model import NoticeText


class PlanningIntervalElapsed(NoticeText):
    """Identify timing-only expiry independently of the notification wording."""


class ExternalForecastExpired(NoticeText):
    """Distinguish provider deadlines from physical measurement failures."""


def expired_input_notice(snapshot, now):
    """Explain the first expired deadline without reclassifying the rejection."""
    if snapshot.source != "home_assistant":
        return None
    if now < snapshot.measured_at:
        return _future_report_notice()
    age = (now - snapshot.measured_at).total_seconds()
    interval_end = snapshot.first_interval_end
    if (
        age < snapshot.maximum_input_age_s
        or (interval_end - snapshot.measured_at).total_seconds() < snapshot.maximum_input_age_s
    ):
        return PlanningIntervalElapsed(
            "Planning interval elapsed",
            "Recent calculations finished too late for the time slot they started in. "
            "Planning retries automatically using a later interval.",
            "View calculation history",
            "/planning-performance",
            "info",
            expired_at=interval_end,
        )
    deadline = snapshot.measured_at + timedelta(seconds=snapshot.maximum_input_age_s)
    if snapshot.future_valid_until == deadline:
        return future_input_notice(snapshot.future_expiry_source, deadline)
    return _measurement_notice(snapshot, deadline)


def report_expiry_notice(captured_at, now):
    """Explain exhaustion of the rejected report's own capture lifetime."""
    from open_energy_planner.home_assistant.observations import MAX_OBSERVATION_AGE_SECONDS

    if now < captured_at:
        return _future_report_notice()
    deadline = captured_at + timedelta(seconds=MAX_OBSERVATION_AGE_SECONDS)
    return _report_notice(deadline) if now >= deadline else None


def _future_report_notice():
    """Describe a clock discrepancy without claiming a report expired."""
    return NoticeText(
        "Measurement report has a future timestamp",
        "The Home Assistant measurement report is dated after the planning check. "
        "Planning retries automatically. If this keeps happening, check the clocks.",
        "Check installation",
        "/setup",
        "info",
    )


def future_input_notice(source, deadline):
    """Name the forecast or market-price input that supplied the limiting deadline."""
    if source == HOUSEHOLD_DEMAND_EXPIRY_SOURCE:
        return ExternalForecastExpired(
            "Household demand forecast expired",
            "The household consumption forecast used by planning expired before the plan could "
            "be published. Planning retries automatically. If this keeps happening, check the "
            "household forecast in Forecast quality and its latest update in Activity.",
            "View forecast quality",
            "/quality",
            "info",
            expired_at=deadline,
        )
    return ExternalForecastExpired(
        "Forecast or price input expired",
        f"{source or 'The forecast and price data used for this calculation'} expired before "
        "the plan could be published. Planning retries automatically. If this keeps "
        "happening, check the availability of that input.",
        "Check planning inputs",
        "/overview",
        "info",
        expired_at=deadline,
    )


def _measurement_notice(snapshot, deadline):
    """Distinguish a report timeout from the earlier deadline of a required binding."""
    from open_energy_planner.home_assistant.observations import MAX_OBSERVATION_AGE_SECONDS

    report_deadline = snapshot.measured_at + timedelta(seconds=MAX_OBSERVATION_AGE_SECONDS)
    sensors = [
        f"{_measurement_role(binding)} ({binding.entity_id})"
        for binding in snapshot.source_configuration
        if binding.required
        and deadline < report_deadline
        and snapshot.measured_at + timedelta(seconds=binding.maximum_age_s) == deadline
    ]
    if sensors:
        return _required_notice(sensors, deadline)
    return _report_notice(deadline)


def required_measurement_notice(binding, deadline):
    """Name the required binding that caused the refresh to reject the report."""
    return _required_notice([f"{_measurement_role(binding)} ({binding.entity_id})"], deadline)


def _required_notice(sensors, deadline):
    """Explain which capture expired and how to inspect its configured sensors."""
    return NoticeText(
        "Required planning measurement expired",
        f"The captured readings for {', '.join(sensors)} expired before the plan could "
        "be published. Planning retries automatically. If this keeps happening, "
        "check these sensors and their bindings in Installation.",
        "Check installation",
        "/setup",
        "info",
        expired_at=deadline,
    )


def _report_notice(deadline):
    """Keep the Home Assistant report deadline separate from individual readings."""
    return NoticeText(
        "Home Assistant measurement report expired",
        "The measurement report used for this calculation expired before the plan could be "
        "published. Planning retries automatically. If this keeps happening, check the "
        "connection between the Home Assistant integration and OEP.",
        "Check installation",
        "/setup",
        "info",
        expired_at=deadline,
    )


def _measurement_role(binding):
    """Name the role without exposing internal device identifiers."""
    if binding.key.startswith("grid.power"):
        return "Grid power"
    if binding.key.startswith("grid.export_energy"):
        return "Grid export energy"
    if binding.key.startswith("battery."):
        return "Battery state of charge" if binding.quantity == "soc" else "Battery power"
    return "Required measurement"
