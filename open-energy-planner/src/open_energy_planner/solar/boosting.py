"""Bounded per-source CPU learning with chronological validation and retained cleaning evidence."""

import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum
from functools import cached_property, lru_cache
from importlib.metadata import version as distribution_version
from itertools import pairwise
from math import cos, fsum, isfinite, pi, sin
from statistics import median, quantiles
from types import MappingProxyType

import numpy as np

from open_energy_planner.core.units import MINUTES_PER_HOUR
from open_energy_planner.planning_policy import FINE_INTERVAL_MINUTES, PLANNING_HORIZON_HOURS
from open_energy_planner.prices.model import aware
from open_energy_planner.solar.backtest import HistoricalForecastAssessment
from open_energy_planner.solar.calculation.model import (
    MAX_SOLAR_ENERGY_KWH,
    SolarSource,
    identity,
    number,
    version,
)
from open_energy_planner.solar.curtailment import CurtailmentHistory
from open_energy_planner.solar.learning import (
    MIN_CALIBRATION_SAMPLES,
    TrainingExclusion,
    learning_interval,
    unrestricted_interval,
)
from open_energy_planner.solar.model_policy import MIN_ABSOLUTE_GAIN_KWH, MIN_RELATIVE_GAIN
from open_energy_planner.solar.trend import (
    MIN_FOLD_DAYS,
    MIN_FOLD_HOURS,
    SOLAR_YEAR_DAYS,
    TREND_POLICY,
    TREND_SAFETY_ADVICE,
    TREND_VALIDATION_FOLDS,
    TrendAssessment,
    TrendFold,
    TrendRateOutOfRange,
    TrendStatus,
    YieldTrend,
    assess_trend,
    estimate_trend,
    quarterly_windows,
)
from open_energy_planner.weather.run import (
    DEFAULT_FORECAST_ORIGIN_DELAY_HOURS,
    FORECAST_WEATHER_POLICY,
)

MODEL_ID = "solar-xgboost-production-v2"
TREE_ROUNDS = 96
TREE_DEPTH = 3
TREE_LEARNING_RATE = 0.08
TREE_MIN_CHILD_WEIGHT = 12
MAX_MODEL_JSON_BYTES = 2 * 1024 * 1024
MAX_CACHED_NATIVE_MODELS = 16
MIN_TRAINING_DAYS = 28
VALIDATION_DAYS = 7
MIN_VALIDATION_HOURS = 28
MAX_DC_CAPACITY_MULTIPLE = 3.0
AC_METER_HEADROOM = 1.05
MIN_OUTLIER_GROUP_SAMPLES = 8
OUTLIER_SEASON_DAYS = 45
OUTLIER_IQR_MULTIPLIER = 3.0
MIN_OUTLIER_RATIO_DISTANCE = 0.15
TRAINING_POLICY = TREND_POLICY
CONTROLLED_WEATHER_POLICY = "controlled-weather-experiment-v1"
FEATURE_NAMES = (
    "utc_hour_sin",
    "utc_hour_cos",
    "year_sin",
    "year_cos",
    "ghi_kw_m2",
    "dni_kw_m2",
    "dhi_kw_m2",
    "temperature_scaled",
    "wind_scaled",
    "solar_elevation",
    "solar_azimuth_sin",
    "solar_azimuth_cos",
    "daylight_fraction",
)
GHI_FEATURE_INDEX = FEATURE_NAMES.index("ghi_kw_m2")
MAX_TRAINING_FORECAST_LEAD_HOURS = PLANNING_HORIZON_HOURS + DEFAULT_FORECAST_ORIGIN_DELAY_HOURS
GEOMETRY_SUBSTEPS_PER_HOUR = MINUTES_PER_HOUR // FINE_INTERVAL_MINUTES
PREDICTION_QUARTER_HOURS = FINE_INTERVAL_MINUTES / MINUTES_PER_HOUR
HIGH_IRRADIANCE_W_M2 = 600
MIN_DIAGNOSTIC_IRRADIANCE_W_M2 = 50
MAX_CACHED_HISTORY_GEOMETRIES = 8
_NATIVE_MODEL_VERSIONS = MappingProxyType({"3.4.1": (3, 4, 1), "3.5.0": (3, 5, 0)})
_SUPPORTED_NATIVE_MODEL_VERSIONS = frozenset(_NATIVE_MODEL_VERSIONS.values())


class TrainingStatus(StrEnum):
    """Separate usable shadow candidates from data readiness and simpler-model preference."""

    BLOCKED = "blocked"
    INSUFFICIENT_HISTORY = "insufficient_clean_history"
    LINEAR_PREFERRED = "linear_preferred"
    NONLINEAR_SHADOW = "nonlinear_shadow"
    FAILED = "training_failed"
    INSUFFICIENT_VALIDATION = "insufficient_validation_history"
    BASELINE_PREFERRED = "baseline_preferred"


@dataclass(frozen=True)
class TrainingSummary:
    """Count source/training/validation hours and preserve excluded UTC intervals and kWh errors."""

    status: TrainingStatus
    source_hours: int
    training_hours: int
    validation_hours: int
    excluded_counts: dict
    excluded_periods: tuple
    baseline_mae_kwh: float | None = None
    linear_mae_kwh: float | None = None
    tree_mae_kwh: float | None = None
    issue: str | None = None
    validation_start: datetime | None = None
    validation_end: datetime | None = None
    training_days: int = 0
    validation_days: int = 0
    diagnostic_counts: dict | None = None
    diagnostic_periods: tuple = ()
    training_start: datetime | None = None
    training_end: datetime | None = None
    time_trend: TrendAssessment | None = None
    weather_policy: str = CONTROLLED_WEATHER_POLICY
    training_samples: int = 0
    validation_samples: int = 0
    historical_assessment: HistoricalForecastAssessment | None = None

    @classmethod
    def restore(cls, body):
        """Restore original typed clocks and validated historical admission after an app restart."""
        from open_energy_planner.solar.wire import document

        try:
            arguments = dict(body)
            arguments["status"] = TrainingStatus(arguments["status"])
            _restore_summary_times(arguments)
            _restore_summary_periods(arguments)
            if (trend := arguments.get("time_trend")) is not None:
                arguments["time_trend"] = _restore_summary_trend(trend)
            assessment = arguments.get("historical_assessment")
            arguments["historical_assessment"] = (
                HistoricalForecastAssessment.restore(assessment) if assessment is not None else None
            )
            result = cls(**arguments)
            _validate_summary_counts(result)
            if document(result) != body:
                raise ValueError("Solar training summary changed")
            return result
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            raise ValueError("Invalid solar training summary") from None


def _restore_summary_times(arguments):
    """Decode optional original training and validation boundaries."""
    for name in ("validation_start", "validation_end", "training_start", "training_end"):
        arguments[name] = _summary_stamp(arguments[name]) if arguments[name] else None


def _restore_summary_periods(arguments):
    """Decode the existing exclusion and diagnostic period format."""
    for name in ("excluded_periods", "diagnostic_periods"):
        arguments[name] = tuple(
            (
                _summary_stamp(start),
                _summary_stamp(end),
                reason,
            )
            for start, end, reason in arguments[name]
        )


def _restore_summary_trend(trend):
    """Decode the historical trend and its independently bounded folds."""
    return TrendAssessment(
        **{
            **trend,
            "status": TrendStatus(trend["status"]),
            "reference": _summary_stamp(trend["reference"]) if trend["reference"] else None,
            "folds": tuple(_restore_summary_fold(fold) for fold in trend["folds"]),
        }
    )


def _summary_stamp(value):
    """Decode a solar training archive's aware timestamp."""
    return aware(datetime.fromisoformat(value))


def _restore_summary_fold(fold):
    """Restore one trend fold's exact fitting and validation boundary."""
    return TrendFold(
        **{
            **fold,
            **{
                name: _summary_stamp(fold[name])
                for name in ("training_end", "validation_start", "validation_end")
            },
        }
    )


def _validate_summary_counts(result):
    """Reject malformed hour, day and native training sample counts."""
    if any(
        type(getattr(result, name)) is not int or getattr(result, name) < 0
        for name in (
            "source_hours",
            "training_hours",
            "validation_hours",
            "training_days",
            "validation_days",
            "training_samples",
            "validation_samples",
        )
    ):
        raise ValueError("Invalid solar training counts")


def solar_geometry(instants, location, duration_h=1):
    """Return geometric daylight and sun direction independently of weather or PVWatts.

    Four midpoint samples per hour retain partially sunlit dawn and dusk hours.
    Values describe the UTC interval, not the provider's irradiance estimate.
    """
    import pandas as pd
    from pvlib import solarposition

    if not instants:
        return {}
    steps = max(1, round(duration_h * GEOMETRY_SUBSTEPS_PER_HOUR))
    times = pd.DatetimeIndex(
        [
            instant + timedelta(hours=duration_h * (step + 0.5) / steps)
            for instant in instants
            for step in range(steps)
        ]
    )
    sun = solarposition.get_solarposition(times, location.latitude, location.longitude)
    elevations = np.asarray(sun.elevation).reshape(-1, steps)
    azimuths = np.radians(np.asarray(sun.azimuth).reshape(-1, steps))
    return {
        instant: (
            float(elevations[index].mean() / 90),
            float(np.sin(azimuths[index]).mean()),
            float(np.cos(azimuths[index]).mean()),
            float((elevations[index] > 0).mean()),
        )
        for index, instant in enumerate(instants)
    }


@lru_cache(maxsize=MAX_CACHED_HISTORY_GEOMETRIES)
def _history_geometry(instants, location, duration_h=1):
    """Reuse immutable geometry for unchanged history without admitting prediction queries into this cache."""
    return MappingProxyType(solar_geometry(instants, location, duration_h))


def _features(instant, weather, geometry, duration_h=1):
    """Describe weather and astronomical time without a production-model input."""
    hour = (instant.hour + instant.minute / 60 + duration_h / 2) / 24
    year = (instant.timetuple().tm_yday - 1 + hour) / SOLAR_YEAR_DAYS
    return (
        sin(2 * pi * hour),
        cos(2 * pi * hour),
        sin(2 * pi * year),
        cos(2 * pi * year),
        weather.ghi / 1000,
        weather.dni / 1000,
        weather.dhi / 1000,
        weather.celsius / 40,
        weather.wind_ms / 10,
        *geometry,
    )


def _validate_tree_links(tree, count):
    """Verify traversal and parent links for every node in the tree."""
    pending, seen = [(0, 0, 2147483647)], set()
    while pending:
        node, depth, parent = pending.pop()
        if type(node) is not int or not 0 <= node < count or node in seen:
            raise ValueError("Invalid solar tree links")
        seen.add(node)
        pending.extend(_tree_children(tree, node, depth, parent))
    if len(seen) != count:
        raise ValueError("Unreachable solar tree nodes")


def _tree_children(tree, node, depth, parent):
    """Check a node's parent and return its permitted outgoing links in archive order."""
    if tree["parents"][node] != parent:
        raise ValueError("Inconsistent solar tree parent")
    left, right = tree["left_children"][node], tree["right_children"][node]
    if left == right == -1:
        return ()
    if depth >= TREE_DEPTH or type(tree["split_indices"][node]) is not int:
        raise ValueError("Invalid solar tree depth")
    if not 0 <= tree["split_indices"][node] < len(FEATURE_NAMES):
        raise ValueError("Invalid solar tree feature")
    return (left, depth + 1, node), (right, depth + 1, node)


def _validate_tree(tree, tree_index):
    """Check the exact metadata and node arrays before traversing a tree."""
    node_count = tree["tree_param"]["num_nodes"]
    if node_count not in tuple(str(count) for count in range(1, 2 ** (TREE_DEPTH + 1))):
        raise ValueError("Invalid solar tree size")
    count = int(node_count)
    if (
        type(tree["id"]) is not int
        or tree["id"] != tree_index
        or tree["tree_param"]
        != {
            "num_deleted": "0",
            "num_feature": str(len(FEATURE_NAMES)),
            "num_nodes": node_count,
            "size_leaf_vector": "1",
        }
    ):
        raise ValueError("Unsupported solar tree parameters")
    _validate_node_arrays(tree, count)
    _validate_tree_links(tree, count)


def _validate_node_arrays(tree, count):
    """Require finite node quantities and the supported numeric split representation."""
    _validate_node_quantities(tree, count)
    if any(
        tree[array_name]
        for array_name in (
            "categories",
            "categories_nodes",
            "categories_segments",
            "categories_sizes",
        )
    ):
        raise ValueError("Categorical solar trees are unsupported")
    if tree["split_type"] != [0] * count or any(
        value not in (0, 1) for value in tree["default_left"]
    ):
        raise ValueError("Unsupported solar tree splits")
    _validate_node_indices(tree)


def _validate_node_quantities(tree, count):
    """Validate each array's owned length and finite numeric format in input order."""
    for array_name in (
        "base_weights",
        "default_left",
        "left_children",
        "loss_changes",
        "parents",
        "right_children",
        "split_conditions",
        "split_indices",
        "split_type",
        "sum_hessian",
    ):
        values = tree[array_name]
        if not isinstance(values, list) or len(values) != count:
            raise ValueError("Invalid solar tree arrays")
        if any(type(value) not in (int, float) or not isfinite(value) for value in values):
            raise ValueError("Invalid solar tree quantity")


def _validate_node_indices(tree):
    """Require integer representations after structural and split validation."""
    for array_name in (
        "left_children",
        "right_children",
        "parents",
        "split_indices",
        "split_type",
        "default_left",
    ):
        if any(type(value) is not int for value in tree[array_name]):
            raise ValueError("Invalid solar tree index")


def _validate_json(model_json, library_version=None):
    """Validate serialized weights and their optional matching library version."""
    if not isinstance(model_json, str) or len(model_json) > MAX_MODEL_JSON_BYTES:
        raise ValueError("Invalid solar model archive")
    native_version = _checked_native_weights(model_json)
    if library_version is None:
        return
    expected = (
        _NATIVE_MODEL_VERSIONS.get(library_version) if isinstance(library_version, str) else None
    )
    if expected is None:
        raise ValueError("Unsupported solar learning model")
    if native_version != expected:
        raise ValueError("Solar model version mismatch")


@lru_cache(maxsize=MAX_CACHED_NATIVE_MODELS)
def _checked_native_weights(model_json):
    """Remember the native version of structurally checked exact immutable weights."""
    if len(model_json.encode()) > MAX_MODEL_JSON_BYTES:
        raise ValueError("Invalid solar model archive")
    try:
        body = json.loads(model_json)
        learner = body["learner"]
        model = learner["gradient_booster"]["model"]
        trees = model["trees"]
        native_version = _validate_learner_header(body, learner)
        _validate_ensemble(model, trees)
        base = json.loads(learner["learner_model_param"]["base_score"])
        if not isinstance(base, list) or len(base) != 1:
            raise ValueError("Invalid solar model base score")
        number(base[0], 0, MAX_SOLAR_ENERGY_KWH)
        for tree_index, tree in enumerate(trees):
            _validate_tree(tree, tree_index)
    except (AttributeError, KeyError, TypeError, OverflowError, RecursionError) as error:
        raise ValueError("Invalid solar model archive") from error
    return native_version


def _validate_learner_header(body, learner):
    """Require a supported native version, feature schema and regression objective."""
    version = body["version"]
    if (
        not isinstance(version, list)
        or any(type(value) is not int for value in version)
        or tuple(version) not in _SUPPORTED_NATIVE_MODEL_VERSIONS
        or learner["feature_names"] != list(FEATURE_NAMES)
        or learner["feature_types"] != []
        or learner["attributes"] != {}
        or learner["gradient_booster"]["name"] != "gbtree"
    ):
        raise ValueError("Unsupported solar model structure")
    _validate_scalar_regression(learner)
    return tuple(version)


def _validate_scalar_regression(learner):
    """Require a scalar numeric regression model for the same feature schema."""
    if (
        learner["objective"]["name"] != "reg:squarederror"
        or learner["learner_model_param"]["num_feature"] != str(len(FEATURE_NAMES))
        or learner["learner_model_param"]["num_class"] != "0"
        or learner["learner_model_param"]["num_target"] != "1"
    ):
        raise ValueError("Unsupported solar model structure")


def _validate_ensemble(model, trees):
    """Require bounded scalar trees, with exactly one numeric tree per round."""
    tree_count = len(trees)
    if not 1 <= tree_count <= TREE_ROUNDS or model["gbtree_model_param"] != {
        "num_parallel_tree": "1",
        "num_trees": str(tree_count),
    }:
        raise ValueError("Unsupported solar model structure")
    _validate_tree_rounds(model, tree_count)


def _validate_tree_rounds(model, tree_count):
    """Require one numeric tree per round without categorical encodings."""
    if (
        model["iteration_indptr"] != list(range(tree_count + 1))
        or model["tree_info"] != [0] * tree_count
        or any(type(value) is not int for value in model["tree_info"] + model["iteration_indptr"])
        or any(model["cats"].values())
    ):
        raise ValueError("Unsupported solar model structure")


@lru_cache(maxsize=MAX_CACHED_NATIVE_MODELS)
def _booster(model_json):
    """Keep bounded native prediction objects inside this adapter, never in stored documents."""
    from xgboost import Booster

    _validate_json(model_json)
    model = Booster(params={"nthread": 1, "device": "cpu"})
    model.load_model(bytearray(model_json.encode()))
    return model


def _is_model_reference(value):
    """Require the lowercase SHA-256 representation persisted by the archive."""
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


@dataclass(frozen=True)
class SolarBoostedModel:
    """Retain source-bound metadata and native JSON, with no executable Python serialization."""

    source_id: str
    configuration_version: str
    location_version: str
    capacity_kw: float
    measurement_boundary: str
    max_power_kw: float
    trained_until: datetime
    created_at: datetime
    training_version: str
    library_version: str
    model_json: str
    model_digest: str
    schema: str = MODEL_ID
    training_policy: str = TRAINING_POLICY
    time_trend: YieldTrend | None = None
    weather_policy: str = CONTROLLED_WEATHER_POLICY

    def __post_init__(self):
        """Validate archive metadata and the complete bounded tree structure before prediction."""
        identity(self.source_id)
        number(self.capacity_kw, 0.001, 10000)
        number(self.max_power_kw, 0.001, 30000)
        if self.measurement_boundary not in ("ac", "dc"):
            raise ValueError("Invalid solar learning boundary")
        object.__setattr__(self, "trained_until", aware(self.trained_until))
        object.__setattr__(self, "created_at", aware(self.created_at))
        if self.trained_until > self.created_at:
            raise ValueError("Solar training cutoff is after model creation")
        if self.time_trend is not None and (
            not isinstance(self.time_trend, YieldTrend)
            or self.time_trend.reference >= self.trained_until
        ):
            raise ValueError("Invalid solar yield trend reference")
        self._validate_binding()
        _validate_json(self.model_json, self.library_version)
        if hashlib.sha256(self.model_json.encode()).hexdigest() != self.model_digest:
            raise ValueError("Solar model checksum mismatch")

    def _validate_binding(self):
        """Require a supported model policy and exact archive references."""
        if (
            self.schema != MODEL_ID
            or not isinstance(self.library_version, str)
            or self.library_version not in _NATIVE_MODEL_VERSIONS
            or self.training_policy != TRAINING_POLICY
            or self.weather_policy not in (CONTROLLED_WEATHER_POLICY, FORECAST_WEATHER_POLICY)
        ):
            raise ValueError("Unsupported solar learning model")
        for reference in (
            self.configuration_version,
            self.location_version,
            self.training_version,
            self.model_digest,
        ):
            if not _is_model_reference(reference):
                raise ValueError("Invalid solar model reference")

    @cached_property
    def version(self):
        """Bind a persisted model to its exact weights, training cutoff and source definition."""
        return version(asdict(self))

    @property
    def policy_version(self):
        """Keep earlier scalar or incompatible-library accuracy evidence out of tree promotion."""
        return version(
            {
                "model": self.schema,
                "library": self.library_version,
                "features": FEATURE_NAMES,
                "rounds": TREE_ROUNDS,
                "depth": TREE_DEPTH,
                "eta": TREE_LEARNING_RATE,
                "child_weight": TREE_MIN_CHILD_WEIGHT,
                "validation_days": VALIDATION_DAYS,
                "training_days": MIN_TRAINING_DAYS,
                "training_hours": MIN_CALIBRATION_SAMPLES,
                "validation_hours": MIN_VALIDATION_HOURS,
                "gain_kwh": MIN_ABSOLUTE_GAIN_KWH,
                "gain_ratio": MIN_RELATIVE_GAIN,
                "ac_headroom": AC_METER_HEADROOM,
                "dc_headroom": MAX_DC_CAPACITY_MULTIPLE,
                "target": "measured_boundary_kwh_per_hour",
                "training_policy": self.training_policy,
                "sample_weights": "equal-per-measurement-shared-across-forecasts",
                "weather_policy": self.weather_policy,
                "daylight": "geometric-quarter-midpoints",
                "admission": "physical-measurement-controls-v2",
            }
        )

    @classmethod
    def restore(cls, body):
        """Decode only the known archive schema with explicit UTC training and knowledge times."""
        if not isinstance(body, dict):
            raise TypeError("Invalid solar model archive")
        if body.get("training_policy") != TRAINING_POLICY:
            raise ValueError("Unsupported solar training policy")
        try:
            return cls(
                **{
                    **body,
                    "trained_until": datetime.fromisoformat(body["trained_until"]),
                    "created_at": datetime.fromisoformat(body["created_at"]),
                    "time_trend": (
                        YieldTrend(
                            body["time_trend"]["log_rate"],
                            datetime.fromisoformat(body["time_trend"]["reference"]),
                        )
                        if body.get("time_trend") is not None
                        else None
                    ),
                }
            )
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise ValueError("Invalid solar model archive") from error

    def predict(self, weather, location, *, known_at, duration_h=1, offset_minutes=0):
        """Predict measured-boundary kWh directly without any PVWatts forecast.

        Hourly trained targets are mean kW. A finer interval uses its own sun
        position and duration. Night is physical zero. Missing weather stays absent.
        The cap is the installation's physical rating, never a ratio to a forecast.
        """
        from xgboost import DMatrix

        known_at = aware(known_at)
        self._validate_prediction(location, known_at, duration_h, offset_minutes)
        offset = timedelta(minutes=offset_minutes)
        rows = tuple((row.start + offset, row) for row in weather if row.received_at <= known_at)
        geometry = solar_geometry(tuple(start for start, _ in rows), location, duration_h)
        daylight = tuple((start, row) for start, row in rows if geometry[start][3] > 0)
        result = {start: 0.0 for start, _ in rows if geometry[start][3] == 0}
        if not daylight:
            return result
        booster = _booster(self.model_json)
        features = [_features(start, row, geometry[start], duration_h) for start, row in daylight]
        values = booster.predict(
            DMatrix(np.array(features), feature_names=list(FEATURE_NAMES), nthread=1)
        )
        if not np.isfinite(values).all():
            raise ValueError("Nonfinite solar learning output")
        result.update(
            {
                start: self._predicted_energy(start, value, duration_h)
                for (start, _), value in zip(daylight, values, strict=True)
            }
        )
        return result

    def _validate_prediction(self, location, known_at, duration_h, offset_minutes):
        """Reject a prediction outside the trained site, issue clock or supported grid."""
        if self.created_at > known_at:
            raise ValueError("Solar model was created after prediction")
        if version(asdict(location)) != self.location_version:
            raise ValueError("Solar learning location changed")
        if duration_h not in (PREDICTION_QUARTER_HOURS, 1):
            raise ValueError("Solar learning requires hourly or quarter intervals")
        if offset_minutes not in range(0, MINUTES_PER_HOUR, FINE_INTERVAL_MINUTES) or (
            duration_h == 1 and offset_minutes != 0
        ):
            raise ValueError("Invalid solar prediction offset")

    def _predicted_energy(self, start, value, duration_h):
        """Apply the retained yield trend and clamp to the measured physical rating."""
        power = float(value)
        if self.time_trend:
            power *= self.time_trend.factor(start)
        return max(0.0, min(self.max_power_kw, power)) * duration_h


@dataclass(frozen=True)
class TrainingResult:
    """Return an optional nonlinear challenger separately from its complete admission report."""

    model: SolarBoostedModel | None
    summary: TrainingSummary
    archive_reference: str | None = None
    challenger: SolarBoostedModel | None = None
    attempt_status: TrainingStatus | None = field(default=None, compare=False)


@lru_cache(maxsize=16)
def _train(rows):
    """Fit all supplied outcomes with equal weight and reuse unchanged daily training data."""
    from xgboost import DMatrix, train

    features = np.array([row[3] for row in rows])
    target = np.array([row[2] for row in rows])
    measurements = Counter(row[0] for row in rows)
    model = train(
        {
            "objective": "reg:squarederror",
            "tree_method": "hist",
            "device": "cpu",
            "nthread": 1,
            "max_depth": TREE_DEPTH,
            "eta": TREE_LEARNING_RATE,
            "min_child_weight": TREE_MIN_CHILD_WEIGHT,
            "seed": 0,
        },
        DMatrix(
            features,
            label=target,
            weight=np.array([1 / measurements[row[0]] for row in rows]),
            feature_names=list(FEATURE_NAMES),
            nthread=1,
        ),
        num_boost_round=TREE_ROUNDS,
    )
    return model.save_raw(raw_format="json").decode()


def _hourly_mae(rows, errors):
    """Give every actual measurement equal total influence across its forecast realizations."""
    by_hour = defaultdict(list)
    for row, error in zip(rows, errors, strict=True):
        by_hour[row[0]].append(float(error))
    return fsum(fsum(values) / len(values) for values in by_hour.values()) / len(by_hour)


def _controlled_weather_samples(source_id, weather, physical_hours):
    """Pair observed conditions and physical evidence only for controlled experiments."""
    samples = defaultdict(list)
    expected = {row.start: row for row in physical_hours if row.source_id == source_id}
    for conditions in weather:
        samples[conditions.start].append((conditions, expected.get(conditions.start)))
    return samples


def _location_runs(forecast_runs, location):
    """Keep the first original run per initialization, all for the exact configured site."""
    seen = set()
    for run in sorted(
        forecast_runs, key=lambda value: (value.initialized_at, value.forecast_origin)
    ):
        if run.location_version != version(asdict(location)):
            raise ValueError("Solar training forecast location changed")
        if run.initialized_at in seen:
            continue
        seen.add(run.initialized_at)
        yield run


def _forecast_weather_samples(source_id, location, forecast_runs, forecast_physical):
    """Index original forecast evidence within the supported lead-time window."""
    samples = defaultdict(list)
    for run in _location_runs(forecast_runs, location):
        expected = {
            row.start: row
            for row in (forecast_physical or {}).get(run.version, ())
            if row.source_id == source_id
        }
        for conditions in run.hours:
            if (
                run.initialized_at
                <= conditions.start
                < run.initialized_at + timedelta(hours=MAX_TRAINING_FORECAST_LEAD_HOURS)
            ):
                samples[conditions.start].append((conditions, expected.get(conditions.start)))
    return samples


def _predict_rows(model_json, rows, max_power_kw, trend=None):
    """Use the production learner and identical physical bounds for historical comparisons."""
    from xgboost import DMatrix

    predictions = _booster(model_json).predict(
        DMatrix(np.array([row[3] for row in rows]), feature_names=list(FEATURE_NAMES), nthread=1)
    )
    if not np.isfinite(predictions).all():
        raise ValueError("Nonfinite solar learning validation")
    return tuple(
        max(0.0, min(max_power_kw, float(predicted) * (trend.factor(row[0]) if trend else 1.0)))
        for row, predicted in zip(rows, predictions, strict=True)
    )


def _trend_model(rows, trend):
    """Fit equal-weight measured targets translated to one common yield reference."""
    return _train(tuple((row[0], None, row[2] / trend.factor(row[0]), row[3]) for row in rows))


def _row_coverage(rows):
    """Count distinct outcome hours and days independent of weather sample multiplicity."""
    return len({row[0] for row in rows}), len({row[0].date() for row in rows})


def _trend_fold_rows(rows, start, end):
    """Keep the fit strictly before its chronologically following fold."""
    return (
        tuple(row for row in rows if row[0] < start),
        tuple(row for row in rows if start <= row[0] < end),
    )


def _prediction_error(rows, predictions):
    """Compare predictions with measured outcomes on the same hourly basis."""
    return _hourly_mae(
        rows, [abs(predicted - row[2]) for row, predicted in zip(rows, predictions, strict=True)]
    )


@lru_cache(maxsize=16)
def _choose_trend(rows, max_power_kw):
    """Keep trend estimation and eight seasonal tests entirely inside the training partition.

    Each fold fits its own weather learner and trend exclusively before the
    quarter it predicts. A missing quarter does not become zero production or
    shorten the required two-year evidence. The final held-out week is untouched.
    """
    baseline_json = _train(rows)
    folds = []
    for start, end in quarterly_windows(rows):
        earlier, later = _trend_fold_rows(rows, start, end)
        hours, days = _row_coverage(later)
        if not earlier or hours < MIN_FOLD_HOURS or days < MIN_FOLD_DAYS:
            break
        earlier_json = _train(earlier)
        try:
            trend = estimate_trend(earlier, _predict_rows(earlier_json, earlier, max_power_kw))
        except TrendRateOutOfRange:
            return (
                baseline_json,
                None,
                TrendAssessment(
                    TrendStatus.UNSTABLE, folds=tuple(folds), reason=TREND_SAFETY_ADVICE
                ),
            )
        if trend is None:
            break
        plain = _predict_rows(earlier_json, later, max_power_kw)
        adjusted = _predict_rows(_trend_model(earlier, trend), later, max_power_kw, trend)
        folds.append(
            TrendFold(
                earlier[-1][0] + timedelta(hours=1),
                start,
                end,
                _prediction_error(later, plain),
                _prediction_error(later, adjusted),
                trend.annual_change,
                hours,
                days,
            )
        )
    return _apply_validated_trend(rows, baseline_json, folds, max_power_kw)


def clear_training_rows():
    """Release cached input rows after the live Recorder fitting worker exits."""
    _train.cache_clear()
    _choose_trend.cache_clear()


def _apply_validated_trend(rows, baseline_json, folds, max_power_kw):
    """Use the final fit only when the seasonal folds support a safe trend."""
    try:
        final_trend = (
            estimate_trend(rows, _predict_rows(baseline_json, rows, max_power_kw))
            if len(folds) == TREND_VALIDATION_FOLDS
            else None
        )
    except TrendRateOutOfRange:
        return (
            baseline_json,
            None,
            TrendAssessment(TrendStatus.UNSTABLE, folds=tuple(folds), reason=TREND_SAFETY_ADVICE),
        )
    assessment = assess_trend(final_trend, folds)
    if assessment.status == TrendStatus.ACTIVE:
        return _trend_model(rows, final_trend), final_trend, assessment
    return baseline_json, None, assessment


def _periods(excluded):
    """Coalesce adjacent rejected hours without losing their owned exclusion reason."""
    periods = []
    for start, reason in sorted(excluded):
        end = start + timedelta(hours=1)
        if periods and periods[-1][1] == start and periods[-1][2] == reason:
            periods[-1] = (periods[-1][0], end, reason)
        else:
            periods.append((start, end, reason))
    return tuple(periods)


def _weather_exclusion(conditions, known_at, over_meter_limit):
    """Check weather knowledge before reporting an out-of-range production observation."""
    if conditions is None:
        return TrainingExclusion.WEATHER_MISSING
    if conditions.received_at > known_at:
        return TrainingExclusion.WEATHER_NOT_KNOWN
    if over_meter_limit:
        return TrainingExclusion.PRODUCTION_OUT_OF_RANGE
    return None


def _daylight_meter_hours(measured_hours, geometry, excluded):
    """Retain metering exclusions ahead of daylight and weather admission."""
    for instant, observed, reason, over_meter_limit in measured_hours:
        if reason is not None:
            excluded.append((instant, reason))
            continue
        hour_geometry = geometry[instant]
        if hour_geometry[3] == 0:
            excluded.append((instant, "outside_daylight"))
            continue
        yield instant, observed, over_meter_limit, hour_geometry


def _physical_target(source, expected):
    """Use the physical forecast at the same AC or DC boundary as the meter."""
    if not expected:
        return None
    return expected.ac_kwh if source.measurement_boundary == "ac" else expected.dc_kwh


@dataclass(frozen=True)
class _TrainingAdmission:
    """Keep the original cutoff, knowledge time and metering controls together."""

    source: SolarSource
    before: datetime
    known_at: datetime
    max_power_kw: float
    feedback: CurtailmentHistory | None

    def meter_hours(self, history):
        """Apply the measured-hour, cutoff and control gates before considering weather realizations."""
        upper_kwh = self.max_power_kw * AC_METER_HEADROOM
        for previous, following in pairwise(history.hours if history else ()):
            instant = following.start
            end = instant + timedelta(hours=1)
            observed = following.total_kwh - previous.total_kwh
            reason = None
            if instant - previous.start != timedelta(hours=1):
                reason = TrainingExclusion.HISTORY_GAP
            elif end > self.before:
                reason = TrainingExclusion.INCOMPLETE_HOUR
            elif observed < 0:
                reason = TrainingExclusion.METER_CORRECTION
            elif not learning_interval(self.source, instant, end):
                reason = "before_learning_start"
            elif not unrestricted_interval(self.source, instant, end, self.feedback):
                reason = "control_history_unconfirmed"
            yield instant, observed, reason, observed > upper_kwh

    def training_rows(self, measured_hours, samples, geometry):
        """Combine eligible measured hours with weather and preserve the owned exclusion order."""
        rows, excluded, diagnostics = [], [], []
        for instant, observed, over_meter_limit, hour_geometry in _daylight_meter_hours(
            measured_hours, geometry, excluded
        ):
            for conditions, expected in samples.get(instant, ((None, None),)):
                reason = _weather_exclusion(conditions, self.known_at, over_meter_limit)
                if reason is not None:
                    excluded.append((instant, reason))
                    continue
                physical = _physical_target(self.source, expected)
                rows.append(
                    (instant, physical, observed, _features(instant, conditions, hour_geometry))
                )
                if (
                    self.source.can_curtail
                    and observed == 0
                    and conditions.ghi >= HIGH_IRRADIANCE_W_M2
                ):
                    diagnostics.append((instant, "possible_production_limitation"))
        rows.sort(key=lambda row: (row[0], row[3]))
        return rows, sorted(set(excluded)), sorted(set(diagnostics))


def _yield_anomalies(training, capacity_w):
    """Report irradiance-yield anomalies in older training hours without removing them."""
    groups = defaultdict(list)
    for row in training:
        if row[3][GHI_FEATURE_INDEX] * 1000 >= MIN_DIAGNOSTIC_IRRADIANCE_W_M2:
            groups[(row[0].hour, (row[0].timetuple().tm_yday - 1) // OUTLIER_SEASON_DAYS)].append(
                row
            )
    anomalies = []
    for group in groups.values():
        if len(group) < MIN_OUTLIER_GROUP_SAMPLES:
            continue
        ratios = [row[2] / (row[3][GHI_FEATURE_INDEX] * 1000) for row in group]
        quartiles = quantiles(ratios, n=4, method="inclusive")
        distance = max(
            (quartiles[2] - quartiles[0]) * OUTLIER_IQR_MULTIPLIER,
            capacity_w / 1000 * MIN_OUTLIER_RATIO_DISTANCE / 1000,
        )
        center = median(ratios)
        anomalies.extend(
            (row[0], "irradiance_yield_anomaly")
            for row, ratio in zip(group, ratios, strict=True)
            if abs(ratio - center) > distance
        )
    return anomalies


type _TrainingRow = tuple[datetime, float | None, float, tuple[float, ...]]


@dataclass(frozen=True)
class _TrainingWindow:
    """Keep the chronological split and its final-week bounds together."""

    training: list[_TrainingRow]
    validation: list[_TrainingRow]
    validation_start: datetime
    validation_end: datetime


def _split_training_window(rows, before):
    """Remove physical targets from training and retain them for the held-out comparison."""
    end = before.replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=VALIDATION_DAYS)
    return _TrainingWindow(
        [(row[0], None, row[2], row[3]) for row in rows if row[0] < start],
        [row for row in rows if start <= row[0] < end],
        start,
        end,
    )


def _describe_training(source_hours, window, excluded, diagnostics, *, provider_weather):
    """Describe admitted measured outcomes, sample counts and retained exclusion reasons."""
    training, validation = window.training, window.validation
    training_hours, training_days = _row_coverage(training)
    validation_hours, validation_days = _row_coverage(validation)
    return TrainingSummary(
        TrainingStatus.INSUFFICIENT_HISTORY,
        source_hours,
        training_hours,
        validation_hours,
        dict(Counter(reason for _instant, reason in excluded)),
        _periods(excluded),
        validation_start=window.validation_start,
        validation_end=window.validation_end,
        training_days=training_days,
        validation_days=validation_days,
        diagnostic_counts=dict(Counter(reason for _instant, reason in diagnostics)),
        diagnostic_periods=_periods(diagnostics),
        training_start=training[0][0] if training else None,
        training_end=training[-1][0] + timedelta(hours=1) if training else None,
        weather_policy=FORECAST_WEATHER_POLICY if provider_weather else CONTROLLED_WEATHER_POLICY,
        training_samples=len(training),
        validation_samples=len(validation),
    )


def _incomplete_validation(summary, validation):
    """Explain why the held-out week cannot compare PVWatts and the trained model."""
    if summary.validation_hours < MIN_VALIDATION_HOURS or summary.validation_days < VALIDATION_DAYS:
        return replace(summary, status=TrainingStatus.INSUFFICIENT_VALIDATION)
    if any(row[1] is None for row in validation):
        return replace(
            summary,
            status=TrainingStatus.INSUFFICIENT_VALIDATION,
            issue="Historical model comparison needs matching PVWatts coverage.",
        )
    return None


def _score_validation(model, validation, summary, baseline_error):
    """Score the same measured week and retain the challenger even when the baseline wins."""
    predictions = _predict_rows(model.model_json, validation, model.max_power_kw, model.time_trend)
    tree_error = _prediction_error(validation, predictions)
    preferred = baseline_error - tree_error >= max(
        MIN_ABSOLUTE_GAIN_KWH, baseline_error * MIN_RELATIVE_GAIN
    )
    summary = replace(
        summary,
        status=TrainingStatus.NONLINEAR_SHADOW if preferred else TrainingStatus.BASELINE_PREFERRED,
        baseline_mae_kwh=baseline_error,
        tree_mae_kwh=tree_error,
    )
    return TrainingResult(model if preferred else None, summary, challenger=model)


def _training_cutoffs(before, known_at):
    """Require weather knowledge to extend at least as far as the outcome cutoff."""
    before = aware(before)
    known_at = aware(known_at) if known_at is not None else before
    if known_at < before:
        raise ValueError("Solar training knowledge precedes its outcome cutoff")
    return before, known_at


@dataclass(frozen=True)
class BoostedModelRequest:
    """Source, evidence and control context used to fit one boosted solar model."""

    source: object
    inverter: object
    location: object
    history: object
    physical_hours: object
    weather: object
    before: object
    forecast_runs: object = None
    forecast_physical: object = None
    known_at: object = None
    feedback: object = None


@dataclass(frozen=True)
class _TrainingEntry:
    """Resolved training evidence and source limits for one boosted fit."""

    before: object
    known_at: object
    samples: object
    instants: object
    geometry: object
    max_power_kw: float


def _training_entry(request):
    """Resolve training samples, instants, geometry and source power limit."""
    source = request.source
    before, known_at = _training_cutoffs(request.before, request.known_at)
    samples = (
        _controlled_weather_samples(source.source_id, request.weather, request.physical_hours)
        if request.forecast_runs is None
        else _forecast_weather_samples(
            source.source_id, request.location, request.forecast_runs, request.forecast_physical
        )
    )
    instants = (
        tuple(following.start for following in request.history.hours[1:]) if request.history else ()
    )
    geometry = _history_geometry(instants, request.location)
    max_power_kw = (
        request.inverter.ac_limit_w / 1000
        if source.measurement_boundary == "ac"
        else source.capacity_w / 1000 * MAX_DC_CAPACITY_MULTIPLE
    )
    return _TrainingEntry(before, known_at, samples, instants, geometry, max_power_kw)


def _training_rejection(summary, validation):
    """Return why training cannot be scored, or None when validation may continue."""
    if (
        summary.training_hours < MIN_CALIBRATION_SAMPLES
        or summary.training_days < MIN_TRAINING_DAYS
    ):
        return summary
    return _incomplete_validation(summary, validation)


def _build_boosted_model(request, entry, summary, training):
    """Build the fitted boosted model with measured training evidence and source limits."""
    model_json, time_trend, trend_assessment = _choose_trend(tuple(training), entry.max_power_kw)
    model = SolarBoostedModel(
        request.source.source_id,
        version({"source": asdict(request.source), "inverter": request.inverter.record()}),
        version(asdict(request.location)),
        request.source.capacity_w / 1000,
        request.source.measurement_boundary,
        entry.max_power_kw,
        training[-1][0] + timedelta(hours=1),
        entry.known_at,
        version(training),
        distribution_version("xgboost-cpu"),
        model_json,
        hashlib.sha256(model_json.encode()).hexdigest(),
        time_trend=time_trend,
        weather_policy=summary.weather_policy,
    )
    return model, trend_assessment


def fit_boosted_model(request):
    """Train direct measured production on clean older daylight and score a later week.

    PVWatts enters only the held-out comparison. Neither its estimates nor model
    errors select training targets. Statistical anomalies are diagnostics only.
    Raw cumulative history remains unchanged. Control declarations are bounded
    to their explicit historical UTC period and cannot authorize future outcomes.
    """
    entry = _training_entry(request)
    admission = _TrainingAdmission(
        request.source, entry.before, entry.known_at, entry.max_power_kw, request.feedback
    )
    rows, excluded, diagnostics = admission.training_rows(
        admission.meter_hours(request.history), entry.samples, entry.geometry
    )
    window = _split_training_window(rows, entry.before)
    training, validation = window.training, window.validation
    diagnostics.extend(_yield_anomalies(training, request.source.capacity_w))
    summary = _describe_training(
        len(entry.instants),
        window,
        excluded,
        sorted(set(diagnostics)),
        provider_weather=request.forecast_runs is not None,
    )
    rejection = _training_rejection(summary, validation)
    if rejection is not None:
        return TrainingResult(None, rejection)
    baseline_error = _hourly_mae(validation, [abs(row[1] - row[2]) for row in validation])
    model, trend_assessment = _build_boosted_model(request, entry, summary, training)
    summary = replace(summary, time_trend=trend_assessment)
    return _score_validation(model, validation, summary, baseline_error)
