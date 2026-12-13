"""Deterministic execution tests: fixed input documents and a controlled clock."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.open_energy_planner.protocol import Plan, RevokedPlan, Schedule
from tests.ha_contract.support.commands import command_plan

NOW = datetime(2026, 10, 19, tzinfo=UTC)


def test_invalidation_rejects_same_and_older_generations_until_a_new_plan_arrives():
    """Revoke a plan repeatedly. Reject equal/older generations under any ID and activate only a newer valid plan."""
    schedule = Schedule()
    original = command_plan(NOW)
    schedule.accept(original, NOW)
    schedule.invalidate()
    schedule.invalidate()
    for document in (original, command_plan(NOW), command_plan(NOW - timedelta(seconds=1))):
        with pytest.raises(ValueError, match="cannot be reactivated"):
            schedule.accept(document, NOW)
        assert schedule.project(NOW).command is None
    later = NOW + timedelta(seconds=1)
    assert schedule.accept(command_plan(later), later)
    assert schedule.project(later).status == "active"


def test_exact_boundaries_and_distinct_zero_unknown():
    """Advance a fixed clock across steps. Require half-open boundaries and distinct fixed-zero/grid-following values."""
    schedule_item = Schedule()
    schedule_item.accept(command_plan(NOW), NOW)
    assert schedule_item.project(NOW).command.devices[0].power_w == -1000
    follow = schedule_item.project(NOW + timedelta(seconds=30)).command
    assert follow.devices[0].mode == "follow_grid_target" and follow.devices[0].power_w is None
    assert schedule_item.project(NOW + timedelta(seconds=60)).command.devices[0].power_w == 0
    assert schedule_item.project(NOW + timedelta(seconds=90)).status == "expired"


@pytest.mark.parametrize(
    "bad_percent", (None, [0, 40], [0, False, 40], [0, 101, 40], [0, float("nan"), 40])
)
def test_invalid_battery_soc_does_not_discard_valid_commands(bad_percent):
    """A missing or invalid forecast cannot cause accepted equipment commands to be withdrawn."""
    plan = command_plan(NOW)
    if bad_percent is not None:
        plan["battery_soc"] = {
            "ends": [step["end"] for step in plan["steps"]],
            "percent": {"battery": bad_percent},
        }
    schedule = Schedule()
    assert schedule.accept(plan, NOW)
    assert schedule.plan.battery_soc is None
    assert schedule.project(NOW).command.devices[0].power_w == -1000


@pytest.mark.parametrize("invalid", ("empty", "before_plan", "duplicate", "short", "wrong_device"))
def test_invalid_battery_soc_boundaries_or_identity_keep_commands(invalid):
    """Reject optional forecast data from another horizon or battery."""
    plan = command_plan(NOW)
    ends = [step["end"] for step in plan["steps"]]
    forecast = {"ends": ends, "percent": {"battery": [0, 40, 100]}}
    plan["battery_soc"] = forecast
    if invalid == "empty":
        ends.clear()
    elif invalid == "before_plan":
        ends[0] = NOW.isoformat()
    elif invalid == "duplicate":
        ends[0] = ends[1]
    elif invalid == "short":
        ends[-1] = (NOW + timedelta(seconds=80)).isoformat()
    else:
        forecast["percent"] = {"other": [0, 40, 100]}
    schedule = Schedule()
    assert schedule.accept(plan, NOW)
    assert schedule.plan.battery_soc is None
    assert schedule.project(NOW).command.devices[0].power_w == -1000


def test_battery_soc_boundary_inside_command_updates_only_forecast():
    """A forecast sample can end before the command changes."""
    plan = command_plan(NOW)
    boundary = NOW + timedelta(seconds=15)
    ends = [boundary.isoformat(), plan["steps"][-1]["end"]]
    plan["battery_soc"] = {"ends": ends, "percent": {"battery": [0, 100]}}
    schedule = Schedule()
    assert schedule.accept(plan, NOW)
    assert schedule.plan.battery_soc.percent["battery"] == (0, 100)
    assert schedule.next_boundary(NOW) == boundary
    first = schedule.project(NOW)
    second = schedule.project(boundary)
    assert first.battery_soc_index == 0
    assert second.battery_soc_index == 1
    assert first == second


def test_replacement_removes_old_future_transitions():
    """Accept a replacement before an old boundary. Project only the new schedule after that boundary."""
    schedule_item = Schedule()
    schedule_item.accept(command_plan(NOW), NOW)
    observed_at = NOW + timedelta(seconds=10)
    schedule_item.accept(command_plan(observed_at, powers=(250, 250, 250), seconds=50), observed_at)
    assert schedule_item.project(NOW + timedelta(seconds=31)).command.devices[0].power_w == 250


def test_identical_command_is_equal_despite_new_plan():
    """Replace a plan with identical current values. Require equal projection so plan identity alone causes no command change."""
    schedule_item = Schedule()
    schedule_item.accept(command_plan(NOW), NOW)
    old = schedule_item.project(NOW)
    observed_at = NOW + timedelta(seconds=1)
    schedule_item.accept(command_plan(observed_at), observed_at)
    assert old == schedule_item.project(observed_at)


def test_pause_insight_and_fresh_resume():
    """Pause while accepting insight updates. Keep commands disabled until explicit resume receives a newer plan."""
    schedule_item = Schedule()
    schedule_item.accept(command_plan(NOW), NOW)
    schedule_item.pause(NOW + timedelta(seconds=1))
    schedule_item.accept(command_plan(NOW + timedelta(seconds=2)), NOW + timedelta(seconds=2))
    assert schedule_item.project(NOW + timedelta(seconds=3)).status == "paused"
    schedule_item.resume(NOW + timedelta(seconds=4))
    assert schedule_item.project(NOW + timedelta(seconds=4)).status == "waiting_for_new_plan"
    schedule_item.accept(command_plan(NOW + timedelta(seconds=5)), NOW + timedelta(seconds=5))
    assert schedule_item.project(NOW + timedelta(seconds=5)).status == "active"


@pytest.mark.parametrize(
    "mutation",
    [
        "release",
        "missing_end",
        "gap",
        "overlap",
        "nan",
        "boolean_power",
        "conflicting_mode",
        "invalid_strategy",
        "bad_status",
        "naive",
        "fractional_watts",
        "boolean_schema",
        "old_schema",
        "boolean_grid_schema",
        "missing_devices",
        "validity",
        "empty",
    ],
)
def test_bad_document_does_not_replace_good_plan(mutation):
    """Reject corrupted wire fields without replacing a valid plan or treating malformed data as normal revoked-plan recovery."""
    schedule_item = Schedule()
    good = command_plan(NOW)
    schedule_item.accept(good, NOW)
    bad = deepcopy(good)
    if mutation == "release":
        bad["release"] = "different"
    elif mutation == "missing_end":
        del bad["steps"][-1]["end"]
    elif mutation == "gap":
        bad["steps"][1]["start"] = (NOW + timedelta(seconds=31)).isoformat()
    elif mutation == "overlap":
        bad["steps"][1]["start"] = (NOW + timedelta(seconds=29)).isoformat()
    elif mutation == "nan":
        bad["steps"][0]["devices"]["battery"]["power_w"] = float("nan")
    elif mutation == "boolean_power":
        bad["steps"][0]["devices"]["battery"]["power_w"] = True
    elif mutation == "conflicting_mode":
        bad["steps"][1]["devices"]["battery"]["power_w"] = 5
    elif mutation == "invalid_strategy":
        bad["strategy"] = "automatic"
    elif mutation == "bad_status":
        bad["solution_status"] = "infeasible"
    elif mutation == "fractional_watts":
        bad["steps"][0]["devices"]["battery"]["power_w"] = 1.5
    elif mutation == "boolean_schema":
        bad["schema"] = True
    elif mutation == "old_schema":
        bad["schema"] = 1
    elif mutation == "boolean_grid_schema":
        bad["schema"] = 2
    elif mutation == "missing_devices":
        del bad["steps"][0]["devices"]
    elif mutation == "naive":
        bad["generated_at"] = "2026-10-19T00:00:00"
    elif mutation == "validity":
        bad["valid_until"] = (NOW + timedelta(seconds=100)).isoformat()
    else:
        bad["steps"] = []
    with pytest.raises(ValueError):
        schedule_item.accept(bad, NOW)
    assert schedule_item.document == good and schedule_item.project(NOW).status == "active"
    schedule_item.invalidate()
    with pytest.raises(ValueError) as failure:
        schedule_item.accept(bad, NOW)
    assert not isinstance(failure.value, RevokedPlan)


@pytest.mark.parametrize(
    "target,reason",
    [
        (
            {"kind": "battery", "power_w": 100, "mode": "unsupported"},
            "Invalid battery control mode",
        ),
        ({"kind": "solar", "enabled": 0}, "Invalid device capability target"),
        (
            {"kind": "ev", "power_w": -1, "vehicle_id": None, "session_id": None},
            "EV charging target requires bounded nonnegative watts",
        ),
        (
            {"kind": "thermal", "power_w": 1.5},
            "Thermal target requires bounded whole nonnegative watts",
        ),
    ],
)
def test_invalid_device_target_does_not_replace_the_accepted_schedule(target, reason):
    """Check command shape and bounds before a malformed plan can replace active commands."""
    schedule = Schedule()
    accepted = command_plan(NOW)
    schedule.accept(accepted, NOW)
    proposed = command_plan(NOW + timedelta(seconds=1))
    proposed["steps"][0]["devices"]["probe"] = target

    with pytest.raises(ValueError, match=reason):
        schedule.accept(proposed, NOW + timedelta(seconds=1))
    assert schedule.document == accepted
    assert schedule.project(NOW + timedelta(seconds=1)).command.devices[0].power_w == -1000


def test_duplicate_id_is_idempotent_but_modified_id_is_rejected():
    """Replay an identical ID/document harmlessly. Reject the same ID with changed command contents."""
    schedule_item = Schedule()
    plan_document = command_plan(NOW)
    schedule_item.accept(plan_document, NOW)
    assert not schedule_item.accept(plan_document, NOW)
    bad = deepcopy(plan_document)
    bad["steps"][0]["devices"]["battery"]["power_w"] = 100
    with pytest.raises(ValueError):
        schedule_item.accept(bad, NOW)


def test_delayed_plan_cannot_restore_old_schedule():
    """Receive an older plan after a newer acceptance. Reject the delayed schedule rather than rolling back commands."""
    schedule_item = Schedule()
    old = command_plan(NOW)
    observed_at = NOW + timedelta(seconds=2)
    schedule_item.accept(command_plan(observed_at), observed_at)
    with pytest.raises(ValueError):
        schedule_item.accept(old, observed_at)


def test_age_expiry_separate_from_horizon():
    """Use a short freshness limit inside a longer plan. Become stale at the age deadline before horizon expiry."""
    schedule_item = Schedule(max_age_seconds=10)
    schedule_item.accept(command_plan(NOW), NOW)
    assert schedule_item.next_boundary(NOW) == NOW + timedelta(seconds=10)
    assert schedule_item.project(NOW + timedelta(seconds=10)).status == "stale"


def test_candidate_at_age_limit_is_valid_but_does_not_project_a_command():
    """Keep admission and command freshness boundaries distinct at the exact age limit."""
    schedule = Schedule(max_age_seconds=10)
    document = command_plan(NOW)
    boundary = NOW + timedelta(seconds=10)
    candidate = schedule.validate_candidate(document, boundary)
    assert schedule.install_candidate(candidate, document, boundary)
    assert schedule.project(boundary).status == "stale"
    with pytest.raises(ValueError, match="Candidate too old"):
        schedule.install_candidate(candidate, document, boundary + timedelta(microseconds=1))


def test_wrong_configuration_rejected():
    """Parse a plan for another configuration revision. Reject it before command projection."""
    with pytest.raises(ValueError):
        Plan.parse(command_plan(NOW), "other")


def test_initial_not_ready_and_future_plan_start():
    """Start without coverage or before the first step. Remain not ready instead of applying a future command early."""
    schedule_item = Schedule()
    assert schedule_item.project(NOW).status == "not_ready"
    plan_document = command_plan(NOW)
    plan_document["steps"][0]["start"] = (NOW + timedelta(seconds=1)).isoformat()
    schedule_item.accept(plan_document, NOW)
    assert schedule_item.project(NOW).status == "not_ready"


def test_resume_and_validity_reasons_keep_precedence_over_staleness():
    """Keep control unavailable until a newer plan and diagnose expiry before staleness."""
    schedule = Schedule(max_age_seconds=30)
    schedule.accept(command_plan(NOW), NOW)
    stale = NOW + timedelta(seconds=30)
    assert schedule.project(stale).status == "stale"
    assert schedule.project(NOW + timedelta(seconds=90)).status == "expired"

    schedule.pause(stale)
    assert schedule.project(NOW + timedelta(seconds=90)).status == "paused"
    schedule.resume(stale)
    assert schedule.project(NOW + timedelta(seconds=90)).status == "waiting_for_new_plan"
    newer = stale + timedelta(seconds=1)
    schedule.accept(command_plan(newer), newer)
    assert schedule.project(newer).status == "active"


@pytest.mark.parametrize(
    "watts,invalid_horizon",
    [
        ([300], False),
        ([True, -100, 0], False),
        ([300, 10000001, 0], False),
        ([300, 0, "0"], False),
        ([300, -100, 0], True),
    ],
)
def test_invalid_grid_forecast_keeps_valid_commands(watts, invalid_horizon):
    """Malformed display power does not block the valid battery controls in the same plan."""
    plan = command_plan(NOW)
    ends = [step["end"] for step in plan["steps"]]
    if invalid_horizon:
        ends[-1] = (NOW + timedelta(seconds=80)).isoformat()
    plan["grid_power"] = {"ends": ends, "watts": watts}
    schedule = Schedule()
    assert schedule.accept(plan, NOW)
    assert schedule.project(NOW).grid_power_w is None
    assert schedule.project(NOW).command.devices[0].power_w == -1000


def test_grid_forecast_advances_inside_one_command():
    """Import and export change at a physical boundary without changing the command projection."""
    plan = command_plan(NOW, powers=(0,), seconds=60)
    midpoint = NOW + timedelta(seconds=30)
    plan["grid_power"] = {
        "ends": [midpoint.isoformat(), plan["steps"][0]["end"]],
        "watts": [300, -150],
    }
    schedule = Schedule()
    assert schedule.next_refresh_boundary(NOW) is None
    with pytest.raises(ValueError, match="Unsupported plan schema"):
        schedule.accept({**plan, "schema": 0}, NOW)
    assert schedule.accept(plan, NOW)
    # The thermal buffer uses the command deadline, not the intervening grid forecast boundary.
    assert schedule.next_boundary(NOW) == NOW + timedelta(seconds=60)
    assert schedule.next_refresh_boundary(NOW) == midpoint
    prior, subsequent = schedule.project(NOW), schedule.project(midpoint)
    assert (prior.grid_power_w, subsequent.grid_power_w) == (300, -150)
    assert prior == subsequent
    expired = NOW + timedelta(seconds=60)
    assert schedule.project(expired).grid_power_w is None
    assert schedule.next_refresh_boundary(expired) == schedule.next_boundary(expired)
