"""Explain rejected sensor evidence without exposing arbitrary provider diagnostics."""

from datetime import timedelta

from open_energy_planner.notifications.model import NoticeText

from .observations import MAX_OBSERVATION_AGE_SECONDS, capture_deadline, required_for_grid_mode

MEASUREMENT_CAUSES = {
    "island_mode_unconfirmed",
    "required_measurement_unavailable",
    "required_measurement_expired",
    "report_expired",
    "waiting_for_measurements",
}
INSTALLATION_REPORT_GRACE = timedelta(seconds=30)

_SOURCE_PROBLEMS = {
    "missing_entity": "The configured sensor does not exist in Home Assistant.",
    "unavailable": "Home Assistant reports unknown or unavailable instead of a usable value.",
    "unsupported_unit": "The sensor unit is not supported for its configured measurement role.",
    "incompatible_device_class": "The sensor device class conflicts with its configured measurement role. Check the entity in Home Assistant Developer tools > States and correct its integration or template configuration.",
    "invalid_number": "The sensor value is not a finite number.",
    "invalid_attributes": "The sensor attributes cannot be read.",
    "invalid_timestamp": "The sensor timestamp is missing or invalid.",
    "future_measurement": "The sensor timestamp is in the future. Check the source clock.",
    "invalid_soc": "The state of charge is outside 0 to 100 percent.",
    "negative_energy": "The cumulative energy counter is negative.",
    "stale_measurement": "The integration rejected an old sensor timestamp instead of supplying its current HA value. Update the app and integration from the same bundle.",
}


def explain_measurement_problem(
    reason, configuration, report, now, names=None, *, island_mode=False
):
    """Identify one affected required source from accepted current evidence, without changing admission.

    HA timestamps alone never establish communication failure. Sensor provenance
    remains distinct from the integration's current capture deadline.
    Unknown issue codes get safe wording rather than echoing untrusted details.
    Optional names are current validated catalogue labels. They supplement exact
    sensor IDs and never participate in measurement admission.
    """
    if reason not in MEASUREMENT_CAUSES:
        return None
    if reason == "island_mode_unconfirmed":
        return _unconfirmed_island_notice(configuration, names)
    if report is None or reason == "report_expired":
        return NoticeText(
            "Waiting for Home Assistant measurements",
            "The Open Energy Planner integration has not supplied a current measurement report. "
            f"Reports must be less than {MAX_OBSERVATION_AGE_SECONDS // 60} minutes old. "
            "Check that the Open Energy Planner integration is loaded and connected. "
            "This concerns communication between Home Assistant and this app, not the age "
            "of an unchanged sensor value. Planning retries automatically.",
            "Check installation",
            "/setup",
        )
    if configuration is None or report.config_revision != configuration.revision:
        return None
    affected = _first_required_problem(configuration, report, now, island_mode)
    if affected is None:
        return None
    spec, problem = affected
    return _required_measurement_notice(spec, problem, names)


def _required_measurement_notice(spec, problem, names):
    """Render the identified sensor using the accepted optional display label."""
    identity = _source_identity(spec.entity_id, names)
    return NoticeText(
        "Required measurement is unavailable",
        f"{identity}: {problem}\n\n"
        "Check this sensor in Home Assistant and its selection in Installation settings. "
        "Planning retries automatically when usable readings arrive.",
        "Check installation",
        "/setup",
    )


def _unconfirmed_island_notice(configuration, names):
    """Identify the optional binary source even before Home Assistant sends a report."""
    spec = (
        next((bound for bound in configuration.bindings if bound.key == "grid.island_mode"), None)
        if configuration
        else None
    )
    if spec is None:
        return None
    identity = _source_identity(spec.entity_id, names)
    return NoticeText(
        "Waiting for the island mode sensor",
        f"{identity} has not reported on or off. Commands remain paused until "
        "Home Assistant confirms the grid mode.",
        "Check installation",
        "/setup",
    )


def _source_identity(entity_id, names):
    """Combine the current catalogue label with its canonical sensor ID."""
    name = (names or {}).get(entity_id)
    return f"{name} ({entity_id})" if name and name != entity_id else entity_id


def _first_required_problem(configuration, report, now, island_mode):
    """Return the first configured required source without current usable evidence."""
    issues = {issue.key: issue.reason for issue in report.issues}
    readings = {reading.key: reading for reading in report.readings}
    for spec in configuration.bindings:
        if not required_for_grid_mode(spec, island_mode):
            continue
        reading = readings.get(spec.key)
        problem = None
        if spec.key in issues:
            problem = _SOURCE_PROBLEMS.get(
                issues[spec.key], "The integration could not supply a usable sensor value."
            )
        elif reading is None:
            problem = "The integration report contains no reading for this configured sensor."
        elif now >= capture_deadline(spec, report):
            problem = "The integration capture has expired. Waiting for a new report."
        if problem:
            return spec, problem
    return None


def explain_live_problem(live, reason, catalogue):
    """Explain accepted live evidence using current labels without owning input admission."""
    from .names import source_names

    if live is None:
        return None
    if reason == "waiting_for_measurements" and live.report is None and live.installation_saved_at:
        return _installation_report_notice(live.clock() - live.installation_saved_at)
    grid_mode = live.grid_mode_status() or {}
    return explain_measurement_problem(
        reason,
        live.configuration,
        live.report,
        live.clock(),
        source_names(catalogue),
        island_mode=grid_mode.get("confirmed") is True,
    )


def _installation_report_notice(elapsed):
    """Escalate a post-save wait only when the expected report takes longer than usual."""
    if elapsed < INSTALLATION_REPORT_GRACE:
        return NoticeText(
            "Installation saved. Updating measurements",
            "OEP is waiting for Home Assistant to send measurements for your saved installation. "
            "Planning continues automatically when the inputs are ready. You can continue using OEP.",
            None,
            None,
            "info",
        )
    return NoticeText(
        "Home Assistant has not confirmed the updated measurements",
        "Your installation settings are saved, but OEP has not received a measurement report "
        "for those settings. Run the Home Assistant connection check. Planning retries automatically.",
        "Check Home Assistant connection",
        "/setup#connection-check",
    )
