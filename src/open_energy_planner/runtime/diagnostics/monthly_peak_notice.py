"""Retain the latest unacknowledged peak warning with the committed plan state."""

from aiohttp import web

from open_energy_planner.notifications.model import NoticeText, Notification


def next_peak_notice(previous, rows):
    """Keep an open warning until Seen and ignore repeated estimates at the same peak."""
    if previous and not previous["seen"]:
        return previous
    for row in rows:
        if not row["exceeds_target"]:
            continue
        if previous and _already_seen(previous, row):
            continue
        return {**row, "seen": False}
    return previous


def _already_seen(previous, row):
    """Suppress minor replans of the same billing month and target."""
    return (previous["month"], previous["target_kw"]) == (row["month"], row["target_kw"]) and row[
        "planned_kw"
    ] < previous["planned_kw"] + 0.1


def notice_key(row):
    """Bind acknowledgement to the exact warning shown in the UI."""
    return f"monthly-peak:{row['month']}:{row['planned_at']}:{row['planned_kw']:.3f}"


def register_peak_notice(app, center, repository, lock, save_state):
    """Register one persistent, explicitly acknowledged planning warning."""

    def read():
        row = repository.committed_monthly_peak_notice()
        if not row or row["seen"]:
            return ()
        return (
            Notification(
                notice_key(row),
                "monthly_peak_exceeded",
                NoticeText(
                    "Monthly peak target exceeded in the plan",
                    "Planning expects a higher grid import peak. Review the scheduled devices "
                    "and peak details in Planning.",
                    "View planned peak",
                    "/overview#monthly-peaks",
                ),
            ),
        )

    async def acknowledge(request):
        """Mark the displayed warning as seen without changing planning settings."""
        async with lock:
            row = repository.committed_monthly_peak_notice()
            if row is None or request.query.get("key") != notice_key(row):
                raise web.HTTPConflict(text="The monthly peak warning has changed")
            if not row["seen"]:
                repository.state["monthly_peak_notice"] = {**row, "seen": True}
                await save_state()
        return web.json_response({"acknowledged": True})

    center.register("monthly-peak", read)
    app.router.add_post("/v1/notifications/monthly-peak-seen", acknowledge)
