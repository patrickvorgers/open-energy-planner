"""Explicit current-device execution documents for deterministic schedule and HA tests."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from custom_components.open_energy_planner.protocol import Plan
from open_energy_planner.build_info import RELEASE


def command_plan(now=None, powers=(-1000, None, 0), seconds=30):
    """Declare current-schema battery commands without invoking production planning."""
    now = now or datetime.now(UTC)
    return {
        "schema": 3,
        "device_commands": True,
        "release": RELEASE,
        "plan_id": str(uuid4()),
        "config_revision": "demo-1",
        "generated_at": now.isoformat(),
        "strategy": "minimize cost",
        "solution_status": "feasible",
        "valid_until": (now + timedelta(seconds=seconds * len(powers))).isoformat(),
        "steps": [
            {
                "start": (now + timedelta(seconds=seconds * index)).isoformat(),
                "end": (now + timedelta(seconds=seconds * (index + 1))).isoformat(),
                "grid_control_mode": "zero_grid" if power is None else "inactive",
                "devices": {
                    "battery": {
                        "kind": "battery",
                        "mode": "follow_grid_target" if power is None else "fixed_power",
                        "power_w": power,
                    }
                },
            }
            for index, power in enumerate(powers)
        ],
    }


def accept_fixture(schedule, document, now):
    """Seed short synthetic commands directly for projection and hardware-control tests."""
    candidate = Plan.parse(document, schedule.config_revision)
    if not schedule._check_candidate(candidate, document, now):
        return False
    schedule.plan, schedule.document = candidate, deepcopy(document)
    schedule.revocation_reason = None
    return True


def accept_offer(schedule, document, now):
    """Exercise the same validation and installation steps as a live HA offer."""
    candidate = schedule.validate_candidate(document, now)
    return schedule.install_candidate(candidate, document, now)
