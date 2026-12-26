"""Verify the peak warning on the authenticated endpoint and in the active archive."""

import asyncio

from aiohttp.test_utils import TestClient, TestServer

from open_energy_planner.app import create_app
from open_energy_planner.runtime.diagnostics.monthly_peak_notice import (
    next_peak_notice,
    remember_seen,
)
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository

TOKEN = "fixture-monthly-peak-notification-token"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
WARNING = {
    "month": "2026-10",
    "planned_at": "2026-10-31T23:45:00+01:00",
    "target_kw": 5,
    "effective_kw": 5,
    "measured_kw": 4,
    "planned_kw": 11,
    "exceeds_target": True,
    "partial_quarter": False,
    "ev_sessions": ["fixed-charger"],
}


def test_peak_warning_requires_exact_seen_and_survives_restart(tmp_path):
    """Opening the list does not acknowledge the committed peak warning."""
    repository = SqlPlanRepository(tmp_path)
    repository.state["monthly_peak_notice"] = next_peak_notice(
        None, (), peak_plan("original-plan", WARNING)
    )
    repository.save()
    repository.close()

    async def verify():
        """Exercise the real registered route with authentication and an identity guard."""
        async with TestClient(TestServer(create_app(tmp_path, TOKEN))) as client:
            for _ in range(2):
                response = await client.get("/v1/notifications", headers=HEADERS)
                notices = (await response.json())["notifications"]
                notice = next(row for row in notices if row["code"] == "monthly_peak_exceeded")
                assert notice["action_path"] == "/overview?plan=original-plan"
            endpoint = "/v1/notifications/monthly-peak-seen"
            assert (await client.post(endpoint, params={"key": notice["key"]})).status == 401
            stale = await client.post(endpoint, params={"key": "other"}, headers=HEADERS)
            assert stale.status == 409
            seen = await client.post(endpoint, params={"key": notice["key"]}, headers=HEADERS)
            assert seen.status == 200
            notices = (await (await client.get("/v1/notifications", headers=HEADERS)).json())[
                "notifications"
            ]
            assert not any(row["code"] == "monthly_peak_exceeded" for row in notices)

    asyncio.run(verify())
    repository = SqlPlanRepository(tmp_path)
    try:
        assert repository.committed_monthly_peak_notice() is None
        assert repository.state["monthly_peak_seen"] == [
            {"month": "2026-10", "target_kw": 5, "planned_kw": 11}
        ]
    finally:
        repository.close()


def peak_plan(identity, *rows):
    """Build the frozen plan input shared by notice selection and the route tests."""
    return {"plan_id": identity, "monthly_peaks": rows}


def test_warning_is_not_replaced_or_rearmed_by_ordinary_replans():
    """Both calendar-month receipts survive replans and materially higher peaks warn again."""
    following = {**WARNING, "month": "2026-11", "planned_at": "2026-11-01T00:00:00+01:00"}
    plan = peak_plan("both-months", WARNING, following)
    first = next_peak_notice(None, (), plan)
    assert first["month"] == "2026-10"
    assert next_peak_notice(first, (), peak_plan("no-target")) == first
    seen = remember_seen((), first)
    second = next_peak_notice(None, seen, plan)
    assert second["month"] == "2026-11"
    seen = remember_seen(seen, second)
    assert next_peak_notice(None, seen, plan) is None
    worse = {**WARNING, "planned_kw": 12}
    assert next_peak_notice(None, seen, peak_plan("higher", worse)) == {
        **worse,
        "plan_id": "higher",
    }


def test_changed_target_uses_distinct_acknowledgement_key():
    """The same peak quarter and power in a replacement plan need separate consent."""
    from open_energy_planner.runtime.diagnostics.monthly_peak_notice import notice_key

    first = next_peak_notice(None, (), peak_plan("first", WARNING))
    seen = remember_seen((), first)
    second = next_peak_notice(None, seen, peak_plan("second", {**WARNING, "target_kw": 4}))
    assert notice_key(second) != notice_key(first)
