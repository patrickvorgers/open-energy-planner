"""AC-referenced inverter power curves shared by planning and independent validation."""

from bisect import bisect_right
from dataclasses import dataclass
from itertools import pairwise
from math import isfinite

MAX_EFFICIENCY_STAGES = 12


@dataclass(frozen=True)
class InverterStage:
    """One AC-side power sample and its one-way conversion efficiency."""

    power_w: float
    efficiency: float


def require_number(value, minimum, maximum):
    """Reject nonnumeric and nonfinite curve parameters at the settings boundary."""
    if type(value) not in (int, float) or not isfinite(value) or not minimum <= value <= maximum:
        raise ValueError("Invalid inverter stage value")


def normalize_stages(values, rating_w, minimum_efficiency, *, require_full_rating):
    """Validate monotone AC samples within the inverter rating."""
    if not isinstance(values, (tuple, list)) or len(values) > MAX_EFFICIENCY_STAGES:
        raise ValueError("Invalid inverter efficiency stages")
    stages = _normalized_stage_list(values, rating_w, minimum_efficiency)
    if require_full_rating and stages and stages[-1].power_w != rating_w:
        raise ValueError("The final inverter stage must match the AC rating")
    return stages


def _normalized_stage_list(values, rating_w, minimum_efficiency):
    """Return validated stages after requiring strictly increasing AC power."""
    stages = []
    previous = 0
    for value in values:
        stage = _normalized_stage(value, previous, rating_w, minimum_efficiency)
        stages.append(stage)
        previous = stage.power_w
    return tuple(stages)


def _normalized_stage(value, previous, rating_w, minimum_efficiency):
    """Validate one stage sample and return its floating point copy."""
    stage = InverterStage(**value) if isinstance(value, dict) else value
    if not isinstance(stage, InverterStage):
        raise TypeError("Invalid inverter efficiency stage")
    require_number(stage.power_w, 0, rating_w)
    require_number(stage.efficiency, minimum_efficiency, 1)
    if stage.power_w <= previous:
        raise ValueError("Inverter stage power must increase")
    return InverterStage(float(stage.power_w), float(stage.efficiency))


def power_points(stages, charging):
    """Express AC and DC samples in watts, with a physically fixed zero-power origin."""
    points = tuple(
        (
            stage.power_w,
            stage.power_w * stage.efficiency if charging else stage.power_w / stage.efficiency,
        )
        for stage in stages
    )
    curve = ((0.0, 0.0), *points)
    if any(right[1] <= left[1] for left, right in pairwise(curve)):
        raise ValueError("Inverter DC stage power must increase")
    return curve


def interpolate_power(points, power, *, reverse=False, clip=False):
    """Interpolate delivered power on a single segment without mixing distant stages."""
    domain, result = zip(*points, strict=True)
    if reverse:
        domain, result = result, domain
    if clip:
        power = min(power, domain[-1])
    index = min(max(1, bisect_right(domain, power)), len(domain) - 1)
    fraction = (power - domain[index - 1]) / (domain[index] - domain[index - 1])
    return result[index - 1] + fraction * (result[index] - result[index - 1])
