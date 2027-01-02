"""Read original observations and Recorder coverage through Home Assistant."""

from datetime import UTC, timedelta
from math import inf, nextafter

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.db_schema import RecorderRuns, States
from homeassistant.components.recorder.util import session_scope
from homeassistant.core import State
from homeassistant.util import dt as dt_util
from sqlalchemy import select


def recorder_boundary(instant):
    """Find the first native float timestamp that rounds to this microsecond or later."""
    # Recorder floats can round up to the microsecond cursor. Match that same datetime boundary.
    lower = instant.timestamp() - 0.5e-6
    while dt_util.utc_from_timestamp(lower) < instant:
        lower = nextafter(lower, inf)
    while dt_util.utc_from_timestamp(previous := nextafter(lower, -inf)) >= instant:
        lower = previous
    return lower


def retained_feedback_bounds(hass, start, end, entity):
    """Read indexed start coverage and the first original observation in two bounded queries."""
    with session_scope(hass=hass, read_only=True) as session:
        metadata_id = get_instance(hass).states_meta_manager.get(entity, session, False)
        if metadata_id is None:
            return None, False
        covered = (
            session.execute(
                select(States.state_id)
                .where(
                    States.metadata_id == metadata_id,
                    States.last_updated_ts < recorder_boundary(start + timedelta(microseconds=1)),
                )
                .order_by(States.last_updated_ts.desc())
                .limit(1)
            ).first()
            is not None
        )
        row = session.execute(
            select(States.state, States.last_updated_ts)
            .where(
                States.metadata_id == metadata_id,
                States.last_updated_ts >= recorder_boundary(start),
                States.last_updated_ts < recorder_boundary(end),
            )
            .order_by(States.last_updated_ts)
            .limit(1)
        ).first()
        if row is None:
            return None, covered
        return (
            State(
                entity,
                row.state or "unknown",
                last_updated=dt_util.utc_from_timestamp(row.last_updated_ts),
            ),
            covered,
        )


def recorder_run_start(hass, boundary):
    """Return the start of the latest continuous Recorder run covering the boundary."""
    with session_scope(hass=hass, read_only=True) as session:
        run = session.execute(
            select(RecorderRuns.start, RecorderRuns.end, RecorderRuns.closed_incorrect)
            .where(RecorderRuns.start <= boundary.astimezone(UTC))
            .order_by(RecorderRuns.start.desc())
            .limit(1)
        ).first()
    if run is None or run.closed_incorrect:
        return None
    if run.end is not None and boundary >= run.end.replace(tzinfo=UTC):
        return None
    return run.start.replace(tzinfo=UTC)
