"""Project independent measured-production models onto the shared planning grid."""

from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import timedelta
from math import fsum

from open_energy_planner.core.units import MINUTES_PER_HOUR, SECONDS_PER_HOUR, WATTS_PER_KW
from open_energy_planner.planning_policy import FINE_INTERVAL_MINUTES
from open_energy_planner.solar.calculation.model import SolarEnergy, SolarForecast, horizon, version

QUARTERS_PER_HOUR = MINUTES_PER_HOUR // FINE_INTERVAL_MINUTES
QUARTER_HOURS = FINE_INTERVAL_MINUTES / MINUTES_PER_HOUR
COVERAGE_TOLERANCE_HOURS = 1e-8


def limit_ac_production(configuration, energies):
    """Keep selected PV-only AC forecasts within each shared inverter rating.

    Mixing independently selected models must not give every source the whole
    converter budget. Preserve measured-boundary conversion and existing clipping
    by reducing AC only. Available DC and original candidate archives are unchanged.
    """
    inverters = {inverter.inverter_id: inverter for inverter in configuration.inverters}
    sources = {source.source_id: source.inverter_id for source in configuration.sources}
    totals = defaultdict(float)
    for energy in energies:
        totals[sources[energy.source_id], energy.start, energy.duration_h] += energy.ac_kwh
    ratios = {
        interval: min(1, inverters[interval[0]].ac_limit_w / WATTS_PER_KW * interval[2] / total)
        if total
        else 1
        for interval, total in totals.items()
    }
    return tuple(
        replace(
            energy,
            ac_kwh=energy.ac_kwh
            * ratios[sources[energy.source_id], energy.start, energy.duration_h],
        )
        for energy in energies
    )


def live_forecast_grid(now, weather):
    """Keep native quarters over the contiguous available weather horizon.

    An incomplete required horizon still fails model validation. Extra provider
    hours cover subsequent planning windows without another issue.
    """
    required = horizon(now)
    start = required[0][0]
    required_end = required[-1][0] + timedelta(hours=required[-1][1])
    available = {row.start for row in weather if row.received_at <= now}
    end = start.replace(minute=0)
    while end in available:
        end += timedelta(hours=1)
    end = max(end, required_end)
    step = timedelta(minutes=FINE_INTERVAL_MINUTES)
    return tuple((start + index * step, QUARTER_HOURS) for index in range((end - start) // step))


def integrate_intervals(rows, grid, source_ids):
    """Conserve DC/AC kWh and require complete source coverage for each target interval."""
    energies = []
    for source_id in source_ids:
        source_rows = sorted(
            (row for row in rows if row.source_id == source_id), key=lambda row: row.start
        )
        starts = tuple(row.start for row in source_rows)
        ends = tuple(row.start + timedelta(hours=row.duration_h) for row in source_rows)
        for start, duration in grid:
            end = start + timedelta(hours=duration)
            overlaps = [
                (
                    row,
                    max(
                        0,
                        (
                            min(end, row.start + timedelta(hours=row.duration_h))
                            - max(start, row.start)
                        ).total_seconds()
                        / SECONDS_PER_HOUR,
                    ),
                )
                for row in source_rows[bisect_right(ends, start) : bisect_right(starts, end)]
            ]
            if (
                abs(fsum(overlap for _row, overlap in overlaps) - duration)
                > COVERAGE_TOLERANCE_HOURS
            ):
                raise ValueError("solar_weather_coverage_missing")
            energies.append(
                SolarEnergy(
                    source_id,
                    start,
                    duration,
                    fsum(row.dc_kwh * overlap / row.duration_h for row, overlap in overlaps),
                    fsum(row.ac_kwh * overlap / row.duration_h for row, overlap in overlaps),
                )
            )
    return tuple(energies)


def forecast_window(rows, now):
    """Project a stored issue onto the visible planning window without extending any source."""
    sources = defaultdict(list)
    for row in rows:
        sources[row.source_id].append(row)
    grid = horizon(now)
    return tuple(
        row
        for source_id, values in sources.items()
        for row in integrate_intervals(
            values,
            tuple(
                (start, duration)
                for start, duration in grid
                if values[0].start <= start
                and start + timedelta(hours=duration)
                <= values[-1].start + timedelta(hours=values[-1].duration_h)
            ),
            (source_id,),
        )
    )


def _forecast_weather(weather, now, first, end):
    """Retain the known weather identity and form quarters only from overlapping hours."""
    usable = tuple(row for row in weather if row.received_at <= now)
    future = tuple(
        row for row in usable if row.start < end and row.start + timedelta(hours=1) > first
    )
    quarters = tuple(
        row.start + timedelta(minutes=index * FINE_INTERVAL_MINUTES)
        for row in future
        for index in range(QUARTERS_PER_HOUR)
    )
    return usable, future, quarters


def _native_predictions(models, future, location, now):
    """Ask each admitted model independently for native quarter-hour boundary energy."""
    return {
        source_id: {
            instant: energy
            for index in range(QUARTERS_PER_HOUR)
            for instant, energy in model.predict(
                future,
                location,
                known_at=now,
                duration_h=QUARTER_HOURS,
                offset_minutes=index * FINE_INTERVAL_MINUTES,
            ).items()
        }
        for source_id, model in models.items()
    }


def _source_quarter_dc(sources, values, quarter, inverter):
    """Reconstruct aggregated AC production before allocating the DC equivalent by source."""
    measured_ac = fsum(
        values[source.source_id][quarter]
        for source in sources
        if source.measurement_boundary == "ac"
    )
    from_ac = inverter.dc_energy(measured_ac, QUARTER_HOURS, charging=False)
    ac_scale = from_ac / measured_ac if measured_ac else 1
    return {
        source.source_id: values[source.source_id][quarter]
        * (ac_scale if source.measurement_boundary == "ac" else 1)
        for source in sources
    }


def _inverter_quarters(configuration, quarters, values):
    """Convert each native quarter at its declared boundary and share one AC cap."""
    for inverter in configuration.inverters:
        sources = [
            source
            for source in configuration.sources
            if source.inverter_id == inverter.inverter_id and source.source_id in values
        ]
        for quarter in quarters:
            dc = _source_quarter_dc(sources, values, quarter, inverter)
            total = fsum(dc.values())
            ratio = inverter.ac_output(total, QUARTER_HOURS) / total if total else 1
            yield from (
                SolarEnergy(
                    source_id,
                    quarter,
                    QUARTER_HOURS,
                    energy,
                    energy * ratio,
                )
                for source_id, energy in dc.items()
            )


@dataclass(frozen=True)
class LearnedForecastRequest:
    """Model configuration, weather and grid used to project learned production."""

    configuration: object
    location: object
    weather: object
    now: object
    models: object
    planning_origin: object = None
    grid: object = None


def learned_forecast(request):
    """Predict boundary production without PVWatts, then apply declared converter limits.

    AC predictions imply standalone-equivalent DC through declared efficiency.
    This does not reconstruct curtailed/clipped panel potential or hybrid routes.
    A shared inverter receives one common cap after every source prediction.
    Missing model or weather coverage never borrows another model's production.
    Historical replay may supply a separate simulated planning origin. The
    forecast creation and provider knowledge times remain the actual ``now``.
    """
    configuration = request.configuration
    location = request.location
    weather = request.weather
    now = request.now
    models = request.models
    planning_origin = request.planning_origin
    grid = request.grid
    if not models:
        return None
    origin = planning_origin if planning_origin is not None else now
    grid = horizon(origin) if grid is None else grid
    first, end = grid[0][0], grid[-1][0] + timedelta(hours=grid[-1][1])
    usable, future, quarters = _forecast_weather(weather, now, first, end)
    values = _native_predictions(models, future, location, now)
    rows = tuple(_inverter_quarters(configuration, quarters, values))
    return SolarForecast(
        configuration.version,
        location,
        now,
        version([row.__dict__ for row in usable]),
        integrate_intervals(rows, grid, tuple(models)),
        model="solar-xgboost-production-v2",
        quality="shadow",
        calibration_versions=tuple(model.version for model in models.values()),
    )
