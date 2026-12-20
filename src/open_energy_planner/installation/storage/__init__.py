"""Atomic versioned installation settings. No copies of HA history or provider objects."""

import json
from contextlib import nullcontext
from datetime import UTC, datetime

from open_energy_planner.home_assistant.observation_wire import parse_configuration
from open_energy_planner.installation.calibration import BatteryCalibration
from open_energy_planner.installation.calibration import definition as calibration_definition
from open_energy_planner.installation.model import (
    DEFAULT_NEW_CHARGE_EFFICIENCY,
    DEFAULT_NEW_DISCHARGE_EFFICIENCY,
    Installation,
    InstalledBattery,
)
from open_energy_planner.solar.calculation.model import SolarInverter

ARCHIVE_HASH_LENGTH = 64


def parse(body, *, existing_batteries=None, record_context=None):
    """Read only declared installation fields, rejecting unknown executable/provider configuration."""
    if not isinstance(body, dict):
        raise TypeError("Installation settings required")
    data = dict(body)
    for key in ("version", "expected_version"):
        data.pop(key, None)
    for key in ("inverters", "batteries"):
        if not isinstance(data.get(key, []), list):
            raise TypeError("Invalid installation collection")
    data["inverters"] = _parse_records(
        data.get("inverters", []), "battery_inverter", record_context, build=_parse_inverter
    )
    data["batteries"] = _parse_records(
        data.get("batteries", []),
        "battery",
        record_context,
        build=lambda battery: _parse_battery(battery, existing_batteries),
    )
    for field in ("additional_grid_power_entities", "additional_grid_export_entities"):
        if field in data:
            if not isinstance(data[field], list):
                raise ValueError("Grid sensors must be a list")
            data[field] = tuple(data[field])
    settings = Installation(**data)
    sources(settings)
    return settings


def _parse_inverter(inverter):
    """Construct an inverter and validate its rating and conversion stages."""
    return SolarInverter(**inverter)


def _parse_records(records, kind, record_context, *, build):
    """Parse records in order, with an optional context factory for each row.

    The factory receives the record kind and raw row so setup can attach field
    ownership to validation errors. Other callers retain the original exceptions.
    """
    result = []
    for record in records:
        with record_context(kind, record) if record_context else nullcontext():
            result.append(build(record))
    return tuple(result)


def parse_edit(body, current, *, record_context=None):
    """Use creation defaults only for new batteries and retain existing coefficients on edits."""
    batteries = {battery.device_id: battery for battery in (current.batteries if current else ())}
    return parse(body, existing_batteries=batteries, record_context=record_context)


def _parse_battery(body, existing_batteries):
    """Distinguish a setup edit or creation from a historical document decode."""
    if existing_batteries is None:
        return InstalledBattery(**body)
    if not isinstance(body, dict):
        raise TypeError("Invalid battery configuration")
    previous = existing_batteries.get(body.get("device_id"))
    default_charge = previous.charge_efficiency if previous else DEFAULT_NEW_CHARGE_EFFICIENCY
    default_discharge = (
        previous.discharge_efficiency if previous else DEFAULT_NEW_DISCHARGE_EFFICIENCY
    )
    return InstalledBattery(
        **{
            "charge_efficiency": default_charge,
            "discharge_efficiency": default_discharge,
            **body,
        }
    )


def document(settings):
    """Expose plain editable settings with an exact compare-and-set identity."""
    return {**settings.record(), "version": settings.version} if settings else None


def sources(settings):
    """Derive the required sensor roles once from physical configuration. Absent batteries require no SoC."""
    bindings = [
        {
            "key": "grid.power",
            "entity_id": settings.grid_power_entity,
            "quantity": "power",
            "multiplier": -1 if settings.grid_power_inverted else 1,
        }
    ]
    bindings.extend(
        {
            "key": f"grid.power.{index}",
            "entity_id": entity,
            "quantity": "power",
        }
        for index, entity in enumerate(settings.additional_grid_power_entities, start=1)
    )
    if settings.grid_export_entity:
        bindings.append(
            {
                "key": "grid.export_energy",
                "entity_id": settings.grid_export_entity,
                "quantity": "energy",
            }
        )
    bindings.extend(
        {"key": f"grid.export_energy.{index}", "entity_id": entity, "quantity": "energy"}
        for index, entity in enumerate(settings.additional_grid_export_entities, start=1)
    )
    for battery in settings.batteries:
        bindings.extend(
            [
                {
                    "key": f"battery.{battery.device_id}.soc",
                    "entity_id": battery.soc_entity,
                    "quantity": "soc",
                },
                {
                    "key": f"battery.{battery.device_id}.power",
                    "entity_id": battery.power_entity,
                    "quantity": "power",
                    "multiplier": -1 if battery.power_inverted else 1,
                },
            ]
        )
    return parse_configuration({"bindings": bindings}, revision=settings.version)


def _restore_active_installation(documents):
    """Admit only the settings whose canonical identity matches the active pointer."""
    pointer = "current.json"
    if not documents.exists(pointer):
        return None
    reference = documents.read(pointer)
    if (
        not isinstance(reference, str)
        or len(reference) != ARCHIVE_HASH_LENGTH
        or any(character not in "0123456789abcdef" for character in reference)
    ):
        raise ValueError("Invalid installation reference")
    settings = parse(documents.read(f"{reference}.json"))
    if settings.version != reference:
        raise ValueError("Installation evidence mismatch")
    return settings


def _calibration_binding_changed(battery, progress):
    """Require matching progress only for batteries with an enabled policy."""
    if not battery.calibration_enabled:
        return False
    if battery.device_id not in progress:
        return True
    return progress[battery.device_id]["definition"] != calibration_definition(battery)


class InstallationStore:
    """Archive immutable definitions before updating one durable active reference."""

    def __init__(self, documents):
        """Restore checked settings. Corruption is explicit and cannot become an empty installation."""
        self.documents = documents
        self.calibration = BatteryCalibration(documents)
        self.current, self.issue = None, None
        try:
            self.current = _restore_active_installation(documents)
        except (ValueError, TypeError, KeyError, OSError):
            self.current, self.issue = None, "installation_configuration_unreadable"
        if self.current and any(
            _calibration_binding_changed(battery, self.calibration.state)
            for battery in self.current.batteries
        ):
            self.calibration.issue = "battery_calibration_unreadable"

    def save(self, settings):
        """Persist a whole revision without rewriting any previous plan/configuration evidence."""
        self.install_configuration(settings, self.write_configuration(settings))

    def write_configuration(self, settings):
        """Persist settings and their calibration state for later installation."""
        if self.calibration.issue and any(
            battery.calibration_enabled for battery in settings.batteries
        ):
            raise OSError("Disable calibration before resetting unreadable progress")
        progress = self.calibration.configured(settings, datetime.now(UTC))
        with self.documents.transaction():
            body = document(settings)
            target = f"{settings.version}.json"
            if self.documents.exists(target):
                if self.documents.read(target) != json.loads(json.dumps(body)):
                    raise ValueError("Immutable installation evidence mismatch")
            else:
                self.documents.write(target, body)
            self.documents.write("current.json", settings.version)
            if progress != self.calibration.persisted or self.calibration.issue:
                self.calibration.write(progress)

        return progress

    def install_configuration(self, settings, progress):
        """Install settings and calibration state after their transaction commits."""
        self.current, self.issue = settings, None
        self.calibration.install(progress)
        self.calibration.issue = None

    def observe(self, report):
        """Persist measured calibration progress without changing immutable settings or old plans."""
        if self.current is not None:
            self.calibration.observe(self.current, report)
