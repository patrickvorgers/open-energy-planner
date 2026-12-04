"""Retain measured cycles when the real demand forecast reaches appliance scheduling."""

from copy import deepcopy
from datetime import timedelta
from itertools import accumulate

import pytest

from open_energy_planner.appliances.cycles.model import restore_profile
from open_energy_planner.appliances.cycles.service import ApplianceService
from open_energy_planner.demand.calculation.model import DemandConfiguration, EnergyTerm
from open_energy_planner.demand.runtime import DemandRuntime
from open_energy_planner.demand.storage import DemandStore
from open_energy_planner.history.model import EnergyHistory, EnergyHour
from open_energy_planner.installation.model import InstallationProblem
from open_energy_planner.installation.validation import validate
from open_energy_planner.optimization.adapters.highs.solver import HighsSolver
from open_energy_planner.optimization.domain import Interval
from open_energy_planner.planning import InputSnapshot
from open_energy_planner.weather.model import TemperatureHour
from tests.app.appliance.support import ENTITY, NOW, next_batch, readings, start_fine


def _constant_history(entity, hourly_kwh):
    """Use independent measured meter totals across nine complete calendar days."""
    hours = 9 * 24
    start = NOW - timedelta(hours=hours + 1)
    totals = accumulate((hourly_kwh,) * hours, initial=100)
    return EnergyHistory(
        entity,
        tuple(
            EnergyHour(start + timedelta(hours=index), total, total)
            for index, total in enumerate(totals)
        ),
    )


def _build_component_forecast(consumer):
    """Capture the real app worker inputs and install its accepted household/component issue."""
    store = DemandStore(consumer.documents)
    store.save(DemandConfiguration("UTC", 3650, (EnergyTerm("sensor.house", 1),)))
    runtime = DemandRuntime(store)
    runtime.consumers = consumer
    runtime.histories["sensor.house"] = _constant_history("sensor.house", 0.5)
    runtime.data_versions["sensor.house"] = "measured-household"
    consumer.histories[ENTITY] = _constant_history(ENTITY, 0.05)
    runtime.set_weather_location((52.0, 5.0))
    runtime.set_live_weather(
        tuple(TemperatureHour(NOW + timedelta(hours=index), 5, NOW) for index in range(72)),
        "a" * 64,
        NOW + timedelta(hours=6),
    )
    assert runtime.install(runtime.build(runtime.job(NOW)), NOW)
    assert consumer.weather_reference == "a" * 64
    assert consumer.result["devices"][0]["entity_id"] == ENTITY
    return runtime


def _verify_failed_capture_cannot_change_forecast(service, runtime, monkeypatch):
    """Fail after writing the new cycle, before saving the appliance checkpoint."""
    before_state = deepcopy(service.state)
    before_forecast = deepcopy(runtime.consumers.result)
    write = service.documents.write

    def fail_before_checkpoint(key, value):
        """Interrupt the commit after the raw evidence is inserted."""
        if key == "appliance-progress.json":
            raise OSError("Synthetic Recorder checkpoint outage")
        write(key, value)

    with monkeypatch.context() as patch:
        patch.setattr(service.documents, "write", fail_before_checkpoint)
        with pytest.raises(OSError, match="Recorder checkpoint outage"):
            next_batch(service, readings(cycles=1), NOW)
    assert service.state == before_state
    restored = ApplianceService(service.documents, service.consumers)
    assert restored.state == before_state
    assert not list(service.documents.iter_prefix("appliance-detected-"))
    assert runtime.consumers.result == before_forecast


@pytest.mark.parametrize("interrupted", [False, True])
def test_retained_recorder_cycle_replaces_actual_component_forecast(
    service, monkeypatch, interrupted
):
    """Join real Recorder admission, Demand components and a validated scheduled appliance cycle."""
    runtime = _build_component_forecast(service.consumers)
    start_fine(service, NOW - timedelta(days=3), NOW, NOW)
    if interrupted:
        _verify_failed_capture_cannot_change_forecast(service, runtime, monkeypatch)
    next_batch(service, readings(cycles=1), NOW)
    assert len(list(service.documents.iter_prefix("appliance-detected-"))) == 1
    service.configure(ENTITY, True)
    task = service.submit(ENTITY, "ready", NOW, NOW + timedelta(hours=6), NOW)
    cycle = restore_profile(task["profile"])
    assert cycle.energy_kwh == pytest.approx(0.5)
    assert cycle.duration_seconds == 75 * 60
    original = InstallationProblem(
        tuple(Interval(NOW + timedelta(hours=index), 1, 0.2, 0, 0.5) for index in range(6)),
        (),
        (),
        (),
        3000,
        3000,
    )
    snapshot = InputSnapshot(
        "boundary", "installation", NOW, "measurement", "demand", "prices", original
    )
    prepared = service.prepare(snapshot, runtime, NOW)
    assert [(work.task_id, work.entity_id) for work in prepared.problem.appliances] == [
        (task["id"], ENTITY)
    ]
    forecasts = service.consumers.result
    assert prepared.appliance_evidence == (forecasts["residual_baseline"],)
    device = next(part for part in prepared.load_components if part.entity_id == ENTITY)
    assert device.forecast_version == forecasts["devices"][0]["baseline_forecast"]["version"]
    assert sum(step.kwh for step in device.forecast_steps) == pytest.approx(0.3)
    assert sum(step.kwh for step in device.steps) == pytest.approx(0)
    assert sum(step.load_kwh for step in prepared.problem.intervals) == pytest.approx(2.7)

    result = HighsSolver().solve(prepared.problem)
    validate(prepared.problem, result.plan)
    assert sum(flow.grid_import for flow in result.plan.flows) == pytest.approx(3.2)
    starts = dict(result.plan.appliance_starts)
    assert set(starts) == {task["id"]}
    assert NOW <= starts[task["id"]] <= NOW + timedelta(hours=6, seconds=-cycle.duration_seconds)

    runtime.set_weather_location((51.0, 6.0))
    fallback = service.prepare(snapshot, runtime, NOW)
    assert fallback.problem == original
    assert service.state["tasks"][ENTITY]["profile"] == task["profile"]
