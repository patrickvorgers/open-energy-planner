"""Validate bounded app-side HA metadata and Energy source membership without HA drivers."""

import hashlib
import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from math import isfinite
from uuid import NAMESPACE_URL, uuid4, uuid5

from open_energy_planner.demand.calculation.model import EnergyTerm
from open_energy_planner.home_assistant.catalogue_transfer import (
    CATALOGUE_REQUEST_BYTES,
    CatalogueTransfer,
)
from open_energy_planner.home_assistant.names import display_devices
from open_energy_planner.home_assistant.solar_panels import validate_panel_settings
from open_energy_planner.home_assistant.source_choices import SourceChoices
from open_energy_planner.installation.calculation.annual_estimate import annual_estimate
from open_energy_planner.installation.calculation.battery_efficiency import (
    LOOKBACK_DAYS,
    BatteryEvidenceBinding,
    battery_efficiency_estimates,
    exclusive_battery_meters,
)
from open_energy_planner.solar.wire import validate_configuration_suggestions

from ..demand.wire import parse_configuration as parse_demand
from ..installation.model import (
    MAX_BATTERY_NUMERIC_SETTING,
)

MAX_CATALOGUE_REQUEST_BYTES = CATALOGUE_REQUEST_BYTES
DEFAULT_ANNUAL_HOUSEHOLD_KWH = 3500
GENERATED_DEVICE_ID_HEX_LENGTH = 16
MAX_ENTITY_ID_LENGTH = 127
MAX_CATALOGUE_FIELD_LENGTH = 160
CATALOGUE_MAX_AGE_MINUTES = 15
CATALOGUE_REFRESH_REQUEST_SECONDS = 60
COUNTRY_BIDDING_AREA_HINTS = {
    "NL": "NL",
    "BE": "BE",
    "FR": "FR",
    "DE": "DE-LU",
    "LU": "DE-LU",
    "AT": "AT",
    "PL": "PL",
    "FI": "FI",
    "EE": "EE",
    "LV": "LV",
    "LT": "LT",
}
COUNTRY_BIDDING_AREA_OPTIONS = {
    **{country: (area,) for country, area in COUNTRY_BIDDING_AREA_HINTS.items()},
    "DK": ("DK1", "DK2"),
    "NO": ("NO1", "NO2", "NO3", "NO4", "NO5"),
    "SE": ("SE1", "SE2", "SE3", "SE4"),
    "IT": ("IT-NORD", "IT-CNOR", "IT-CSUD", "IT-SUD", "IT-CALA", "IT-SICI", "IT-SARD"),
}
BATTERY_ENERGY_FIELDS = ("soc_entity", "power_entity", "capacity_kwh", "charge_energy_entity")


def _valid_area(area):
    """Recognize one bounded area identity and display name."""
    return (
        isinstance(area, dict)
        and set(area) == {"id", "name"}
        and all(
            isinstance(value, str) and value.strip() and len(value) <= MAX_CATALOGUE_FIELD_LENGTH
            for value in area.values()
        )
    )


def _validate_catalogue_header(body):
    """Validate the catalogue envelope and optional location metadata."""
    if not isinstance(body, dict) or set(body) - {"country", "areas", "battery_history"} != {
        "entities",
        "suggestions",
        "timezone",
        "history",
    }:
        raise ValueError("Invalid HA catalogue")
    _validate_areas(body.get("areas", []))
    country = body.get("country")
    if country is not None and not _valid_country(country):
        raise ValueError("Invalid Home Assistant country")


def _validate_areas(areas):
    """Check each bounded area's shape before requiring distinct identities."""
    if not isinstance(areas, list) or not all(_valid_area(area) for area in areas):
        raise ValueError("Invalid Home Assistant areas")
    if len({area["id"] for area in areas}) != len(areas):
        raise ValueError("Invalid Home Assistant areas")


def _valid_country(value):
    """Recognize the two-letter country code accepted by the wire contract."""
    return isinstance(value, str) and len(value) == 2 and value.isascii() and value.isalpha()


def _validate_entities(entities):
    """Accept only permitted Home Assistant entity metadata."""
    if not isinstance(entities, list):
        raise TypeError("Expected setup entities")
    for entity in entities:
        if not isinstance(entity, dict) or set(entity) - {
            "device_name",
            "energy_name",
            "integration_id",
            "integration_name",
            "integration_domain",
            "integration_display_name",
            "device_entry_type",
            "area_id",
        } != {
            "entity_id",
            "name",
            "unit",
            "device_id",
            "device_class",
            "state_class",
        }:
            raise ValueError("Invalid setup entity")
        if any(
            not isinstance(value_item, str) or len(value_item) > MAX_CATALOGUE_FIELD_LENGTH
            for value_item in entity.values()
        ):
            raise ValueError("Invalid setup entity metadata")
        _validate_entity_registration(entity)
        if not entity["entity_id"].startswith(
            ("sensor.", "binary_sensor.", "water_heater.", "device_tracker.", "climate.")
        ):
            raise ValueError(
                "Only sensor, binary sensor, device tracker, water heater and climate metadata is supported"
            )


def _validate_entity_registration(entity):
    """Keep the integration type, configured account and device type coherent."""
    _validate_integration_type(entity)
    if "device_entry_type" in entity and entity["device_entry_type"] != "service":
        raise ValueError("Invalid setup entity metadata")
    _validate_integration_account(entity)


def _validate_integration_type(entity):
    """Keep the integration domain and display name available together."""
    has_domain = "integration_domain" in entity
    if has_domain != ("integration_display_name" in entity):
        raise ValueError("Invalid setup entity metadata")
    if has_domain and not all(
        entity[field].strip() for field in ("integration_domain", "integration_display_name")
    ):
        raise ValueError("Invalid setup entity metadata")


def _validate_integration_account(entity):
    """Require the configured account identity and name together."""
    has_account = "integration_id" in entity
    if has_account != ("integration_name" in entity):
        raise ValueError("Invalid setup entity metadata")
    if has_account and not entity["integration_id"].strip():
        raise ValueError("Invalid setup entity metadata")


def _validate_energy_consumers(consumers):
    """Validate unique Energy consumers and their optional upstream meters."""
    if not isinstance(consumers, list):
        raise TypeError("Invalid Energy consumers")
    identities = set()
    for consumer in consumers:
        if not isinstance(consumer, dict) or set(consumer) not in (
            {"entity_id", "upstream"},
            {"entity_id", "upstream", "power_entity"},
        ):
            raise ValueError("Invalid Energy consumer")
        EnergyTerm(consumer["entity_id"], 1)
        if consumer.get("power_entity") is not None:
            EnergyTerm(consumer["power_entity"], 1)
        if consumer["entity_id"] in identities:
            raise ValueError("Duplicate Energy consumer")
        identities.add(consumer["entity_id"])
        if consumer["upstream"] is not None:
            EnergyTerm(consumer["upstream"], 1)


def _validate_energy_grid(hints):
    """Check the grid channels and settlement roles against Energy terms."""
    if hints["energy_status"] == "ready" and "grid_power_entities" not in hints:
        raise ValueError("Ready Energy configuration requires its grid power channels")
    if "grid_power_entities" in hints:
        _validate_grid_power_channels(hints["grid_power_entities"])
    if "settlement" in hints:
        _validate_grid_settlement(hints["terms"], hints["settlement"])


def _valid_grid_power_channel(entity):
    """Recognize a bounded Home Assistant sensor identity."""
    return (
        isinstance(entity, str)
        and entity.startswith("sensor.")
        and len(entity) <= MAX_ENTITY_ID_LENGTH
    )


def _validate_grid_power_channels(powers):
    """Require a list of distinct power channels with the original sensor constraints."""
    if not isinstance(powers, list) or len(set(powers)) != len(powers):
        raise ValueError("Invalid grid power suggestions")
    if not all(_valid_grid_power_channel(entity) for entity in powers):
        raise ValueError("Invalid grid power suggestions")


def _validate_grid_settlement(energy_terms, roles):
    """Require distinct settlement meters with the matching sign in the Energy balance."""
    if not isinstance(roles, dict) or set(roles) != {"imports", "exports"}:
        raise ValueError("Invalid grid settlement roles")
    terms = {term["entity_id"]: term["sign"] for term in energy_terms}
    for role, sign in (("imports", 1), ("exports", -1)):
        meters = roles[role]
        _validate_settlement_meters(meters, terms, sign)


def _validate_settlement_meters(meters, terms, sign):
    """Check signed source membership before measuring identity duplicates."""
    message = "Invalid grid settlement bindings"
    if not isinstance(meters, list) or not all(
        _has_settlement_sign(meter, terms, sign) for meter in meters
    ):
        raise ValueError(message)
    if len(set(meters)) != len(meters):
        raise ValueError(message)


def _has_settlement_sign(meter, terms, sign):
    """Match the meter to its signed household energy term."""
    return isinstance(meter, str) and terms.get(meter) == sign


def _valid_battery_sensor(value):
    """Allow missing sensors and bounded entity identifiers in discovery hints."""
    return value is None or (isinstance(value, str) and len(value) <= MAX_ENTITY_ID_LENGTH)


def _valid_battery_capacity(value):
    """Require a finite, positive usable capacity when Home Assistant provides it."""
    return (
        type(value) in (int, float) and isfinite(value) and 0 < value <= MAX_BATTERY_NUMERIC_SETTING
    )


def _validate_battery_suggestion(battery):
    """Check the typed metadata and bounded capacity of a discovered battery."""
    if not isinstance(battery, dict) or set(battery) != {"energy_entity", *BATTERY_ENERGY_FIELDS}:
        raise ValueError("Invalid battery suggestion")
    if not all(
        _valid_battery_sensor(value) for key, value in battery.items() if key != "capacity_kwh"
    ):
        raise ValueError("Invalid battery suggestion")
    capacity = battery.get("capacity_kwh")
    if capacity is not None and not _valid_battery_capacity(capacity):
        raise ValueError("Invalid Energy battery capacity")


def _validate_ready_battery_balance(hints):
    """Require distinct supply meters and explicit charging demand in a ready balance."""
    meters = [
        *hints["solar_sources"],
        *[battery_item["energy_entity"] for battery_item in hints["batteries"]],
    ]
    positive = {
        energy_term["entity_id"] for energy_term in hints["terms"] if energy_term["sign"] == 1
    }
    negative = {term["entity_id"] for term in hints["terms"] if term["sign"] == -1}
    if any(
        battery.get("charge_energy_entity") is not None
        and battery["charge_energy_entity"] not in negative
        for battery in hints["batteries"]
    ):
        raise ValueError("Battery charging must be present in the household energy balance")
    if len(set(meters)) != len(meters) or any(
        meter_entity not in positive for meter_entity in meters
    ):
        raise ValueError(
            "Energy devices must identify distinct supply meters in the household balance"
        )


def _validate_energy_batteries(hints):
    """Check battery suggestions and their household balance membership."""
    if not isinstance(hints["batteries"], list):
        raise TypeError("Invalid battery suggestions")
    for battery in hints["batteries"]:
        _validate_battery_suggestion(battery)
    if hints["grid_export"] is not None and (
        not isinstance(hints["grid_export"], str)
        or len(hints["grid_export"]) > MAX_ENTITY_ID_LENGTH
    ):
        raise ValueError("Invalid grid export suggestion")
    if hints["energy_status"] == "ready":
        _validate_ready_battery_balance(hints)


def _valid_setup_sources(values):
    """Match the catalogue's bounded lists of suggested sensor names."""
    return isinstance(values, list) and all(
        isinstance(value, str) and len(value) <= MAX_CATALOGUE_FIELD_LENGTH for value in values
    )


def _validate_setup_suggestions(hints):
    """Check setup-facing fields before judging Energy readiness."""
    message = "Invalid setup suggestions"
    if not _valid_setup_sources(hints["soc"]):
        raise ValueError(message)
    if hints["grid_power"] is not None and not isinstance(hints["grid_power"], str):
        raise ValueError(message)
    if type(hints["solar"]) is not bool or not _valid_setup_sources(hints["solar_sources"]):
        raise ValueError(message)


def _validate_energy_hint_fields(hints):
    """Require the app's complete Energy suggestion schema."""
    if not isinstance(hints, dict) or set(hints) - {
        "settlement",
        "grid_power_entities",
        "consumers",
        "solar_configurations",
    } != {
        "terms",
        "soc",
        "grid_power",
        "solar",
        "solar_sources",
        "energy_status",
        "batteries",
        "grid_export",
    }:
        raise ValueError("Invalid Energy suggestions")


def _validate_energy_hints(hints, timezone):
    """Validate Energy suggestions in the order used by catalogue admission."""
    _validate_energy_hint_fields(hints)
    _validate_energy_consumers(hints.get("consumers", []))
    _validate_energy_grid(hints)
    # Reuse the domain parser for proposed AC energy channels. Never trust an arbitrary expression.
    parse_demand(
        {
            "timezone": timezone,
            "annual_kwh": DEFAULT_ANNUAL_HOUSEHOLD_KWH,
            "terms": hints["terms"],
            "exclusions": [],
        }
    )
    _validate_setup_suggestions(hints)
    _validate_energy_readiness(hints)
    _validate_energy_batteries(hints)
    _validate_primary_export(hints)


def _validate_energy_readiness(hints):
    """Require a recognized readiness state and completed measured balance together."""
    if hints["energy_status"] not in ("missing", "incomplete", "ready"):
        raise ValueError("Invalid Energy status")
    if (hints["energy_status"] == "ready") != bool(hints["terms"]):
        raise ValueError("Energy readiness requires a complete balance")


def _validate_primary_export(hints):
    """Require the primary grid export to match the first authorized Energy export."""
    if hints["energy_status"] != "ready" or "settlement" not in hints:
        return
    exports = hints["settlement"]["exports"]
    if hints["grid_export"] != (exports[0] if exports else None):
        raise ValueError("Primary grid export meter must match the Energy settlement order")


def _validate_installed_grid(configuration, hints):
    """Compare installed grid channels and export order with current Energy authority."""
    if "grid_power_entities" not in hints:
        return
    powers = hints["grid_power_entities"]
    if (
        not powers
        or [
            configuration.grid_power_entity,
            *configuration.additional_grid_power_entities,
        ]
        != powers
        or configuration.grid_power_inverted
    ):
        raise ValueError(
            "Configure grid power in the Home Assistant Energy dashboard. The normalized sensors are used without additional inversion"
        )
    if configuration.grid_export_entity != hints["grid_export"]:
        raise ValueError("Grid export meters are managed in the Home Assistant Energy dashboard")
    if (
        list(configuration.additional_grid_export_entities)
        != hints.get("settlement", {}).get("exports", [])[1:]
    ):
        raise ValueError("Grid export meters are managed in the Home Assistant Energy dashboard")


def _validate_installed_batteries(batteries, hints):
    """Require each bound battery to follow the exact Energy-owned settings."""
    for battery in batteries:
        hint = next(
            (item for item in hints["batteries"] if item["energy_entity"] == battery.energy_entity),
            None,
        )
        if hint is not None and "capacity_kwh" in hint:
            _validate_energy_owned_battery(battery, hint)


def _validate_energy_owned_battery(battery, hint):
    """Reject absent or changed Energy-owned fields before checking power direction."""
    for key in BATTERY_ENERGY_FIELDS:
        if hint.get(key) is None:
            raise ValueError(f"Configure battery {key} in the Home Assistant Energy dashboard")
        if getattr(battery, key) != hint[key]:
            raise ValueError(
                "Battery meters, SoC, power and capacity are managed in the Home Assistant Energy dashboard"
            )
    if battery.power_inverted:
        raise ValueError(
            "Battery power direction is managed in the Home Assistant Energy dashboard"
        )


def _public_catalogue(body):
    """Keep the received metadata object unless it contains transient battery evidence."""
    if "battery_history" not in body:
        return body
    metadata = body.copy()
    del metadata["battery_history"]
    return metadata


def _signed_energy_sources(hints):
    """Compare Energy authority independently of the order of its terms."""
    return {(term["entity_id"], term["sign"]) for term in hints["terms"]}


def _battery_evidence_bindings(hints) -> tuple[BatteryEvidenceBinding, ...]:
    """Map validated Energy suggestion keys to the calculation input."""
    return tuple(
        BatteryEvidenceBinding(
            discharge_meter=battery["energy_entity"],
            charge_meter=battery["charge_energy_entity"],
            soc_sensor=battery["soc_entity"],
            capacity_kwh=battery["capacity_kwh"],
        )
        for battery in hints["batteries"]
    )


def _exclusive_evidence_bindings(hints):
    """Keep only bindings with independently assigned charge and discharge energy."""
    bindings = _battery_evidence_bindings(hints)
    exclusive = exclusive_battery_meters(bindings)
    return {
        binding.discharge_meter: binding
        for binding in bindings
        if binding.discharge_meter in exclusive
    }


class HACatalogue:
    """Keep bounded metadata and compact setup statistics in memory, separate from forecast training evidence."""

    def __init__(self):
        """Start explicitly without HA discovery rather than inventing entities."""
        self.value = None
        self.updated = None
        self.confirmed = None
        self.revision = None
        self.requested = None
        self._refresh_started = None
        self.refresh_failed = False
        self.battery_efficiencies = {}
        self.transfer = CatalogueTransfer()
        self.choices = SourceChoices()

    def receive_page(self, body, now):
        """Keep bounded discovery fragments private until their complete snapshot is assembled."""
        return self.transfer.receive(body, now)

    def receive(self, body, now):
        """Validate typed sensor metadata, Energy readiness and compact sum endpoints, excluding arbitrary HA attributes."""
        _validate_catalogue_header(body)
        _validate_entities(body["entities"])
        hints = body["suggestions"]
        _validate_energy_hints(hints, body["timezone"])
        annual_estimate(hints["terms"], body["history"])
        efficiencies = self._accept_battery_evidence(body, hints, now)
        validate_configuration_suggestions(
            hints.get("solar_configurations", []), hints["solar_sources"]
        )
        self.value = _public_catalogue(body)
        self.updated = now
        self.battery_efficiencies = efficiencies
        self.confirmed = now
        self.revision = hashlib.sha256(
            json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        ).hexdigest()
        self.requested = None
        self._refresh_started = None
        self.refresh_failed = False

    def _accept_battery_evidence(self, body, hints, now):
        """Keep estimates only while the authoritative balance and their bindings still match."""
        if "battery_history" in body:
            return battery_efficiency_estimates(
                body["battery_history"],
                _battery_evidence_bindings(hints),
                now,
                estimate=hints["energy_status"] == "ready",
            )
        if hints["energy_status"] != "ready":
            return {}
        if self.value is None:
            return {}
        previous = self.value["suggestions"]
        if previous["energy_status"] != "ready" or _signed_energy_sources(
            previous
        ) != _signed_energy_sources(hints):
            return {}
        previous_bindings = _exclusive_evidence_bindings(previous)
        current_bindings = _exclusive_evidence_bindings(hints)
        return {
            meter: summary
            for meter, summary in self.current_battery_efficiencies(now).items()
            if meter in current_bindings and current_bindings[meter] == previous_bindings.get(meter)
        }

    def current_battery_efficiencies(self, now):
        """Expose only summaries whose original evidence is still within the review window."""
        cutoff = now - timedelta(days=LOOKBACK_DAYS)
        return {
            meter: summary
            for meter, summary in self.battery_efficiencies.items()
            if datetime.fromisoformat(summary["start"]) >= cutoff
        }

    def confirm(self, revision, now):
        """Confirm an unchanged published revision without relabelling its original publication time.

        Only the authenticated HA peer calls this while its event watch is
        healthy and unchanged. Unknown revisions or pending partial
        transfers cannot extend freshness. This performs no reconciliation.
        """
        if not self._matches_published_revision(revision) or self.transfer.pending is not None:
            raise ValueError("Catalogue confirmation does not match published sources")
        self.confirmed = now

    def _matches_published_revision(self, revision):
        """Recognize only the complete currently published revision."""
        return self.value is not None and isinstance(revision, str) and revision == self.revision

    def _expire_refresh(self, now):
        """Permit a new explicit retry if an offline peer or lost failure reply leaves a request pending."""
        if (
            self.requested is not None
            and self._refresh_started is not None
            and now - self._refresh_started >= timedelta(seconds=CATALOGUE_REFRESH_REQUEST_SECONDS)
        ):
            self.requested = None
            self._refresh_started = None
            self.refresh_failed = True

    def request_refresh(self, now=None):
        """Coalesce pending requests and permit a fresh explicit retry after a reported failure."""
        now = now or datetime.now(UTC)
        self._expire_refresh(now)
        if self.requested is None:
            self.requested = str(uuid4())
            self._refresh_started = now
            self.refresh_failed = False
        return self.requested

    def fail_refresh(self, identifier):
        """Mark only the still-current explicit request unconfirmed, preserving all usable data."""
        if (
            not isinstance(identifier, str)
            or self.requested is None
            or identifier != self.requested
        ):
            raise ValueError("Source refresh request no longer matches")
        self.requested = None
        self._refresh_started = None
        self.refresh_failed = True

    def refresh_status(self, now=None):
        """Expose compact request progress and publication provenance without returning the catalogue."""
        self._expire_refresh(now or datetime.now(UTC))
        return {
            "id": self.requested,
            "pending": self.requested is not None,
            "failed": self.refresh_failed,
            "revision": self.revision,
            "published_at": self.updated.isoformat() if self.updated else None,
            "confirmed_at": self.confirmed.isoformat() if self.confirmed else None,
        }

    def current(self, now):
        """Expose missing/stale discovery explicitly so setup cannot silently use an unknown HA configuration."""
        self._expire_refresh(now)
        return {
            "data": self.value,
            "stale": self.confirmed is None
            or now - self.confirmed > timedelta(minutes=CATALOGUE_MAX_AGE_MINUTES),
            "refresh_pending": self.requested is not None,
        }

    def validate_panel_settings(self, candidate, current, now):
        """Keep write-time panel ownership consistent with the same discovery used for reconciliation."""
        validate_panel_settings(candidate, current, self.current(now))

    def validate_membership(self, kind, configuration):
        """Reject independent device membership once HA has supplied its authoritative Energy sources."""
        if self.value is None:
            return
        hints = self.value["suggestions"]
        if hints["energy_status"] != "ready":
            raise ValueError("Complete the Home Assistant Energy dashboard first")
        if kind == "solar":
            actual = [source_item.entity_id for source_item in configuration.sources]
            expected = hints["solar_sources"]
        elif kind == "demand":
            if configuration.timezone != self.value["timezone"]:
                raise ValueError("Timezone is managed in the Home Assistant installation settings")
            actual = [
                (energy_term.entity_id, energy_term.sign) for energy_term in configuration.terms
            ]
            expected = [
                (energy_term["entity_id"], energy_term["sign"]) for energy_term in hints["terms"]
            ]
        else:
            actual = [battery_item.energy_entity for battery_item in configuration.batteries]
            expected = [battery_item["energy_entity"] for battery_item in hints["batteries"]]
            _validate_installed_grid(configuration, hints)
            _validate_installed_batteries(configuration.batteries, hints)
        if len(actual) != len(expected) or set(actual) != set(expected):
            raise ValueError("Device membership is managed in the Home Assistant Energy dashboard")

    def configuration_issue(self, installation, solar, demand, *, required=False):
        """Block planning against a known different Energy installation without deleting historical settings."""
        if self.value is None:
            return "waiting_for_energy_configuration" if required else None
        if installation is None and not required:
            return None
        try:
            self._validate_installed_configuration(installation, solar, demand)
        except ValueError:
            return "energy_configuration_changed"
        return None

    def _validate_installed_configuration(self, installation, solar, demand):
        """Compare complete saved settings to the current Energy source catalogue."""
        if any(configuration is None for configuration in (installation, solar, demand)):
            raise ValueError("Setup required")
        self.validate_membership("installation", installation)
        self.validate_membership("solar", solar)
        terms = [asdict(energy_term) for energy_term in demand.terms]
        if terms != self.value["suggestions"]["terms"]:
            raise ValueError("Household balance changed")

    def devices(self, configured):
        """Project Energy membership immediately. Missing ratings remain explicit setup-required devices."""
        if self.value is None:
            return configured
        hints = self.value["suggestions"]
        if hints["energy_status"] != "ready":
            return display_devices(configured, self.value)
        energy_devices = (
            ("solar", hints["solar_sources"]),
            ("battery", [battery["energy_entity"] for battery in hints["batteries"]]),
        )
        result = [
            _energy_device(configured, kind, entity)
            for kind, entities in energy_devices
            for entity in entities
        ]
        return display_devices(result, self.value)


def _energy_device(configured, kind, entity):
    """Keep an installed Energy binding or project its stable setup-only identity."""
    saved = next(
        (
            device
            for device in configured or []
            if device["kind"] == kind and device.get("energy_entity") == entity
        ),
        None,
    )
    return saved or {
        "id": kind + "_" + uuid5(NAMESPACE_URL, entity).hex[:GENERATED_DEVICE_ID_HEX_LENGTH],
        "kind": kind,
        "name": entity,
        "energy_entity": entity,
        "configured": False,
        "can_curtail": False,
    }
