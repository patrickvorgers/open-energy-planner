"""Strict local solar API serialization. No provider or native modeling objects."""

import json
from contextlib import nullcontext
from dataclasses import asdict, fields
from datetime import datetime

from open_energy_planner.solar.calculation.model import (
    MAX_SOLAR_POWER_W,
    SolarConfiguration,
    SolarImport,
    SolarInverter,
    SolarPanel,
    SolarSource,
)


def parse_configuration(body, *, record_context=None):
    """Read explicit source and shared inverter lists, rejecting unknown configuration fields."""
    if not isinstance(body, dict) or set(body) - {
        "sources",
        "inverters",
        "expected_version",
        "version",
    }:
        raise ValueError("Invalid solar configuration")
    sources, inverters = body["sources"], body["inverters"]
    if not isinstance(sources, list) or not isinstance(inverters, list):
        raise TypeError("Expected solar source and inverter lists")
    return SolarConfiguration(
        _parse_settings_records(sources, "solar", parse_source, record_context),
        _parse_settings_records(inverters, "solar_inverter", _parse_inverter, record_context),
    )


def _parse_inverter(inverter):
    """Construct an inverter and validate its rating and conversion stages."""
    return SolarInverter(**inverter)


def _parse_settings_records(records, kind, parse, record_context):
    """Parse records in order, with an optional context factory for each row.

    The factory receives the record kind and raw row so setup can attach field
    ownership to validation errors. Other callers retain the original exceptions.
    """
    result = []
    for record in records:
        with record_context(kind, record) if record_context else nullcontext():
            result.append(parse(record))
    return tuple(result)


def validate_configuration_dates(configuration, now):
    """Reject learning and historical production dates beyond the current instant."""
    for source in configuration.sources:
        validate_source_dates(source, now)


def validate_source_dates(source, now):
    """Validate the dates for one metered solar source."""
    if (
        source.unrestricted_history_end is not None
        and datetime.fromisoformat(source.unrestricted_history_end) > now
    ):
        raise ValueError("Historical production confirmation cannot cover the future")
    if source.learning_start is not None and datetime.fromisoformat(source.learning_start) > now:
        raise ValueError("Solar learning start cannot be in the future")


def parse_import(body):
    """Decode the original credential-free adapter snapshot with exact per-plane geometry."""
    if not isinstance(body, dict):
        raise TypeError("Expected solar import configuration")
    return SolarImport(**{**body, "panels": parse_panels(body["panels"])})


def parse_panels(body):
    """Require a panel list or tuple before constructing independently validated geometry."""
    if not isinstance(body, (list, tuple)):
        raise TypeError("Expected solar panel list or tuple")
    return tuple(SolarPanel(**panel) for panel in body)


def parse_source(body):
    """Decode editable planes separately from their original HA import provenance."""
    if not isinstance(body, dict):
        raise TypeError("Expected solar source configuration")
    providers = body.get("ha_imports", ())
    if not isinstance(providers, (list, tuple)):
        raise TypeError("Expected solar import list or tuple")
    return SolarSource(
        **{
            **body,
            "panels": parse_panels(body.get("panels", ())),
            "ha_imports": tuple(parse_import(provider) for provider in providers),
        }
    )


def _suggestion_meter(group, meters):
    """Validate the group shape before reading its authorized Energy meter."""
    if not isinstance(group, dict) or set(group) != {"entity_id", "providers", "issue"}:
        raise ValueError("Invalid solar configuration suggestion")
    entity = group["entity_id"]
    if not isinstance(entity, str) or entity not in meters:
        raise ValueError("Solar configuration suggestion does not match Energy")
    return entity


def validate_configuration_suggestions(body, meters):
    """Validate provider-neutral import shape, identity and capacity against Energy meters."""
    if not isinstance(body, list):
        raise TypeError("Expected solar configuration suggestion list")
    seen = set()
    assigned = set()
    for group in body:
        entity = _suggestion_meter(group, meters)
        if entity in seen:
            raise ValueError("Solar configuration suggestion does not match Energy")
        seen.add(entity)
        imports = _suggestion_imports(group)
        identities = {(provider.adapter, provider.entry_id) for provider in imports}
        if identities & assigned:
            raise ValueError("Solar provider assigned to multiple meters")
        if len(identities) != len(imports):
            raise ValueError("Invalid solar configuration group")
        _validate_suggestion_planes(imports)
        assigned.update(identities)


def _suggestion_imports(group):
    """Read imports only when the meter confirms that provider configuration is available."""
    providers = group["providers"]
    if not isinstance(providers, list):
        raise TypeError("Invalid solar configuration providers")
    issue = group["issue"]
    if issue not in (
        None,
        "solar_configuration_not_available",
        "solar_configuration_incomplete",
        "solar_configuration_unsupported",
        "solar_configuration_ambiguous",
    ) or (issue is not None and providers):
        raise ValueError("Invalid solar configuration availability")
    if not providers and issue is None:
        raise ValueError("Solar configuration is not confirmed available")
    return tuple(parse_import(provider) for provider in providers)


def _validate_suggestion_planes(imports):
    """Check combined provider geometry against the limits of a single Energy meter group."""
    panels = tuple(panel for provider in imports for panel in provider.panels)
    if sum(panel.capacity_w for panel in panels) > MAX_SOLAR_POWER_W:
        raise ValueError("Imported solar capacity exceeds installation bounds")
    if len({panel.panel_id for panel in panels}) != len(panels):
        raise ValueError("Duplicated imported solar plane")


def document(value):
    """Detach dataclasses into JSON-compatible evidence, retaining explicit dates and versions."""
    body = value.record() if isinstance(value, SolarInverter) else asdict(value)
    if isinstance(value, SolarConfiguration):
        body["inverters"] = [inverter.record() for inverter in value.inverters]
    return json.loads(json.dumps(body, default=str, allow_nan=False))


def _omit_empty_source_fields(source):
    """Keep absent date and panel-name defaults outside the canonical document."""
    for field in (
        "unrestricted_history_start",
        "unrestricted_history_end",
        "learning_start",
        "curtailment_entity_id",
    ):
        if source[field] is None:
            source.pop(field)
    for group in (source, *source["ha_imports"]):
        for panel in group["panels"]:
            if not panel["name"]:
                panel.pop("name")


def configuration_document(value):
    """Return an editable settings document with its compare-and-set version."""
    if value is None:
        return None
    body = document(value)
    for source in body["sources"]:
        _omit_empty_source_fields(source)
    return {**body, "version": value.version}


def forecast_document(value, *, series=True):
    """Expose the exact forecast and provenance, including its immutable archive reference."""
    if value is None:
        return None
    if series:
        body = document(value)
        del body["checked_at"]
        return {**body, "version": value.version}
    metadata = {
        field.name: getattr(value, field.name)
        for field in fields(value)
        if field.name not in {"energies", "checked_at"}
    }
    metadata["location"] = document(value.location)
    return {**json.loads(json.dumps(metadata, default=str)), "version": value.version}
