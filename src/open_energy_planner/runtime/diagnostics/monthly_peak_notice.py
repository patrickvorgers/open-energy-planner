"""Retain the latest unacknowledged peak warning with the committed plan state."""

from urllib.parse import urlencode

from aiohttp import web

from open_energy_planner.notifications.model import NoticeText, Notification

MAX_SEEN_PEAKS = 8
PEAK_WARNING_REPEAT_INCREMENT_KW = 0.1


def next_peak_notice(pending, seen, plan):
    """Keep the pending warning and suppress each already acknowledged month and target."""
    if pending is not None:
        return pending
    return next(
        (
            {**row, "plan_id": plan["plan_id"]}
            for row in plan.get("monthly_peaks", ())
            if row["exceeds_target"] and not any(_already_seen(receipt, row) for receipt in seen)
        ),
        None,
    )


def _already_seen(previous, row):
    """Suppress minor replans of the same billing month and target."""
    return (previous["month"], previous["target_kw"]) == (row["month"], row["target_kw"]) and row[
        "planned_kw"
    ] < previous["planned_kw"] + PEAK_WARNING_REPEAT_INCREMENT_KW


def remember_seen(seen, row):
    """Replace the receipt for this month and target in a bounded acknowledgement history."""
    identity = row["month"], row["target_kw"]
    retained = [receipt for receipt in seen if (receipt["month"], receipt["target_kw"]) != identity]
    receipt = {field: row[field] for field in ("month", "target_kw", "planned_kw")}
    return [*retained[-(MAX_SEEN_PEAKS - 1) :], receipt]


def notice_key(row):
    """Bind acknowledgement to the source publication and its billing month."""
    return f"monthly-peak:{row['plan_id']}:{row['month']}"


def register_peak_notice(app, center, repository, lock, save_state):
    """Register one persistent, explicitly acknowledged planning warning."""

    def read():
        row = repository.committed_monthly_peak_notice()
        if row is None:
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
                    "/overview?" + urlencode({"plan": row["plan_id"]}),
                ),
            ),
        )

    async def acknowledge(request):
        """Mark the displayed warning as seen without changing planning settings."""
        async with lock:
            row = repository.committed_monthly_peak_notice()
            if row is None or request.query.get("key") != notice_key(row):
                raise web.HTTPConflict(text="The monthly peak warning has changed")
            repository.state["monthly_peak_seen"] = remember_seen(
                repository.state.get("monthly_peak_seen", ()), row
            )
            repository.state.pop("monthly_peak_notice", None)
            await save_state()
        return web.json_response({"acknowledged": True})

    center.register("monthly-peak", read)
    app.router.add_post("/v1/notifications/monthly-peak-seen", acknowledge)
