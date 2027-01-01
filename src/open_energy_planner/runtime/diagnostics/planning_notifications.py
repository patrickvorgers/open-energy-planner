"""Explain planning availability and project only confirmed coordinator lifecycle evidence."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from open_energy_planner.appliances.cycles.notifications import (
    APPLIANCE_FORECAST_BOUNDARY_UNAVAILABLE,
    APPLIANCE_FORECAST_NOTICE,
)
from open_energy_planner.appliances.ev.fallback import EV_CONTROL_DEFERRED, EV_FALLBACK_REASONS
from open_energy_planner.notifications.model import Lifecycle, NoticeText, Notification

from .input_expiry import ExternalForecastExpired, PlanningIntervalElapsed

INTERVAL_NOTICE_ATTEMPTS = 2
EXTERNAL_RETRY_NOTICE_DELAY = timedelta(minutes=10)

_EV_STOP_EXPLANATIONS = {
    "ev_service_time_limit": "The EV charging calculation reached its time limit.",
    "ev_service_unproven": "The solver could not verify the EV charging schedule.",
}


class PlanningTask(StrEnum):
    """Name the task categories whose snapshots can invalidate publication."""

    APPLIANCE = "appliance scheduling"
    EV = "EV charging"
    HEATING = "heating"


@dataclass(frozen=True)
class PlanningTaskChange:
    """Name one changed task category and its configured device identities when known."""

    task: PlanningTask
    devices: tuple[str, ...] = ()


_TASK_CHANGE_RETRY = "The result was discarded and will be recalculated automatically."


def _task_change_fragment(change):
    """Format one changed category with its concrete configured devices when known."""
    if not change.devices:
        return str(change.task)
    return f"{change.task} ({', '.join(change.devices)})"


def changed_planning_tasks_notice(changes: tuple[PlanningTaskChange, ...]) -> NoticeText:
    """Explain changed scheduling inputs and the configured devices that invalidated publication."""
    generic = _PLANNING_NOTICES["planning_work_changed"]
    if not changes:
        return generic
    fragments = [_task_change_fragment(change) for change in changes]
    affected = (
        fragments[0] if len(fragments) == 1 else f"{', '.join(fragments[:-1])} and {fragments[-1]}"
    )
    return replace(
        generic,
        message=(
            f"Inputs for {affected} changed before the new energy plan was ready. "
            + _TASK_CHANGE_RETRY
        ),
    )


@dataclass(frozen=True)
class PlanningStatus:
    """Share coordinator evidence without exposing its worker, solver or mutation methods.

    Only the coordinator's successful publication sets ``ready``. A recovering
    calculation retains ``blocked_since`` and ``block_reason`` until that point.
    The start is aware and process-local. An uninitialized status is unknown,
    rather than proof that a previous problem has resolved after a restart.
    """

    status: str
    reason: str | None
    blocked_since: datetime | None
    block_reason: str | None = None
    has_published: bool = False
    block_text: NoticeText | None = None
    ev_fallback_active: bool = False
    ev_fallback_reason: str | None = None
    interval_misses: int = 0
    has_active_plan: bool = False

    @property
    def unknown(self):
        """Withhold recovery confirmation until there is a usable result or a known cause."""
        if self.status == "calculating" and self.has_published and self.blocked_since is None:
            return False
        return self.status not in {"ready", "calculating", "not_ready", "failed"} or (
            self.status != "ready" and self.reason is None and self.block_reason is None
        )

    @property
    def cause(self):
        """Keep the original cause key during recovery, independently of current wording."""
        return self.block_reason if self.status == "calculating" else self.reason


def planning_notice(state: PlanningStatus, text: NoticeText) -> Notification:
    """Keep a diagnosed planning cause active until publication, including recovery calculation."""
    recovering = state.status == "calculating"
    content = _planning_notice_content(state, text, recovering)
    return Notification(
        f"planning:{state.cause}",
        "planning_resuming" if recovering else state.cause,
        content,
        state=Lifecycle.RECOVERING if recovering else Lifecycle.ACTIVE,
        blocks=("planning",),
        since=state.blocked_since,
    )


def _planning_notice_content(state, text, recovering):
    """Describe automatic retries independently of ongoing input blockers."""
    if isinstance(text, PlanningIntervalElapsed):
        return text
    if not recovering and state.cause == "planning_work_changed":
        return text
    return (
        NoticeText(
            "Calculating a new energy plan",
            (
                ""
                if state.cause in {"worker_timeout", "reserve_recovery_time_limit"}
                else "The inputs are usable again. "
            )
            + "A new energy plan is being calculated and checked. "
            "This can take a few minutes. Planning has not yet completed successfully.",
            "View planning status" if text.action_path else None,
            text.action_path,
            "info",
        )
        if recovering
        else replace(
            text,
            message=text.message
            + "\n\nNo new energy plan can be published while this condition remains.",
        )
    )


def planning_notifications(state: PlanningStatus, explain, *, now=None):
    """Project coordinator evidence with module advice as a fallback to authoritative domain notices."""
    if state.ev_fallback_active:
        explanation = _EV_STOP_EXPLANATIONS.get(
            state.ev_fallback_reason, "A verified EV charging schedule was unavailable."
        )
        return (
            Notification(
                "planning:ev_control_deferred",
                EV_CONTROL_DEFERRED,
                NoticeText(
                    "Energy plan active without EV charging control",
                    f"{explanation} The current plan includes expected charging consumption "
                    "but sends no new charging commands. Charging optimization retries "
                    "at the next planning round.",
                    "View EV charging",
                    "/ev",
                    "info",
                ),
            ),
        )
    if state.unknown:
        return None
    if state.status == "ready" or not state.cause:
        return ()
    text = _notice_explanation(state, explain)
    return () if _retry_without_notice(state, text, now) else (planning_notice(state, text),)


def _retry_without_notice(state, text, now):
    """Suppress only timing failures with an eligible automatic recovery path."""
    if isinstance(text, PlanningIntervalElapsed):
        return state.interval_misses < INTERVAL_NOTICE_ATTEMPTS or state.has_active_plan
    if not isinstance(text, ExternalForecastExpired) or not state.has_active_plan:
        return False
    if state.blocked_since is None:
        return False
    return (now or datetime.now(UTC)) < state.blocked_since + EXTERNAL_RETRY_NOTICE_DELAY


def _notice_explanation(state, explain):
    """Prefer captured publication evidence to a later generic refresh explanation."""
    captured = state.block_text
    if captured is not None and (
        captured.expired_at is not None or state.cause == "planning_work_changed"
    ):
        return captured
    return explain(state.cause) or captured or explain_planning_problem(state.cause)


_PLANNING_NOTICES = {
    APPLIANCE_FORECAST_BOUNDARY_UNAVAILABLE: APPLIANCE_FORECAST_NOTICE,
    **{
        reason: NoticeText(
            "Waiting for a new energy plan",
            f"{_EV_STOP_EXPLANATIONS[reason]} No verified fallback plan was available. "
            "The next planning round retries automatically.",
            "View planning",
            "/overview",
            "info",
        )
        for reason in EV_FALLBACK_REASONS
    },
    "configuration_changed": NoticeText(
        "Waiting for inputs for the updated settings",
        "The installation configuration or planning strategy changed during calculation. "
        "Planning retries automatically with the current configuration.",
        "View planning",
        "/overview",
        "info",
    ),
    "report_configuration_mismatch": NoticeText(
        "Waiting for a matching measurement report",
        "The latest measurement report refers to a different installation configuration. "
        "Planning retries automatically when a matching report arrives.",
        "View planning",
        "/overview",
        "info",
    ),
    "planning_work_changed": NoticeText(
        "Waiting for an updated energy plan",
        "Inputs for scheduling your devices changed before the new energy plan was ready. "
        + _TASK_CHANGE_RETRY,
        "View planning",
        "/overview",
        "info",
    ),
    "inputs_unavailable": NoticeText(
        "Waiting for current planning inputs",
        "The current planning inputs are not available for the final publication check.\n\n"
        "OEP automatically rechecks incoming data and can retry once usable inputs are available. "
        "If this persists, check the integration connection and the source warnings in Planning.",
        "View planning",
        "/overview",
        "info",
    ),
    "battery_dispatch_unavailable": NoticeText(
        "Waiting to recheck battery limits",
        "The latest battery measurements no longer allow the remaining charging or discharging "
        "within its energy limits. Battery charge can change while a calculation runs.\n\n"
        "OEP retries automatically with current "
        "measurements at a later planning round. This is usually temporary. "
        "If it keeps recurring, check the battery state and configured limits.",
        "View planning",
        "/overview",
        "info",
    ),
    "ev_capacity_unavailable": NoticeText(
        "Waiting to recheck vehicle charging capacity",
        "The vehicle's latest charge level leaves too little room for the remaining charging "
        "commands before they expire. The calculated plan was not published.\n\nOEP retries "
        "automatically with current measurements at a later planning round. "
        "If this persists, check the vehicle's charge level and charging request in EV charging.",
        "Check EV charging",
        "/ev",
        "info",
    ),
    "ev_session_unavailable": NoticeText(
        "Vehicle charging session changed",
        "A charging session used by the calculation is no longer available. "
        "The vehicle may have disconnected or its charging request may have changed.\n\n"
        "OEP rechecks sessions automatically and can plan again when the required session "
        "inputs are usable. If this was unexpected, check the vehicle connection and request in EV charging.",
        "Check EV charging",
        "/ev",
    ),
    "thermal_dispatch_window_elapsed": NoticeText(
        "Heating start passed during calculation",
        "A scheduled heating start passed while the plan was being calculated. "
        "The result was not published.\n\nOEP retries automatically with a current schedule "
        "at a later planning round. This is usually temporary. "
        "If it keeps recurring, check the heating deadlines and calculation duration.",
        "View planning",
        "/overview",
        "info",
    ),
    "candidate_input_mismatch": NoticeText(
        "Calculated plan could not be matched to its inputs",
        "The calculated result could not be matched to the data for this planning round, "
        "so it was not published. This is an internal consistency check, not evidence "
        "of a missing sensor. Check Activity and the app log if it recurs.",
        "View activity",
        "/activity",
    ),
    "battery_calibration_changed": NoticeText(
        "Updating the battery calibration plan",
        "Battery calibration progressed. A replacement plan is being calculated and checked "
        "before normal battery commands can resume.",
        "View planning",
        "/overview",
        "info",
    ),
    "battery_calibration_time_limit": NoticeText(
        "Battery calibration timing was not proved in time",
        "The calculation reached its time limit before confirming a calibration schedule. "
        "Calibration scheduling will be retried in the next planning round.",
        "View planning performance",
        "/planning-performance",
    ),
    "battery_calibration_unreadable": NoticeText(
        "Battery calibration progress is unavailable",
        "The retained calibration progress for the configured batteries is missing or unreadable. "
        "Planning cannot assume a completed calibration. Check the active database, "
        "or disable periodic calibration in Installation > Batteries and save before enabling it again. "
        "This explicitly starts a new calibration schedule.",
        "Check battery calibration",
        "/setup",
    ),
    "waiting_for_energy_configuration": NoticeText(
        "Waiting for Home Assistant Energy configuration",
        "The Open Energy Planner integration has not supplied the Home Assistant Energy dashboard configuration. "
        "Check that the integration is loaded and connected, then refresh Home Assistant data "
        "in Installation settings. Planning retries automatically.",
        "Check installation",
        "/setup",
        "info",
    ),
    "energy_configuration_changed": NoticeText(
        "Home Assistant Energy configuration needs synchronization",
        "The saved installation no longer matches the Home Assistant Energy dashboard, "
        "or required installation settings are incomplete. Refresh Home Assistant data and "
        "review the discovered devices in Installation settings. Home Assistant Energy "
        "remains the source of truth for sensor membership.",
        "Review installation",
        "/setup",
    ),
    **dict.fromkeys(
        ("demand_forecast_pending", "demand_forecast_expired"),
        NoticeText(
            "Household consumption forecast is unavailable",
            "The household consumption forecast has not arrived or no longer covers the current "
            "planning period. Review its source and model status in Forecast quality. "
            "Planning retries automatically when an updated forecast is available.",
            "Review household forecast",
            "/quality",
        ),
    ),
    "solar_configuration_required": NoticeText(
        "Solar installation settings are incomplete",
        "Solar producers are configured in Home Assistant Energy, but their installation "
        "settings are incomplete. Review the discovered solar sources and inverter limits "
        "in Installation settings.",
        "Review solar installation",
        "/setup",
    ),
    "home_assistant_tariffs_unavailable": NoticeText(
        "Home Assistant script rates are unavailable",
        "The selected script did not supply usable current rates. Test the script in Contract settings.",
        "Check tariff source",
        "/contract",
    ),
    "market_prices_unavailable": NoticeText(
        "Market prices are unavailable",
        "No usable market prices are available. Check the price sources in Installation settings. "
        "Planning retries automatically when prices become available.",
        "Check price sources",
        "/setup",
    ),
    **dict.fromkeys(
        ("sources_not_configured", "forecasts_not_configured"),
        NoticeText(
            "Planning setup is incomplete",
            "Complete the installation and its contract before an energy plan can be calculated.",
            "Open installation",
            "/setup",
            "info",
        ),
    ),
    **dict.fromkeys(
        ("waiting_for_measurements", "installation_measurements_pending"),
        NoticeText(
            "Waiting for planning inputs",
            "Planning is waiting for current Home Assistant measurements or a household forecast. "
            "Planning retries automatically. If this continues, check the integration and selected sensors.",
            "Check installation",
            "/setup",
            "info",
        ),
    ),
    **dict.fromkeys(
        (
            "required_measurement_unavailable",
            "required_measurement_expired",
            "report_expired",
            "battery_sources_required",
            "battery_state_outside_configured_bounds",
        ),
        NoticeText(
            "Required measurements are unavailable",
            "A required sensor is missing, stale or outside its configured limits. "
            "Check the Home Assistant integration, sensor availability and installation settings.",
            "Check installation",
            "/setup",
        ),
    ),
    **dict.fromkeys(
        ("publication_inputs_expired", "stale_input", "input_expired_during_solve"),
        NoticeText(
            "Planning inputs expired before publication",
            "The measurements became too old or the first transfer interval elapsed before "
            "a plan could be published. Planning retries automatically with current inputs and a new usable interval. "
            "This is usually temporary and needs no settings change. If it keeps recurring, "
            "check measurement freshness and calculation duration in Planning.",
            "View planning",
            "/overview",
            "info",
        ),
    ),
    "island_mode_unconfirmed": NoticeText(
        "Waiting for the island mode sensor",
        "No grid mode has been confirmed yet. Commands remain paused until Home Assistant reports on or off.",
        "Check installation",
        "/setup",
    ),
    "battery_power_override_changed": NoticeText(
        "Battery time limit override changed",
        "Previous commands were withdrawn. Planning is recalculating with the current battery power limits.",
        "View planning",
        "/overview",
        "info",
    ),
    "island_mode_changed": NoticeText(
        "Grid connection changed",
        "Previous commands were withdrawn. Planning is recalculating for the confirmed grid mode.",
        "View planning",
        "/overview",
        "info",
    ),
    "island_permissions_changed": NoticeText(
        "Island mode appliance permissions changed",
        "Previous commands were withdrawn. Planning is recalculating with the saved permissions.",
        "View planning",
        "/overview",
        "info",
    ),
    "island_plan_infeasible": NoticeText(
        "No feasible island mode plan",
        "Available solar and battery power cannot satisfy all installation constraints without grid transfer. "
        "Check household demand, battery reserve and whether excess solar can be curtailed.",
        "Review installation",
        "/setup",
    ),
    "worker_timeout": NoticeText(
        "Planning calculation timed out",
        "The calculation did not return a result within its time budget. "
        "Planning retries automatically. If this keeps happening, review the failed rounds "
        "in Planning performance.",
        "View calculation history",
        "/planning-performance",
    ),
    "reserve_recovery_time_limit": NoticeText(
        "Battery reserve calculation timed out",
        "The calculation reached its time budget while checking how to restore the battery reserve. "
        "Planning retries automatically. If this keeps happening, review the failed rounds "
        "in Planning performance.",
        "View calculation history",
        "/planning-performance",
    ),
    **dict.fromkeys(
        ("planning_error", "infeasible", "no_usable_plan"),
        NoticeText(
            "No usable energy plan",
            "The calculation failed or could not find a usable plan. Check installation limits "
            "and device requirements. The app log contains calculation diagnostics.",
            "Review installation",
            "/setup",
        ),
    ),
}

_FORECAST_COVERAGE_NOTICE = NoticeText(
    "Forecast coverage is unavailable",
    "The available forecasts or prices do not cover a usable planning period. "
    "Check forecast quality and source availability. Planning retries automatically.",
    "Review forecasts",
    "/quality",
)

_UNKNOWN_PLANNING_NOTICE = NoticeText(
    "Planning is blocked",
    "OEP cannot publish a new plan, but this status has no specific explanation yet. "
    "It does not identify a missing sensor or incorrect setting.\n\n"
    "If the message persists, check Activity and the app log for the cause before changing settings.",
    "View activity",
    "/activity",
)


def explain_planning_problem(reason: str, _detail: str | None = None) -> NoticeText:
    """Prefer exact planning causes, then forecast-family wording and the generic fallback."""
    known = _PLANNING_NOTICES.get(reason)
    if known is not None:
        return known
    if "forecast" in reason:
        return _FORECAST_COVERAGE_NOTICE
    return _UNKNOWN_PLANNING_NOTICE


def planning_diagnostic(reason: str, notice: NoticeText) -> str:
    """Use captured work details, a fixed deadline message or a known reason label for logs and Activity."""
    if isinstance(notice, PlanningIntervalElapsed):
        return "A planning interval ended before publication. Planning retries automatically."
    if notice.expired_at is not None:
        return "A planning deadline elapsed. See Notifications for details."
    if reason == "planning_work_changed":
        return notice.message
    return _PLANNING_NOTICES.get(reason, _UNKNOWN_PLANNING_NOTICE).title
