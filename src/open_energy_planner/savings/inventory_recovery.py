"""Schedule a bounded repair of late Recorder totals without stopping history backfill."""

from datetime import date, datetime, timedelta

ONE_DAY = timedelta(days=1)
RETRY_DELAYS = (timedelta(minutes=30), timedelta(hours=6))
MAX_RETRY_DAYS = 24


def _due_retry(progress, earliest, latest, now):
    """Pick a due local date and keep recent days ahead of old unresolved gaps."""
    for key, entry in sorted(progress.get("retries", {}).items(), reverse=True):
        day = date.fromisoformat(key)
        if earliest <= day <= latest and now >= datetime.fromisoformat(entry["after"]):
            return day, False, entry["attempt"]
    return None


def choose_inventory_day(progress, earliest, latest, now):
    """Always offer newly completed days first and alternate due repairs with backward work."""
    forward = date.fromisoformat(progress["forward"]) if progress else latest
    if forward <= latest:
        return forward, True, 0
    older = date.fromisoformat(progress["older"])
    if progress.get("last_was_retry") and older >= earliest:
        return older, False, 0
    return _due_retry(progress, earliest, latest, now) or (older, False, 0)


def advance_inventory(progress, details, energy, now):
    """Retain the next cursor and at most two retries for each incomplete meter day."""
    day = date.fromisoformat(details["day"])
    attempt = details.get("attempt", 0)
    if not progress:
        progress = {"timezone": details["timezone"], "older": (day - ONE_DAY).isoformat()}
    if not attempt:
        direction = "forward" if details["forward"] else "older"
        step = ONE_DAY if details["forward"] else -ONE_DAY
        progress[direction] = (day + step).isoformat()
    progress["last_was_retry"] = bool(attempt)
    queue = progress.get("retries", {})
    queue.pop(details["day"], None)
    if energy and energy.get("missing") and attempt < len(RETRY_DELAYS):
        queue[details["day"]] = {
            "attempt": attempt + 1,
            "after": (now + RETRY_DELAYS[attempt]).isoformat(),
        }
    progress["retries"] = dict(sorted(queue.items(), reverse=True)[:MAX_RETRY_DAYS])
    return progress
