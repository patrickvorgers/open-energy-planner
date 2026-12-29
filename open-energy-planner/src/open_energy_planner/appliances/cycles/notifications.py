"""Fixed notices for shared appliance forecast boundaries."""

from open_energy_planner.notifications.model import NoticeText

APPLIANCE_FORECAST_BOUNDARY_UNAVAILABLE = "appliance_forecast_boundary_unavailable"

APPLIANCE_FORECAST_NOTICE = NoticeText(
    "Waiting for consumption forecasts",
    "Planning is paused while the selected consumption devices and remaining household "
    "forecast are rebuilt or their coverage is unavailable. This can happen briefly "
    "after changing Consumption and cycles. Wait for the automatic retry. If this "
    "persists, check Consumption and cycles for forecast or history issues.",
    "Check consumption forecasts",
    "/appliance-settings",
)


def explain_problem(reason):
    """Return bounded advice for a shared selected-consumer forecast failure."""
    return APPLIANCE_FORECAST_NOTICE if reason == APPLIANCE_FORECAST_BOUNDARY_UNAVAILABLE else None
