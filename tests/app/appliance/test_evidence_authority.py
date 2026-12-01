"""Followed cycles take authority before legacy overlap reconciliation."""

from copy import deepcopy
from dataclasses import asdict
from datetime import timedelta

import pytest

from open_energy_planner.appliances.cycles.evidence import refine
from open_energy_planner.appliances.cycles.model import CycleProfile, restore_profile
from tests.app.appliance.support import ENTITY, NOW, POWER


def raw_record(identity, start, hours, power_w, *, observed=False, intervals=4):
    """Archive a constant-power run with independently integrated counter samples."""
    duration = timedelta(hours=hours)
    return {
        "id": identity,
        "entity_id": ENTITY,
        "power_entity": POWER,
        "started_at": start.isoformat(),
        "completed_at": (start + duration).isoformat(),
        "synthetic": False,
        "quality": "recorder_state",
        "observation_coverage": observed,
        "points": [
            {
                "at": (start + duration * index / intervals).isoformat(),
                "kwh": 10 + power_w / 1000 * hours * index / intervals,
            }
            for index in range(intervals + 1)
        ],
        "profile": asdict(CycleProfile((power_w,) * (hours * 4))),
    }


@pytest.mark.parametrize("observed_runs", [1, 2])
@pytest.mark.parametrize("reverse", [False, True])
def test_observed_authority_precedes_dense_or_bridging_legacy_ranges(observed_runs, reverse):
    """One dense old view cannot replace or join distinct followed runs or drop explicit energy."""
    observed = [
        raw_record(f"observed-{index}", NOW + timedelta(hours=2 * index), 1, 1000, observed=True)
        for index in range(observed_runs)
    ]
    legacy = raw_record(
        "legacy", NOW - timedelta(hours=1), observed_runs * 2 + 1, 9000, intervals=60
    )
    explicit = {
        **raw_record("explicit", NOW - timedelta(hours=3), 1, 3000),
        "quality": "explicit_completion",
    }
    records = [legacy, *observed, explicit]
    if reverse:
        records.reverse()
    original = deepcopy(records)
    settings = {}

    refine(settings, records)

    learned = restore_profile(settings["profile"])
    assert learned.samples == observed_runs + 1
    assert learned.energy_kwh == pytest.approx((observed_runs + 3) / (observed_runs + 1))
    assert learned.power_w == pytest.approx((learned.energy_kwh * 1000,) * 4)
    assert settings["profile_basis"] == "observed"
    assert settings["profile_sources"] == {"hourly_cycles": 0, "fine_cycles": observed_runs + 1}
    assert {record["id"] for record in settings["recent_cycles"]} == {
        "explicit",
        *(record["id"] for record in observed),
    }
    assert [
        {key: value for key, value in record.items() if key != "_profile"} for record in records
    ] == original


def test_touching_hourly_cycles_keep_their_energy_and_original_resolution():
    """Coarse cycles bordering a fine run count once each, while the overlapping view stays archived."""
    fine = raw_record("fine", NOW, 1, 1000)
    before = raw_record("before", NOW - timedelta(hours=1), 1, 2000, intervals=1)
    overlapping = raw_record("same-range", NOW, 1, 5000, intervals=1)
    after = raw_record("after", NOW + timedelta(hours=1), 1, 3000, intervals=1)
    for record in (before, overlapping, after):
        record["quality"] = "hourly_estimate"
    records = [after, overlapping, fine, before]
    original = deepcopy(records)
    settings = {}

    refine(settings, records)

    combined = restore_profile(settings["profile"])
    assert combined.samples == 3
    # Relative to the newest finish, the 2 kWh and 1 kWh runs are two and one hours older.
    hourly_retention = 2 ** (-1 / (90 * 24))
    expected_kwh = (2 * hourly_retention**2 + hourly_retention + 3) / (
        hourly_retention**2 + hourly_retention + 1
    )
    assert combined.energy_kwh == pytest.approx(expected_kwh)
    assert settings["profile_sources"] == {"hourly_cycles": 2, "fine_cycles": 1}
    assert restore_profile(settings["hourly_profile"]).samples == 3
    assert [(row["id"], row["resolution"]) for row in settings["recent_cycles"]] == [
        ("before", "hour"),
        ("fine", "state_events"),
        ("after", "hour"),
    ]
    assert [
        {key: value for key, value in record.items() if key != "_profile"} for record in records
    ] == original


def test_hourly_learning_retains_manual_profile_until_fine_evidence_arrives():
    """Keep the manual plan and the independent hourly summary during fine refinement."""
    manual = asdict(CycleProfile((500,) * 4, evidence="manual"))
    settings = {"profile": manual, "manual_profile": {"duration_minutes": 60, "energy_kwh": 0.5}}
    hourly = raw_record("hourly", NOW, 1, 2000, intervals=1)
    hourly["quality"] = "hourly_estimate"

    refine(settings, [hourly])

    assert settings["profile"] == manual
    assert restore_profile(settings["hourly_profile"]).energy_kwh == pytest.approx(2)
    assert settings["profile_sources"] == {"hourly_cycles": 1, "fine_cycles": 0}

    refine(settings, [hourly, raw_record("fine", NOW, 1, 1000)])

    assert restore_profile(settings["profile"]).energy_kwh == pytest.approx(1)
    assert restore_profile(settings["hourly_profile"]).energy_kwh == pytest.approx(2)
    assert settings["profile_sources"] == {"hourly_cycles": 0, "fine_cycles": 1}
