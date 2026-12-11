"""Verify battery efficiency evidence without trusting displayed charges or reference constants."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from open_energy_planner.installation.calculation import battery_efficiency
from open_energy_planner.installation.calculation.battery_efficiency import (
    BatteryEvidenceBinding,
    battery_efficiency_estimates,
    exclusive_battery_meters,
)

NOW = datetime(2026, 11, 4, tzinfo=UTC)
METER = "sensor.test_battery_out"
BATTERY = BatteryEvidenceBinding(METER, "sensor.test_battery_in", "sensor.test_battery_soc", 20)


def _readings():
    """Make two full cycles and an unmatched final charge from known measurements."""
    opening = int((NOW - timedelta(hours=12)).timestamp())
    return [
        [opening + index * 3600, [soc, soc], charged, discharged]
        for index, (soc, charged, discharged) in enumerate(
            [
                (20, 100, 80),
                (20, 100, 80),
                (60, 110, 80),
                (20, 110, 89.2),
                (20, 110, 89.2),
                (45, 115, 89.2),
                (20, 115, 94.2),
                (20, 115, 94.2),
                (60, 125, 94.2),
            ]
        )
    ]


def test_efficiency_pools_closed_cycles_without_counting_open_charge():
    """Weight accepted DC cycles by energy and preserve their evidence boundaries."""
    rows = _readings()
    result = battery_efficiency_estimates([{"meter": METER, "rows": rows}], [BATTERY], NOW)[METER]
    assert result == {
        "cycle_count": 2,
        "charged_kwh": 15,
        "round_trip_percent": 94.7,
        "direction_percent": 97.3,
        "start": datetime.fromtimestamp(rows[1][0], UTC).isoformat(),
        "end": datetime.fromtimestamp(rows[7][0], UTC).isoformat(),
    }


@pytest.mark.parametrize(
    "damage", ["gap", "reset", "single_cycle", "gain", "changing_soc", "missing_bounds"]
)
def test_efficiency_excludes_unsupported_evidence(damage):
    """A missing interval, reset, too few cycles or implausible gain yields no proposal."""
    rows = _readings()
    if damage == "gap":
        rows.pop(5)
    if damage == "reset":
        rows[5][2] = 0
    if damage == "single_cycle":
        rows = rows[:5]
    if damage == "gain":
        rows[-3][3] = 95.2
        rows[-2][3] = 95.2
        rows[-1][3] = 95.2
    if damage in {"changing_soc", "missing_bounds"}:
        for row in rows:
            row[1] = [40, 60] if damage == "changing_soc" else None
    assert battery_efficiency_estimates([{"meter": METER, "rows": rows}], [BATTERY], NOW) == {}


def test_efficiency_rejects_unpaired_or_malformed_meter_data():
    """Foreign meters and malformed numeric evidence never produce estimates."""
    with pytest.raises(ValueError, match="Unknown"):
        battery_efficiency_estimates(
            [{"meter": "sensor.unrelated", "rows": _readings()}], [BATTERY], NOW
        )
    rows = _readings()
    rows[2][1] = float("nan")
    with pytest.raises(ValueError, match="Invalid battery history row"):
        battery_efficiency_estimates([{"meter": METER, "rows": rows}], [BATTERY], NOW)


def test_empty_discharge_meter_cannot_own_observations():
    """Reject ambiguous provenance before granting exclusivity or accepting history."""
    incomplete = replace(BATTERY, discharge_meter="")
    assert exclusive_battery_meters([incomplete]) == set()
    with pytest.raises(ValueError, match="Unknown"):
        battery_efficiency_estimates([{"meter": "", "rows": _readings()}], [incomplete], NOW)


@pytest.mark.parametrize("estimate", [True, False])
def test_unpaired_discharge_meter_cannot_submit_history(estimate):
    """History must identify a bound charge counter even when estimates are disabled."""
    unpaired = replace(BATTERY, charge_meter=None)
    with pytest.raises(ValueError, match="Incomplete battery history binding"):
        battery_efficiency_estimates(
            [{"meter": METER, "rows": _readings()}], [unpaired], NOW, estimate=estimate
        )


@pytest.mark.parametrize("estimate", [True, False])
@pytest.mark.parametrize("reverse", [True, False])
def test_shared_discharge_history_admission_is_order_independent(estimate, reverse):
    """Any actual pair can validate shared history, but shared meters remain ineligible."""
    batteries = [BATTERY, replace(BATTERY, charge_meter=None)]
    if reverse:
        batteries.reverse()
    assert (
        battery_efficiency_estimates(
            [{"meter": METER, "rows": _readings()}], batteries, NOW, estimate=estimate
        )
        == {}
    )


@pytest.mark.parametrize("eligible_energy", [True, False])
def test_ineligible_history_is_validated_without_cycle_matching(monkeypatch, eligible_energy):
    """A shared or non-ready battery with partial metadata still needs valid rows."""
    batteries = [BATTERY]
    if eligible_energy:
        batteries = [
            replace(BATTERY, capacity_kwh=None, soc_sensor=None),
            replace(BATTERY, discharge_meter="sensor.other_battery_out"),
        ]

    def unexpected_matching(*_args):
        """Detect cycle calculation for history that can never produce evidence."""
        pytest.fail("Ineligible history must not invoke cycle matching")

    monkeypatch.setattr(battery_efficiency, "_cycles", unexpected_matching)
    rows = _readings()
    history = [{"meter": METER, "rows": rows}]
    assert battery_efficiency_estimates(history, batteries, NOW, estimate=eligible_energy) == {}
    rows[2][1] = "invalid"
    with pytest.raises(ValueError, match="Invalid battery history row"):
        battery_efficiency_estimates(history, batteries, NOW, estimate=eligible_energy)


def test_full_idle_year_has_no_efficiency_proposal():
    """Accept every hour of a year without inferring an efficiency from idle counters."""
    first = int((NOW - timedelta(hours=8759)).timestamp())
    rows = [[first + hour * 3600, [40, 40], 100, 80] for hour in range(8760)]
    history = [
        {"meter": METER, "rows": rows[offset : offset + 744]} for offset in range(0, len(rows), 744)
    ]
    assert battery_efficiency_estimates(history, [BATTERY], NOW) == {}
    history[-1]["rows"].append([int(NOW.timestamp()) + 3600, [40, 40], 100, 80])
    with pytest.raises(ValueError, match="oversized"):
        battery_efficiency_estimates(history, [BATTERY], NOW)


def test_efficiency_rejects_excess_chunks_and_batteries():
    """Bound independent record size, total record count and unique meters."""
    chunk = {"meter": METER, "rows": _readings()}
    with pytest.raises(ValueError, match="Invalid battery history chunk"):
        battery_efficiency_estimates([{**chunk, "rows": chunk["rows"] * 83}], [BATTERY], NOW)
    with pytest.raises(ValueError, match="Invalid battery history"):
        battery_efficiency_estimates([chunk] * 193, [BATTERY], NOW)
    batteries = [replace(BATTERY, discharge_meter=f"sensor.out_{index}") for index in range(17)]
    history = [{**chunk, "meter": battery.discharge_meter} for battery in batteries]
    with pytest.raises(ValueError, match="Invalid battery history"):
        battery_efficiency_estimates(history, batteries, NOW)


def test_new_battery_defaults_without_revaluing_legacy_settings():
    """Use 98% for new API batteries and retain historical or explicitly saved values."""
    from open_energy_planner.installation.storage import parse, parse_edit

    body = {
        "grid_power_entity": "sensor.grid",
        "import_limit_w": 5000,
        "export_limit_w": 5000,
        "inverters": [{"inverter_id": "test-inverter", "ac_limit_w": 2000, "efficiency": 0.96}],
        "batteries": [
            {
                "device_id": "test-battery",
                "inverter_id": "test-inverter",
                "soc_entity": "sensor.soc",
                "power_entity": "sensor.power",
                "capacity_kwh": 10,
                "charge_limit_w": 1000,
                "discharge_limit_w": 1000,
            }
        ],
    }
    legacy = parse(body)
    assert legacy.batteries[0].charge_efficiency == legacy.batteries[0].discharge_efficiency == 0.95
    created = parse_edit(body, None)
    assert (
        created.batteries[0].charge_efficiency == created.batteries[0].discharge_efficiency == 0.98
    )
    assert parse_edit(body, legacy) == legacy
    body["batteries"][0]["charge_efficiency"] = 0.93
    edited = parse_edit(body, created)
    assert edited.batteries[0].charge_efficiency == 0.93
    assert edited.batteries[0].discharge_efficiency == 0.98
