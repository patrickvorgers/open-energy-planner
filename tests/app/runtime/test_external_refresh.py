"""Bound early retries without changing any provider's expiry."""

from datetime import UTC, datetime, timedelta

import pytest

from open_energy_planner.core.refresh import next_external_refresh

MIDDAY = datetime(2026, 8, 1, 12, tzinfo=UTC)


@pytest.mark.parametrize(
    ("attempt", "known", "expiry", "cadence", "due"),
    (
        (0, -180, 95, 60, 35),
        (35, -180, 95, 30, 45),
        (95, -180, 95, 30, 125),
        (0, 0, 60, 60, 30),
        (0, None, 60, 60, 60),
        (0, 0, None, 30, 30),
        (0, 90, 60, 30, 30),
        (35, -180, 95, 5, 40),
    ),
)
def test_external_refresh_respects_evidence_window_and_provider_cadence(
    attempt, known, expiry, cadence, due
):
    """Cover both kinds of absence, actual expiry, bounded lead and a faster native cadence."""
    assert next_external_refresh(
        MIDDAY + timedelta(minutes=attempt),
        timedelta(minutes=cadence),
        MIDDAY + timedelta(minutes=known) if known is not None else None,
        MIDDAY + timedelta(minutes=expiry) if expiry is not None else None,
    ) == MIDDAY + timedelta(minutes=due)
