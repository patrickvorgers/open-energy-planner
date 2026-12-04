"""Retain a synthetic full-day plan and midnight baseline with independently known partial PV accuracy."""

from contextlib import closing
from datetime import UTC, datetime, timedelta
from math import fsum

from open_energy_planner.demand.calculation.model import digest
from open_energy_planner.forecast_quality.daily import DailyForecastArchive
from open_energy_planner.forecast_quality.history import HistoryArchive
from open_energy_planner.solar.calculation.model import (
    SolarConfiguration,
    SolarInverter,
    SolarSource,
)
from open_energy_planner.solar.curtailment import CurtailmentHistory, save_feedback
from open_energy_planner.solar.storage import SolarStore
from open_energy_planner.solar.wire import configuration_document
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository
from tests.ha_contract.support.metadata import setup_metadata

SOLAR_METER_ENTITY = "sensor.synthetic_pv"


def solar_meter_catalogue(*, entity_id=SOLAR_METER_ENTITY, name="Synthetic roof"):
    """Return a fresh UTC Energy catalogue for a configured Solar Recorder meter."""
    metadata = setup_metadata()
    metadata["timezone"] = "UTC"
    metadata["entities"].append(
        {
            "entity_id": entity_id,
            "name": name,
            "unit": "kWh",
            "device_id": "synthetic-meter",
            "device_class": "energy",
            "state_class": "total_increasing",
        }
    )
    metadata["suggestions"].update(
        solar=True,
        solar_sources=[entity_id],
        terms=[
            {"entity_id": "sensor.import", "sign": 1},
            {"entity_id": entity_id, "sign": 1},
        ],
        solar_configurations=[
            {
                "entity_id": entity_id,
                "providers": [],
                "issue": "solar_configuration_not_available",
            }
        ],
    )
    return metadata


def _archive_forecasts(solar, start, configuration, actual):
    """Keep original and alternative forecasts attached to the archived source configuration."""
    # This is an archived source, without a current installation or weather dependency.
    solar.archive("configuration", configuration.version, configuration_document(configuration))
    original = {
        "version": "synthetic-solar-original",
        "configuration_version": configuration.version,
        "issued_at": (start - timedelta(minutes=5)).isoformat(),
        "model": "pvwatts-v2",
        "energies": [
            {
                "source_id": "roof",
                "start": (start + timedelta(hours=index)).isoformat(),
                "duration_h": 1,
                "ac_kwh": value * 1.2,
                "dc_kwh": value * 1.25,
            }
            for index, value in enumerate(actual)
        ],
    }
    alternative = {
        **original,
        "version": "synthetic-solar-alternative",
        "model": "solar-xgboost-production-v2",
        "energies": [
            {**row, "ac_kwh": actual[index] * 1.1} for index, row in enumerate(original["energies"])
        ],
    }
    solar.archive("forecast", original["version"], {"forecast": original})
    solar.archive("forecast", alternative["version"], {"forecast": alternative})
    solar.archive(
        "quality-candidates", original["version"], {"forecasts": [alternative["version"]]}
    )
    return original


def _original_plan(source, original):
    """Build the immutable plan with references to both the production meter and original forecast."""
    return {
        "plan_id": "synthetic-feedback-plan",
        "generated_at": original["issued_at"],
        "forecast_quality_sources": [source],
        "forecast_quality_names": {},
        "comparison_names": {"roof": "Synthetic south roof"},
        "input_snapshot": {
            "problem": {
                "intervals": [
                    {"start": row["start"], "duration_h": 1} for row in original["energies"]
                ]
            },
            "demand_evidence": [],
            "solar_evidence": [
                {
                    "forecast_version": original["version"],
                    "configuration_version": original["configuration_version"],
                    "source_ids": ["roof"],
                }
            ],
        },
    }


def _archive_midnight_baseline(documents, start, plan):
    """Observe the baseline on both sides of UTC midnight with its original issue time."""
    daily = DailyForecastArchive(documents)
    daily_context = {
        **plan,
        "input_snapshot": {
            "demand_evidence": [],
            "solar_evidence": [
                {
                    **plan["input_snapshot"]["solar_evidence"][0],
                    "issued_at": plan["generated_at"],
                }
            ],
        },
    }
    daily.observe(start - timedelta(seconds=3), "UTC", daily_context)
    daily.observe(start + timedelta(seconds=2), "UTC", daily_context)


def _archive_measurements(documents, start, source, actual):
    """Save a full day of independently known energy through the history receipt contract."""
    archive = HistoryArchive(documents)
    now = start + timedelta(days=1, minutes=15)
    pending = archive.request(now, [source])
    assert pending is not None
    archive.receive(
        pending,
        {
            "request_version": pending["version"],
            "entity_id": source["entity_id"],
            "unit": "kWh",
            "hours": [
                [
                    (start + timedelta(hours=index - 1)).timestamp(),
                    100 + fsum(actual[:index]),
                    100 + fsum(actual[:index]),
                ]
                for index in range(25)
            ],
        },
        now,
    )


def _archive_curtailment_feedback(solar, start):
    """Save the curtailed range and the unknown coverage gap as distinct observations."""
    save_feedback(
        solar,
        None,
        CurtailmentHistory(
            "binary_sensor.synthetic_curtailment",
            start + timedelta(hours=22),
            (
                (start, False),
                (start + timedelta(hours=8, minutes=30), True),
                (start + timedelta(hours=10, minutes=30), False),
                (start + timedelta(hours=15, minutes=30), None),
                (start + timedelta(hours=16, minutes=30), False),
            ),
        ),
        start - timedelta(hours=1),
    )


def seed(path, *, active=False, hybrid=False, feedback=True):
    """Seed pure PV with optional topology and feedback. Errors are .07/.035 kWh over 17 eligible feedback hours or 1.93/.965 kWh over a complete day."""
    start = datetime(2026, 6, 15, tzinfo=UTC)
    actual = (0,) * 6 + (0.1, 0.25, 0.5, 0.8, 1.1, 1.4, 1.5, 1.4, 1.1, 0.8, 0.5, 0.2) + (0,) * 6
    assert len(actual) == 24
    source = {
        "entity_id": SOLAR_METER_ENTITY,
        "device_id": "synthetic-meter",
        "unit": "kWh",
    }
    source["version"] = digest(source)
    with closing(SqlPlanRepository(path)) as repository:
        documents = SqlDocuments(repository.engine, "demand")
        solar = SolarStore(SqlDocuments(repository.engine, "solar"))
        configuration = SolarConfiguration(
            (
                SolarSource(
                    "roof",
                    source["entity_id"],
                    "inverter",
                    5000,
                    "south",
                    curtailment_entity_id="binary_sensor.synthetic_curtailment"
                    if feedback
                    else None,
                ),
            ),
            (SolarInverter("inverter", 5000, hybrid=hybrid),),
        )
        original = _archive_forecasts(solar, start, configuration, actual)
        plan = _original_plan(source, original)
        repository.state["plan"] = plan
        repository.save()

        _archive_midnight_baseline(documents, start, plan)
        _archive_measurements(documents, start, source, actual)
        _archive_curtailment_feedback(solar, start)
        if active:
            solar.save(configuration)
