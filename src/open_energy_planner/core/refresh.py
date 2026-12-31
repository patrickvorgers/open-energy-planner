"""Schedule external refresh attempts ahead of unchanged input deadlines."""

from datetime import datetime, timedelta

REFRESH_OVERLAP = timedelta(hours=1)
OVERLAP_RETRY = timedelta(minutes=10)


def next_external_refresh(
    attempted_at: datetime,
    cadence: timedelta,
    known_at: datetime | None,
    valid_until: datetime | None,
) -> datetime:
    """Keep normal polling and reserve up to an hour for bounded recovery."""
    regular = attempted_at + cadence
    if known_at is None or valid_until is None or not known_at < valid_until:
        return regular
    if attempted_at >= valid_until:
        return regular
    overlap = min(REFRESH_OVERLAP, (valid_until - known_at) / 2)
    return min(regular, max(attempted_at + OVERLAP_RETRY, valid_until - overlap))
