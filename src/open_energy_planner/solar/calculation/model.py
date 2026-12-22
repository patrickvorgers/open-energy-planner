"""Immutable solar installation, weather and forecast contracts without library objects."""

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from dataclasses import field as dataclass_field
from datetime import UTC, datetime
from enum import StrEnum
from functools import cached_property
from math import isfinite

from open_energy_planner.core.electrical import normalize_phase
from open_energy_planner.installation.location import SiteLocation
from open_energy_planner.planning_policy import planning_grid
from open_energy_planner.prices.model import aware

from .inverter_efficiency import InverterStage, interpolate_power, normalize_stages, power_points

DEFAULT_PANEL_TILT_DEGREES = 30
MAX_SOLAR_POWER_W = 10000000.0
MAX_SOLAR_ENERGY_KWH = 10000000.0
MAX_PANEL_TILT_DEGREES = 90
DEFAULT_INVERTER_EFFICIENCY = 0.96
MIN_INVERTER_EFFICIENCY = 0.5
MIN_POSITIVE_SOLAR_SETTING = 1e-09
MAX_PANEL_AZIMUTH_DEGREES = 360
CAPACITY_TOLERANCE_W = 1e-06
MAX_PANEL_NAME_LENGTH = 200
ORIENTATION_AZIMUTHS = {
    "north": (0,),
    "east": (90,),
    "south": (180,),
    "west": (270,),
    "east-west": (90, 270),
}


def version(value):
    """Hash normalized immutable evidence without storing mutable current pointers in plans."""
    return hashlib.sha256(json.dumps(value, default=str, sort_keys=True).encode()).hexdigest()


def number(value, lower, upper):
    """Require bounded finite physical values, rejecting booleans and missing quantities."""
    if type(value) not in (int, float) or not lower <= value <= upper or not isfinite(value):
        raise ValueError("Invalid solar quantity")


def identity(value):
    """Require bounded stable installation identities usable in persisted source mappings."""
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", value):
        raise ValueError("Invalid solar identity")


@dataclass(frozen=True)
class SolarPanel:
    """One independently oriented plane behind a production meter, in Wp and degrees."""

    panel_id: str
    capacity_w: float
    azimuth: float
    tilt: float
    name: str = ""

    def __post_init__(self):
        """Keep exact geometry and a stable plane identity without inferring electrical wiring."""
        identity(self.panel_id)
        if not isinstance(self.name, str) or len(self.name) > MAX_PANEL_NAME_LENGTH:
            raise ValueError("Invalid solar panel name")
        number(self.capacity_w, MIN_POSITIVE_SOLAR_SETTING, MAX_SOLAR_POWER_W)
        number(self.azimuth, 0, MAX_PANEL_AZIMUTH_DEGREES)
        number(self.tilt, 0, MAX_PANEL_TILT_DEGREES)
        for field in ("capacity_w", "azimuth", "tilt"):
            object.__setattr__(self, field, float(getattr(self, field)))


def _has_distinct_panels(panels: tuple[SolarPanel, ...]) -> bool:
    """Check a panel collection before reading any panel fields."""
    return (
        isinstance(panels, tuple)
        and all(isinstance(panel, SolarPanel) for panel in panels)
        and len({panel.panel_id for panel in panels}) == len(panels)
    )


@dataclass(frozen=True)
class SolarImport:
    """Accepted read-only HA panel configuration retained in immutable OEP provenance."""

    adapter: str
    entry_id: str
    panels: tuple[SolarPanel, ...]
    inverter_limit_w: float | None = None

    def __post_init__(self):
        """Validate bounded provider-neutral provenance without retaining any credentials."""
        identity(self.adapter)
        identity(self.entry_id)
        if not _has_distinct_panels(self.panels) or not self.panels:
            raise ValueError("Invalid imported solar panels")
        if self.inverter_limit_w is not None:
            number(self.inverter_limit_w, 1, MAX_SOLAR_POWER_W)
            object.__setattr__(self, "inverter_limit_w", float(self.inverter_limit_w))


class ForecastSource(StrEnum):
    """Stable solar source choices shared by settings, selection and archived decisions."""

    AUTOMATIC = "automatic"
    PVWATTS = "pvwatts"
    HOME_ASSISTANT = "ha"
    ML = "ml"


@dataclass(frozen=True)
class SolarSource:
    """Pure PV production array/group from HA Energy. Wp is panel DC rating, not inverter AC rating."""

    source_id: str
    entity_id: str
    inverter_id: str
    capacity_w: float
    orientation: str
    tilt: float = DEFAULT_PANEL_TILT_DEGREES
    measurement_boundary: str = "ac"
    can_curtail: bool = False
    panels: tuple[SolarPanel, ...] = ()
    ha_imports: tuple[SolarImport, ...] = ()
    forecast_source: ForecastSource = ForecastSource.AUTOMATIC
    unrestricted_history_start: str | None = None
    unrestricted_history_end: str | None = None
    learning_start: str | None = None
    curtailment_entity_id: str | None = None
    manual_panel_settings: bool = False

    def __post_init__(self):
        """Validate minimum inputs and make default tilt and measurement boundary explicit."""
        identity(self.source_id)
        identity(self.inverter_id)
        self._validate_source_entities()
        number(self.capacity_w, 1, MAX_SOLAR_POWER_W)
        number(self.tilt, 0, MAX_PANEL_TILT_DEGREES)
        if self.orientation not in ("north", "east", "south", "west", "east-west"):
            raise ValueError("Unsupported approximate orientation")
        if self.measurement_boundary not in ("ac", "dc") or type(self.can_curtail) is not bool:
            raise ValueError("Invalid solar measurement/control boundary")
        self._normalize_history_period()
        self._normalize_learning_start()
        object.__setattr__(self, "forecast_source", ForecastSource(self.forecast_source))
        object.__setattr__(self, "capacity_w", float(self.capacity_w))
        object.__setattr__(self, "tilt", float(self.tilt))
        self._validate_panel_configuration()

    def _validate_source_entities(self):
        """Check source and curtailment identities before admitting physical settings."""
        if self.curtailment_entity_id is not None and (
            not isinstance(self.curtailment_entity_id, str)
            or not re.fullmatch(
                r"(?:binary_sensor|sensor)\.[a-z0-9_]{1,120}", self.curtailment_entity_id
            )
        ):
            raise ValueError("Solar curtailment feedback requires a sensor")
        if not isinstance(self.entity_id, str) or not re.fullmatch(
            r"sensor\.[a-z0-9_]{1,120}", self.entity_id
        ):
            raise ValueError("Solar production requires a sensor")

    def _normalize_history_period(self):
        """Require a complete positive interval for independently unrestricted production."""
        if (self.unrestricted_history_start is None) != (self.unrestricted_history_end is None):
            raise ValueError("Confirm both unrestricted history boundaries")
        if self.unrestricted_history_start is not None:
            try:
                start = aware(datetime.fromisoformat(self.unrestricted_history_start))
                end = aware(datetime.fromisoformat(self.unrestricted_history_end))
            except (TypeError, ValueError):
                raise ValueError("Invalid unrestricted history period") from None
            if start >= end:
                raise ValueError("Unrestricted history must have a positive duration")
            object.__setattr__(self, "unrestricted_history_start", start.isoformat())
            object.__setattr__(self, "unrestricted_history_end", end.isoformat())

    def _normalize_learning_start(self):
        """Normalize an optional beginning of model training to its UTC instant."""
        if self.learning_start is not None:
            try:
                learning_start = aware(datetime.fromisoformat(self.learning_start)).astimezone(UTC)
            except (TypeError, ValueError):
                raise ValueError("Invalid solar learning start") from None
            object.__setattr__(self, "learning_start", learning_start.isoformat())

    def _validate_panel_configuration(self):
        """Validate edited geometry and read-only provider evidence independently."""
        if not _has_distinct_panels(self.panels):
            raise ValueError("Invalid solar panel geometry")
        if (
            self.panels
            and abs(sum(panel.capacity_w for panel in self.panels) - self.capacity_w)
            > CAPACITY_TOLERANCE_W
        ):
            raise ValueError("Solar panel capacities must equal their metered group capacity")
        if type(self.manual_panel_settings) is not bool or (
            self.manual_panel_settings and self.ha_imports
        ):
            raise ValueError("Invalid manual solar panel settings")
        self._validate_import_provenance()

    def _validate_import_provenance(self):
        """Keep provider identities unique inside one retained source."""
        if (
            not isinstance(self.ha_imports, tuple)
            or any(not isinstance(provider, SolarImport) for provider in self.ha_imports)
            or len({(provider.adapter, provider.entry_id) for provider in self.ha_imports})
            != len(self.ha_imports)
        ):
            raise ValueError("Invalid solar import provenance")

    @property
    def geometry(self):
        """Use exact planes when supplied, otherwise preserve the declared coarse manual orientation."""
        if self.panels:
            return self.panels
        azimuths = ORIENTATION_AZIMUTHS[self.orientation]
        return tuple(
            SolarPanel(str(index), self.capacity_w / len(azimuths), azimuth, self.tilt)
            for index, azimuth in enumerate(azimuths)
        )


@dataclass(frozen=True)
class SolarInverter:
    """Shared inverter rating and declared conversion, independent of hardware brands."""

    inverter_id: str
    ac_limit_w: float
    efficiency: float = DEFAULT_INVERTER_EFFICIENCY
    hybrid: bool = False
    charge_stages: tuple[InverterStage, ...] = ()
    discharge_stages: tuple[InverterStage, ...] = ()
    phase: str = ""

    def __post_init__(self):
        """Keep shared AC limits hard and reject unsupported efficiency assumptions."""
        identity(self.inverter_id)
        number(self.ac_limit_w, 1, MAX_SOLAR_POWER_W)
        number(self.efficiency, MIN_INVERTER_EFFICIENCY, 1)
        if type(self.hybrid) is not bool:
            raise ValueError("Invalid hybrid flag")
        object.__setattr__(self, "ac_limit_w", float(self.ac_limit_w))
        object.__setattr__(self, "efficiency", float(self.efficiency))
        object.__setattr__(self, "phase", normalize_phase(self.phase))
        for name, charging in (("charge_stages", True), ("discharge_stages", False)):
            stages = normalize_stages(
                getattr(self, name),
                self.ac_limit_w,
                MIN_INVERTER_EFFICIENCY,
                require_full_rating=self.hybrid,
            )
            power_points(stages, charging)
            object.__setattr__(self, name, stages)

    def conversion_limit(self, *, charging):
        """Return the directional AC endpoint in watts."""
        stages = self.charge_stages if charging else self.discharge_stages
        return stages[-1].power_w if stages else self.ac_limit_w

    def conversion_points(self, *, charging):
        """Return AC and DC watts for the explicit curve or the rated fixed-efficiency fallback."""
        stages = self.charge_stages if charging else self.discharge_stages
        return power_points(stages or (InverterStage(self.ac_limit_w, self.efficiency),), charging)

    def dc_energy(self, ac_kwh, interval_hours, *, charging):
        """Convert AC-side interval energy to DC on the configured direction curve."""
        stages = self.charge_stages if charging else self.discharge_stages
        if not stages:
            return ac_kwh * self.efficiency if charging else ac_kwh / self.efficiency
        factor = interval_hours / 1000
        return (
            interpolate_power(self.conversion_points(charging=charging), ac_kwh / factor) * factor
        )

    def ac_input(self, dc_kwh, interval_hours):
        """Return the AC input required for the requested DC charge energy."""
        if not self.charge_stages:
            return dc_kwh / self.efficiency
        factor = interval_hours / 1000
        return (
            interpolate_power(self.conversion_points(charging=True), dc_kwh / factor, reverse=True)
            * factor
        )

    def ac_output(self, dc_kwh, interval_hours):
        """Convert DC bus energy to AC output capped at the inverter rating."""
        factor = interval_hours / 1000
        if not self.discharge_stages:
            return min(dc_kwh * self.efficiency, self.ac_limit_w * factor)
        return (
            interpolate_power(
                self.conversion_points(charging=False), dc_kwh / factor, reverse=True, clip=True
            )
            * factor
        )

    def record(self):
        """Omit unused curves from exact source identity and legacy settings records."""
        body = asdict(self)
        for key in ("charge_stages", "discharge_stages", "phase"):
            if not body[key]:
                del body[key]
        return body


@dataclass(frozen=True)
class SolarConfiguration:
    """App-owned disjoint PV sources and inverter links. An empty tuple explicitly means no PV."""

    sources: tuple[SolarSource, ...]
    inverters: tuple[SolarInverter, ...]

    def __post_init__(self):
        """Require unique meters/IDs and referenced inverter instances."""
        self._validate_members()
        self._validate_inverter_references()
        for values in (
            [source.source_id for source in self.sources],
            [source.entity_id for source in self.sources],
        ):
            if len(set(values)) != len(values):
                raise ValueError("Duplicated solar source or measurement")

    def _validate_members(self):
        """Require immutable, typed collections before validating the installation links."""
        if not isinstance(self.sources, tuple) or not isinstance(self.inverters, tuple):
            raise TypeError("Expected immutable solar configuration")
        if any(not isinstance(source, SolarSource) for source in self.sources) or any(
            not isinstance(inverter, SolarInverter) for inverter in self.inverters
        ):
            raise TypeError("Expected typed solar instances")

    def _validate_inverter_references(self):
        """Require one inverter definition for each distinct referenced converter."""
        ids = {inverter.inverter_id for inverter in self.inverters}
        if len(ids) != len(self.inverters) or ids != {
            source.inverter_id for source in self.sources
        }:
            raise ValueError("Inverter references must match configured sources")

    @cached_property
    def version(self):
        """Bind output, learned parameters and history requests to exact source definitions."""
        body = asdict(self)
        body["inverters"] = tuple(inverter.record() for inverter in self.inverters)
        for source in body["sources"]:
            _omit_default_source_version_fields(source)
        return version(body)


def _omit_default_source_version_fields(source):
    """Preserve the canonical identity of configurations saved before optional fields."""
    for group in (source, *source["ha_imports"]):
        for panel in group["panels"]:
            if not panel["name"]:
                panel.pop("name")
    for field in (
        "panels",
        "ha_imports",
        "unrestricted_history_start",
        "unrestricted_history_end",
        "learning_start",
        "curtailment_entity_id",
        "manual_panel_settings",
    ):
        if not source[field]:
            source.pop(field)
    if source["forecast_source"] == ForecastSource.AUTOMATIC:
        source.pop("forecast_source")


@dataclass(frozen=True)
class SolarEnergy:
    """One source's interval energy: available panel DC and standalone-equivalent AC in kWh."""

    source_id: str
    start: datetime
    duration_h: float
    dc_kwh: float
    ac_kwh: float

    def __post_init__(self):
        """Keep finite nonnegative energies and explicit interval boundaries."""
        identity(self.source_id)
        object.__setattr__(self, "start", aware(self.start))
        number(self.duration_h, MIN_POSITIVE_SOLAR_SETTING, 1)
        number(self.dc_kwh, 0, MAX_SOLAR_ENERGY_KWH)
        number(self.ac_kwh, 0, MAX_SOLAR_ENERGY_KWH)


@dataclass(frozen=True)
class SolarForecast:
    """Exact per-source forecast and provenance. Hourly weather projection is not native quarter detail."""

    configuration_version: str
    location: SiteLocation
    issued_at: datetime
    weather_version: str
    energies: tuple[SolarEnergy, ...]
    model: str = "pvwatts-v2"
    quality: str = "provisional"
    calibration_versions: tuple[str, ...] = ()
    valid_until: datetime | None = None
    checked_at: datetime | None = dataclass_field(default=None, compare=False)

    @property
    def freshness_at(self):
        """Use runtime validation time without changing archived issuance."""
        return self.checked_at if self.checked_at is not None else self.issued_at

    @cached_property
    def version(self):
        """Identify immutable forecast values and provenance independently of live validation."""
        body = asdict(self)
        del body["checked_at"]
        return version(body)


def horizon(now):
    """Build the shared UTC planning grid from the central horizon and resolution policy."""
    return planning_grid(aware(now))
