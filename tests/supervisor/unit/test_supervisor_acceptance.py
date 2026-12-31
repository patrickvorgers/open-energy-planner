"""The slow Supervisor acceptance path must never acquire a persistent lab or hide data changes."""

import json
import sqlite3
import subprocess
import sys
import traceback
from contextlib import closing
from datetime import UTC, datetime, timedelta
from http.client import IncompleteRead
from pathlib import Path
from types import SimpleNamespace

import pytest

from script.supervisor import check_supervisor, provision_supervisor, supervisor_smoke
from script.supervisor.diagnostics import redact_diagnostics


@pytest.mark.parametrize(
    "secret_field",
    [
        '"password": "two words"',
        "'client_secret': 'two words'",
        json.dumps({"token": 'two "quoted" words\\suffix'}),
        "password=two words with spaces",
        "Authorization: Bearer two words",
    ],
)
def test_supervisor_diagnostics_redact_entire_secret_values(secret_field):
    """Quoted, escaped and unquoted secrets cannot leak suffixes while other lines remain useful."""
    diagnostic = redact_diagnostics(f"Operation rejected\n{secret_field}\nRecovery available")
    assert "Operation rejected" in diagnostic
    assert "Recovery available" in diagnostic
    assert "[redacted credential]" in diagnostic
    for secret_fragment in ("two", "words", "quoted", "suffix", "spaces"):
        assert secret_fragment not in diagnostic


def test_failed_acceptance_diagnostics_are_bounded_and_redacted(tmp_path, monkeypatch):
    """Store reload diagnostics retain the error while excluding credentials from captured output."""
    calls = []

    def run(command, **options):
        """Expose private-looking test credentials only at the subprocess capture boundary."""
        calls.append((command, options))
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=(
                "ERROR [supervisor.store] Repository reload failed\n"
                "https://private:credential@example.invalid/store\n"
                "Authorization: Bearer short-private-value\n"
                "token=another-private-value password=small-secret\n"
                "access_token=short-value SUPERVISOR_TOKEN=short-supervisor\n"
                "refresh_token: short-refresh client_secret=short-client\n" + "a" * 64 + "\n"
            ),
            stderr="",
        )

    monkeypatch.setattr(check_supervisor.subprocess, "run", run)
    compose = ["docker", "compose", "-p", "oep-supervisor-check-owned"]
    check_supervisor.capture_failure(compose, tmp_path)
    command, options = calls[0]
    assert command[: len(compose)] == compose
    assert command[-4:] == ["logs", "--tail", "200", "hassio_supervisor"]
    assert options["timeout"] > 0 and options["capture_output"] and not options["check"]
    report = (tmp_path / "supervisor-failure.log").read_text(encoding="utf-8")
    assert "Repository reload failed" in report
    for credential in (
        "private:credential",
        "short-private-value",
        "another-private-value",
        "small-secret",
        "short-value",
        "short-supervisor",
        "short-refresh",
        "short-client",
        "a" * 64,
    ):
        assert credential not in report


@pytest.mark.parametrize("failure_kind", ["exit", "response"])
def test_supervisor_cli_failures_preserve_redacted_response(monkeypatch, failure_kind):
    """CLI exit and protocol errors remain fatal with useful details but no credentials or command arguments."""
    response = json.dumps(
        {
            "result": "error",
            "message": "Fixture store reload rejected",
            "token": "short-private-token",
            "api_key": "small-key",
            "url": "https://private:credential@example.invalid/store",
            "database_url": "postgresql+psycopg://db-user:db-secret@db.invalid/oep",
        }
    )

    def failed_command(*arguments):
        """Represent the CLI's actual stdout and stderr while keeping all execution inside the unit test."""
        if failure_kind == "exit":
            raise subprocess.CalledProcessError(
                1, list(arguments), output=response, stderr="Authorization: Bearer short-secret"
            )
        return response

    monkeypatch.setattr(provision_supervisor, "run", failed_command)
    with pytest.raises(RuntimeError, match="apps info") as caught:
        provision_supervisor.ha("apps", "info", "--private-option=sentinel-private-argument")
    diagnostic = str(caught.value)
    assert "Fixture store reload rejected" in diagnostic
    for secret in (
        "short-private-token",
        "private:credential",
        "short-secret",
        "db-user:db-secret",
        "small-key",
        "sentinel-private-argument",
    ):
        assert secret not in diagnostic


def test_supervisor_cli_failure_response_is_bounded(monkeypatch):
    """Large CLI error output cannot flood CI while a failed operation remains a failure."""

    def failed_command(*arguments):
        """Provide a large non-secret error body independent of the implementation's bound."""
        raise subprocess.CalledProcessError(
            1, list(arguments), output="diagnostic context " * 1000, stderr=""
        )

    monkeypatch.setattr(provision_supervisor, "run", failed_command)
    with pytest.raises(RuntimeError) as caught:
        provision_supervisor.ha("store", "reload")
    assert len(str(caught.value).split(": ", 1)[1]) == 4096


def _model_history_payloads(days, *, gapped_setup):
    """Build matching live and archived training evidence for the independent scenario mutations."""
    baseline = {
        "model": "weekday-hour-v2",
        "configuration_version": "device-boundary",
        "training_version": "actual-history",
        "issued_at": "2026-01-01T00:00:00+00:00",
        "steps": [{"start": "2026-01-01T00:00:00+00:00", "duration_h": 48, "kwh": 4.8}],
    }
    records = [
        {
            "entity_id": "sensor.oep_test_" + name + "_energy",
            "status": "collecting_forward_accuracy",
            "forecast": {**baseline, "configuration_version": name, "version": name + "-original"},
            "weather_features_used": False,
            "model_selection": {
                "selected": "baseline",
                "completed_windows": 0,
                "training_quality": {"source_hours": 744, "used_hours": 720},
            },
        }
        for name in ("heat_pump", "dishwasher")
    ]
    for record in records:
        record["baseline_forecast"] = record["forecast"]
    archives = [
        {
            "baseline": record["forecast"],
            "ridge": {**record["forecast"], "model": "ridge-v2"},
            **(
                {"weather": {**record["forecast"], "model": "xgboost-weather-v1"}}
                if record["entity_id"] == "sensor.oep_test_heat_pump_energy"
                else {}
            ),
        }
        for record in records
    ]
    detail = (
        "Some appliance forecasts are unavailable. Check the energy sensors and usable history."
    )
    result = {
        "devices": records,
        "status": "partial_history",
        "detail": detail,
        "separated_entities": [record["entity_id"] for record in records],
    }
    responses = {
        "setup": {
            "annual_estimate": {
                "days": days,
                "start": 20000 * 86400,
                "end": (20000 + days + gapped_setup) * 86400,
            }
        },
        "consumers": {"result": result},
        "demand": {
            "forecast": {**baseline, "model": "consumer-composite-v1"},
            "candidate": {**baseline, "model": "consumer-composite-v1"},
            "ridge_status": "partial_history",
        },
    }
    return responses, archives


@pytest.mark.parametrize("setup_days", [27, 28])
@pytest.mark.parametrize(
    "invalid",
    [
        None,
        "promoted",
        "validated_replay",
        "validated_without_replay",
        "weather_missing",
        "fabricated_laundry",
        "short_setup",
        "gapped_setup",
        "wrong_baseline",
        "missing_training",
        "pending_weather",
        "ridge_missing",
        "short_ridge_archive",
        "missing_composite",
        "private_detail",
        "additional_ready",
        "missing_required",
        "separation_missing",
        "stale_archive",
    ],
)
def test_example_model_acceptance_retains_baseline_and_fitted_candidates(
    monkeypatch, invalid, setup_days
):
    """Require archived alternatives and comparable evidence for a validated choice."""
    from copy import deepcopy

    days = 26 if invalid == "short_setup" else setup_days
    responses, archives = _model_history_payloads(days, gapped_setup=invalid == "gapped_setup")
    complete_archives = deepcopy(archives)
    result = responses["consumers"]["result"]
    records = result["devices"]
    if invalid == "additional_ready":
        for name in ("wallbox_a", "wallbox_b", "boiler"):
            records.append(
                {**deepcopy(records[1]), "entity_id": "sensor.oep_test_" + name + "_energy"}
            )
        result["separated_entities"] = [record["entity_id"] for record in records]
    elif invalid == "missing_required":
        records.pop(0)
    elif invalid == "separation_missing":
        result["separated_entities"].pop()
    elif invalid == "stale_archive":
        archives[0]["baseline"] = {**archives[0]["baseline"], "version": "older-original"}
    elif invalid == "promoted":
        records[0]["model_selection"]["selected"] = "weather"
    elif invalid in ("validated_replay", "validated_without_replay"):
        records[0]["status"] = "accuracy_validated"
        records[0]["forecast"] = archives[0]["weather"]
        records[0]["weather_features_used"] = True
        records[0]["model_selection"].update(
            selected="weather",
            completed_windows=1,
            windows=[{"source": "historical_replay"}] if invalid == "validated_replay" else [],
        )
    elif invalid in {"weather_missing", "pending_weather"}:
        del archives[0]["weather"]
    elif invalid == "fabricated_laundry":
        records.append({**records[1], "entity_id": "sensor.oep_test_dryer_energy"})
    elif invalid == "wrong_baseline":
        records[0]["forecast"] = {**records[0]["forecast"], "model": "ridge-v2"}
    elif invalid == "missing_training":
        records[0]["forecast"] = {**records[0]["forecast"], "training_version": None}
    elif invalid == "ridge_missing":
        del archives[1]["ridge"]
    elif invalid == "short_ridge_archive":
        archives[1]["ridge"]["steps"] = [{"duration_h": 47.75}]
    elif invalid == "missing_composite":
        responses["demand"]["candidate"] = None
    elif invalid == "private_detail":
        result["detail"] = "sensor.oep_test_dryer_energy unavailable"
    monkeypatch.setattr(supervisor_smoke, "app_request", lambda route: responses[route])
    monkeypatch.setattr(
        supervisor_smoke, "pending_model_forecasts", lambda: archives, raising=False
    )

    def wait_for_models(operation, _description):
        """Retain asynchronous readiness until the actual weather candidate archive is available."""
        if invalid == "pending_weather":
            assert operation() is None
            archives[:] = complete_archives
        result = operation()
        assert result is not None
        return result

    monkeypatch.setattr(supervisor_smoke, "wait_for", wait_for_models)
    if invalid not in (None, "pending_weather", "additional_ready", "validated_replay"):
        with pytest.raises(AssertionError):
            supervisor_smoke.model_history()
    else:
        supervisor_smoke.model_history()


def test_model_readiness_timeout_identifies_untrained_weather_component(monkeypatch):
    """A pending weather-dependent model remains rejected and its actual fallback is visible on timeout."""
    responses = {
        "setup": {"annual_estimate": {"days": 28, "start": 0, "end": 28 * 86400}},
        "consumers": {
            "result": {
                "devices": [
                    {
                        "entity_id": "sensor.oep_test_heat_pump_energy",
                        "forecast": {"model": "weekday-hour-v2", "training_version": "history"},
                        "weather_features_used": False,
                    }
                ]
            }
        },
    }
    monkeypatch.setattr(supervisor_smoke, "app_request", lambda route: responses[route])

    def expired(operation, _description):
        """Observe one incomplete result, then represent the existing bounded platform deadline."""
        assert operation() is None
        raise RuntimeError("fixture readiness deadline")

    monkeypatch.setattr(supervisor_smoke, "pending_model_forecasts", list, raising=False)
    monkeypatch.setattr(supervisor_smoke, "wait_for", expired)
    with pytest.raises(RuntimeError, match="Actual model readiness") as caught:
        supervisor_smoke.model_history()
    assert "sensor.oep_test_heat_pump_energy" in str(caught.value)
    assert "sensor.oep_test_dishwasher_energy" in str(caught.value)
    assert "weekday-hour-v2" in str(caught.value)
    assert '"weather": false' in str(caught.value)
    assert str(caught.value.__cause__) == "fixture readiness deadline"


def test_acceptance_does_not_operate_on_an_unmarked_environment(monkeypatch):
    """Calling the mutating acceptance script ordinarily fails before any private-engine query."""
    monkeypatch.delenv("OEP_SUPERVISOR_SMOKE", raising=False)

    def unexpected_engine():
        """No Docker request is allowed before the explicit test opt-in."""
        pytest.fail("The unmarked caller reached Docker")

    monkeypatch.setattr(supervisor_smoke, "require_private_engine", unexpected_engine)
    with pytest.raises(RuntimeError, match="dedicated isolated test invocation"):
        supervisor_smoke.main()


def test_acceptance_failure_cleans_only_its_new_project(tmp_path, monkeypatch):
    """A failed first provision removes only its unique test project's resources, never a persistent lab."""
    monkeypatch.setattr(check_supervisor.platform, "machine", lambda: "x86_64")
    monkeypatch.delenv("OEP_DEVELOPER_ENVIRONMENT", raising=False)
    monkeypatch.setattr(check_supervisor.dev, "ROOT", tmp_path)
    monkeypatch.setattr(check_supervisor.dev, "prepare_acceptance_sources", lambda: None)
    monkeypatch.setattr(check_supervisor.dev, "require_local_engine", lambda: "outer-engine")
    monkeypatch.setattr(check_supervisor, "uuid4", lambda: SimpleNamespace(hex="abcdef1234567890"))
    (tmp_path / ".local").mkdir()
    commands = []

    def output(command, **kwargs):
        """Supply independent immutable-source and outer-engine identities without using Docker."""
        return "a" * 40 if command[0] == "git" else "outer-engine"

    def run(command, **kwargs):
        """Fail the cold provision after recording the invocation's ownership boundary."""
        commands.append(command)
        if "exec" in command:
            raise subprocess.CalledProcessError(1, command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(check_supervisor.subprocess, "check_output", output)
    monkeypatch.setattr(check_supervisor.subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        check_supervisor.main()
    assert len(commands) == 6
    assert commands[2][-1] == "failure-diagnostic"
    assert commands[3][-1] == "hassio_supervisor"
    report = tmp_path / "results/ci/supervisor-solver-diagnostic.json"
    assert json.loads(report.read_text())["reason"] == "initial_plan_capture_not_exported"
    assert all(
        command[:4] == ["docker", "compose", "-p", "oep-supervisor-check-abcdef123456"]
        for command in commands[:-1]
    )
    assert commands[-2][-3:] == ["down", "--volumes", "--remove-orphans"]
    assert commands[-1] == ["docker", "image", "rm", "oep-supervisor-check-abcdef123456-dev"]


@pytest.mark.parametrize("focused", [False, True])
def test_installation_update_profile_retains_required_supervisor_phases(
    tmp_path, monkeypatch, focused
):
    """Focus the ARM job without skipping cold provisioning, plan capture, or the real update."""
    monkeypatch.setattr(check_supervisor.platform, "machine", lambda: "x86_64")
    monkeypatch.delenv("OEP_DEVELOPER_ENVIRONMENT", raising=False)
    monkeypatch.setattr(check_supervisor.dev, "ROOT", tmp_path)
    monkeypatch.setattr(check_supervisor.dev, "prepare_acceptance_sources", lambda: None)
    monkeypatch.setattr(check_supervisor.dev, "require_local_engine", lambda: "outer-engine")
    monkeypatch.setattr(
        check_supervisor.subprocess, "check_output", lambda *_args, **_kwargs: "a" * 40
    )
    (tmp_path / ".local").mkdir()
    commands = []
    monkeypatch.setattr(
        check_supervisor.subprocess, "run", lambda command, **_options: commands.append(command)
    )

    check_supervisor.main(install_update_only=focused)

    capture_commands = [
        command for command in commands if "OEP_SUPERVISOR_SOLVER_CAPTURE=1" in command
    ]
    assert [command[command.index("-m") + 1] for command in capture_commands] == (
        []
        if focused
        else ["script.supervisor.provision_supervisor", "script.supervisor.supervisor_smoke"]
    )
    smoke = [command for command in commands if "script.supervisor.supervisor_smoke" in command]
    phases = [command[command.index("script.supervisor.supervisor_smoke") + 1] for command in smoke]
    assert phases == (
        ["capture", "update"] if focused else ["capture", "retained", "retained", "update"]
    )
    assert all(("--install-update-only" in command) == focused for command in smoke)
    assert sum("script.supervisor.provision_supervisor" in command for command in commands) == (
        1 if focused else 3
    )
    assert any("pytest" in command for command in commands) is not focused


@pytest.mark.parametrize("focused", [False, True])
def test_focused_capture_checks_acknowledged_plan_without_waiting_for_models(
    tmp_path, monkeypatch, focused
):
    """Save retained-state evidence and verify ingress and the first plan in both profiles."""
    events = []
    monkeypatch.setenv("OEP_SUPERVISOR_SMOKE", "1")
    monkeypatch.setattr(supervisor_smoke, "require_private_engine", lambda: None)
    monkeypatch.setattr(supervisor_smoke, "DEVELOPER_ROOT", tmp_path)
    options = ["--install-update-only"] if focused else []
    monkeypatch.setattr(sys, "argv", ["supervisor_smoke", "capture", *options])
    for step in ("device_examples", "model_history", "verify_48_hour_plan", "browser_ingress"):
        monkeypatch.setattr(supervisor_smoke, step, lambda step=step: events.append(step))
    monkeypatch.setattr(supervisor_smoke, "retained_state", lambda: {"instance": "fixture"})

    supervisor_smoke.main()

    assert events == [
        "device_examples",
        *([] if focused else ["model_history"]),
        "verify_48_hour_plan",
        "browser_ingress",
    ]
    assert json.loads((tmp_path / "acceptance.json").read_text()) == {"instance": "fixture"}


@pytest.mark.parametrize(
    ("installed", "smoke", "capture_enabled"),
    [(False, True, True), (False, True, False), (False, False, True), (True, True, True)],
)
def test_cold_synthetic_app_arms_failure_capture_before_start(
    tmp_path, monkeypatch, installed, smoke, capture_enabled
):
    """Only a fresh synthetic capture run writes the failure-only opt-in before start."""
    from open_energy_planner.runtime.diagnostics.solver_replay import CAPTURE_ARM, CAPTURE_NEXT

    slug = provision_supervisor.APP_SLUG
    marker = tmp_path / "apps/data" / slug / CAPTURE_ARM
    config = tmp_path / "apps/local/open-energy-planner/config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text('{"version":"0.0.0.dev0"}', encoding="utf-8")
    monkeypatch.setattr(provision_supervisor, "SUPERVISOR_ROOT", tmp_path)
    monkeypatch.setenv("OEP_SUPERVISOR_SMOKE", "1" if smoke else "0")
    monkeypatch.setenv("OEP_SUPERVISOR_SOLVER_CAPTURE", "1" if capture_enabled else "0")
    started = False

    def ha(*command, expected_store_version=None):
        """Inspect the app data at the moment when Supervisor starts the app."""
        nonlocal started
        if command == ("apps",):
            return {"addons": [{"slug": slug}] if installed else []}
        if command == ("apps", "info", slug):
            return {"state": "started" if started else "stopped"}
        if command == ("store", "reload"):
            assert expected_store_version == ("0.0.0.dev0" if smoke else None)
        if command == ("apps", "start", slug):
            assert marker.is_file() is (not installed and smoke and capture_enabled)
            assert not marker.with_name(CAPTURE_NEXT).exists()
            started = True
        return {}

    monkeypatch.setattr(provision_supervisor, "ha", ha)
    provision_supervisor._ensure_app_started(app_changed=False)
    assert started


def _simulate_hard_supervisor_timeout(tmp_path, monkeypatch):
    """Drive the actual host and recovery entry points with an interrupted smoke command."""
    (tmp_path / ".local").mkdir()
    monkeypatch.delenv("OEP_DEVELOPER_ENVIRONMENT", raising=False)
    monkeypatch.setattr(check_supervisor.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(check_supervisor.dev, "ROOT", tmp_path)
    monkeypatch.setattr(check_supervisor.dev, "require_local_engine", lambda: "outer-engine")
    monkeypatch.setattr(check_supervisor.dev, "prepare_acceptance_sources", lambda: None)
    monkeypatch.setattr(
        check_supervisor.subprocess, "check_output", lambda *_args, **_kwargs: "a" * 40
    )
    events = []

    def run(command, **options):
        """Fail the first smoke command and enter the recovery CLI before teardown."""
        if command[-1] == "capture":
            events.append("hard-timeout")
            raise subprocess.TimeoutExpired(command, options["timeout"])
        if command[-1] == "failure-diagnostic":
            events.append("retain")
            assert 0 < options["timeout"] <= 25
            assert options["stdout"] == options["stderr"] == subprocess.DEVNULL
            monkeypatch.setattr(sys, "argv", ["supervisor_smoke", "failure-diagnostic"])
            supervisor_smoke.main()
        if "down" in command:
            events.append("teardown")
        return SimpleNamespace(stdout="", stderr="")

    monkeypatch.setattr(check_supervisor.subprocess, "run", run)
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        check_supervisor.main()
    assert caught.value.cmd[-1] == "capture"
    assert events == ["hard-timeout", "retain", "teardown"]
    return caught.value


def _store_synthetic_solver_failure(data):
    """Create exact typed primary and fallback inputs using the real failure-only capture."""
    from open_energy_planner.optimization.domain import SolveOptions, SolveResult, Status
    from open_energy_planner.runtime.diagnostics.solver_replay import LocalSolveCapture
    from tests.app.solver_regression.synthetic import synthetic_supervisor_problem

    capture = LocalSolveCapture(data)
    assert capture.schedule("failure")
    primary = synthetic_supervisor_problem(True)
    fallback = synthetic_supervisor_problem(False)
    options = SolveOptions(30)
    stop = SolveResult(Status.NO_CANDIDATE, None, "time_limit", 0, 0, None)
    capture_id = capture.store(
        (primary, options, 35), stop, base=(fallback, options, 36), base_reason="time_limit"
    )
    assert capture_id
    return capture_id, primary, fallback


def _assert_replayable_capture(artifact, captured, primary, fallback, *, replay_now):
    """Check exact accepted input bytes and replay through the packaged solver when requested."""
    import asyncio

    from open_energy_planner.runtime.diagnostics.solver_replay import read_capture, replay

    assert artifact.read_bytes() == captured.read_bytes()
    primary_input, fallback_input = read_capture(artifact)
    assert primary_input.problem == primary
    assert fallback_input.problem == fallback
    if replay_now:
        result = asyncio.run(replay(primary_input))
        assert result.plan is not None, result.stop_reason


def _fail_supervisor_smoke(tmp_path, monkeypatch, capture_id, *, hard_timeout):
    """Set up the simulated acceptance failure and prove the primary error survives."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OEP_SUPERVISOR_SMOKE", "1")
    monkeypatch.setenv("OEP_SUPERVISOR_SOLVER_CAPTURE", "1")
    monkeypatch.setenv("OEP_TEST_SOURCE_REVISION", "a" * 40)
    monkeypatch.setattr(sys, "argv", ["supervisor_smoke", "capture"])
    monkeypatch.setattr(supervisor_smoke, "require_private_engine", lambda: None)
    monkeypatch.setattr(supervisor_smoke, "SUPERVISOR_ROOT", tmp_path)
    monkeypatch.setattr(supervisor_smoke, "device_examples", lambda: None)
    monkeypatch.setattr(supervisor_smoke, "model_history", lambda: None)
    monkeypatch.setattr(
        supervisor_smoke,
        "_bounded_last_calculation",
        lambda: {"stop_reason": "time_limit", "capture_id": capture_id},
    )

    def timeout(*_args):
        """Simulate a plan wait that hits its original deadline."""
        raise RuntimeError("Plan acknowledgement timed out")

    monkeypatch.setattr(supervisor_smoke, "wait_for", timeout)
    if hard_timeout:
        error = _simulate_hard_supervisor_timeout(tmp_path, monkeypatch)
    else:
        with pytest.raises(RuntimeError, match="Plan acknowledgement timed out") as caught:
            supervisor_smoke.main()
        error = caught.value
        assert isinstance(error.__cause__, RuntimeError)
    assert "never-export-this" not in str(error)


@pytest.mark.parametrize(
    ("capture_state", "hard_timeout"),
    [
        ("available", False),
        ("missing", False),
        ("oversized", False),
        ("available", True),
        ("missing", True),
    ],
)
def test_initial_amd64_smoke_failure_retains_only_bounded_solver_evidence(
    tmp_path, monkeypatch, capture_state, hard_timeout
):
    """Enter the acceptance capture command and retain evidence without replacing its primary error."""
    from open_energy_planner.runtime.diagnostics.solver_replay import (
        CAPTURE_FILE,
        MAX_CAPTURE_BYTES,
    )

    data = tmp_path / "apps/data" / supervisor_smoke.APP_SLUG
    data.mkdir(parents=True)
    (data / "administration-token").write_text("never-export-this", encoding="utf-8")
    results = tmp_path / "results/ci"
    results.mkdir(parents=True)
    capture_id = None
    if capture_state == "available":
        capture_id, problem, fallback = _store_synthetic_solver_failure(data)
    if capture_state == "oversized":
        with (data / CAPTURE_FILE).open("wb") as stream:
            stream.truncate(MAX_CAPTURE_BYTES + 1)
    _fail_supervisor_smoke(tmp_path, monkeypatch, capture_id, hard_timeout=hard_timeout)
    report = json.loads((results / "supervisor-solver-diagnostic.json").read_text())
    artifact = results / CAPTURE_FILE
    assert report["source_revision"] == "a" * 40
    assert report["planning"]["last_calculation_today"]["stop_reason"] == "time_limit"
    assert not (results / "administration-token").exists()
    if capture_state == "available":
        assert report["status"] == "available"
        assert report["capture_id"] == capture_id
        assert report["matches_latest_calculation"]
        assert report["primary"]["solver_time_limit_seconds"] == 30
        assert report["fallback"]["worker_timeout_seconds"] == 36
        _assert_replayable_capture(
            artifact, data / CAPTURE_FILE, problem, fallback, replay_now=hard_timeout
        )
    else:
        assert report["status"] == "unavailable"
        assert report["reason"] == (
            "no_failed_solve_captured"
            if capture_state == "missing"
            else "invalid_or_unreadable_capture"
        )
        assert not artifact.exists()


def test_stopped_snapshot_checks_every_application_table(tmp_path, monkeypatch):
    """An additional table with binary/unknown data must participate in equality proof just like archived plans."""
    monkeypatch.setattr(supervisor_smoke, "SUPERVISOR_ROOT", tmp_path)
    data = tmp_path / "apps/data/local_open_energy_planner"
    data.mkdir(parents=True)
    with closing(sqlite3.connect(data / "archive.sqlite3")) as connection, connection:
        connection.execute("CREATE TABLE oep_archive_plans (id TEXT PRIMARY KEY)")
        connection.execute("INSERT INTO oep_archive_plans VALUES ('original')")
        connection.execute("CREATE TABLE future_feature (payload BLOB, value REAL)")
        connection.execute("INSERT INTO future_feature VALUES (?, NULL)", (b"original",))
    before = supervisor_smoke.database_rows()
    assert set(before) == {"oep_archive_plans", "future_feature"}
    assert supervisor_smoke.database_rows() == before
    with closing(sqlite3.connect(data / "archive.sqlite3")) as connection, connection:
        connection.execute("UPDATE future_feature SET payload = ?", (b"changed",))
    after = supervisor_smoke.database_rows()
    assert after["oep_archive_plans"] == before["oep_archive_plans"]
    assert after["future_feature"] != before["future_feature"]


def test_running_plan_snapshot_queries_only_the_plan_archive(tmp_path, monkeypatch):
    """Online retention evidence skips unrelated rows without changing plan fingerprints."""
    monkeypatch.setattr(supervisor_smoke, "SUPERVISOR_ROOT", tmp_path)
    data = tmp_path / "apps/data/local_open_energy_planner"
    data.mkdir(parents=True)
    with closing(sqlite3.connect(data / "archive.sqlite3")) as connection, connection:
        connection.execute("CREATE TABLE oep_archive_plans (id TEXT)")
        connection.execute("INSERT INTO oep_archive_plans VALUES ('second'), ('first')")
        connection.execute("CREATE TABLE unrelated (payload BLOB)")
        connection.execute("INSERT INTO unrelated VALUES (zeroblob(1024))")
    complete = supervisor_smoke.database_rows()
    statements = []
    connect = sqlite3.connect

    def trace(*arguments, **options):
        """Trace the real read-only SQLite connection."""
        connection = connect(*arguments, **options)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(supervisor_smoke.sqlite3, "connect", trace)
    assert supervisor_smoke.database_rows(plans_only=True) == {
        "oep_archive_plans": complete["oep_archive_plans"],
    }
    assert statements == ["PRAGMA query_only=ON", "BEGIN", 'SELECT * FROM "oep_archive_plans"']


def test_update_rejects_an_ambiguous_source_before_stopping_the_app(monkeypatch):
    """A mutable branch name cannot be stamped as the updated component's immutable test provenance."""
    monkeypatch.setenv("OEP_TEST_SOURCE_REVISION", "main")

    def unexpected_supervisor(*arguments):
        """An invalid source identity must fail before any app or Core mutation."""
        pytest.fail("Supervisor was called for an invalid source revision")

    monkeypatch.setattr(supervisor_smoke, "ha", unexpected_supervisor)
    with pytest.raises(ValueError, match="exact tested Git commit"):
        supervisor_smoke.update()


@pytest.mark.parametrize(
    ("elapsed_minutes", "missing_last_quarter"), [(0, False), (7, False), (7, True)]
)
def test_48_hour_proof_rejects_pending_and_pre_update_plan_receipts(
    monkeypatch, elapsed_minutes, missing_last_quarter
):
    """Accept an elapsed first quarter and reject a short plan or an invalid receipt."""
    quarter_start = datetime(2026, 11, 25, 19, tzinfo=UTC)
    first_start = quarter_start + timedelta(minutes=elapsed_minutes)
    intervals = [
        {"start": first_start.isoformat(), "duration_h": (15 - elapsed_minutes) / 60},
        *[
            {
                "start": (quarter_start + timedelta(minutes=15 * index)).isoformat(),
                "duration_h": 0.25,
            }
            for index in range(1, 192 - missing_last_quarter)
        ],
    ]
    statuses = iter(
        [
            {"plan_id": None, "acknowledged_plan": None},
            {"plan_id": "new", "acknowledged_plan": "old"},
            {"plan_id": "old", "acknowledged_plan": "old"},
            {"plan_id": "new", "acknowledged_plan": "new"},
        ]
    )
    requested = []

    def request(route):
        """Return the original and new plans only when the acceptance poll reads them."""
        requested.append(route)
        if route == "ha/plan-status":
            return next(statuses)
        if route == "plans/old":
            return {"generated_at": "2026-11-25T18:00:00+00:00"}
        assert route == "plans/new"
        return {
            "generated_at": "2026-11-25T19:00:00+00:00",
            "expected_flows": [{}] * len(intervals),
            "input_snapshot": {"problem": {"intervals": intervals}},
        }

    monkeypatch.setattr(supervisor_smoke, "app_request", request)
    monkeypatch.setattr(provision_supervisor, "sleep", lambda _seconds: None)
    if missing_last_quarter:
        with pytest.raises(AssertionError, match="does not reach the 48-hour horizon"):
            supervisor_smoke.verify_48_hour_plan(generated_after=quarter_start)
    else:
        supervisor_smoke.verify_48_hour_plan(generated_after=quarter_start)
    assert requested == [
        "ha/plan-status",
        "ha/plan-status",
        "ha/plan-status",
        "plans/old",
        "ha/plan-status",
        "plans/new",
    ]


@pytest.mark.parametrize(
    ("phase", "reason", "expected_reason", "title"),
    [
        ("not_ready", "report_expired", "report_expired", "Required measurements are unavailable"),
        (
            "not_ready",
            "waiting_for_measurements",
            "waiting_for_measurements",
            "Waiting for planning inputs",
        ),
        (
            "not_ready",
            "installation_measurements_pending",
            "installation_measurements_pending",
            "Waiting for planning inputs",
        ),
        (
            "not_ready",
            "required_measurement_expired",
            "required_measurement_expired",
            "Required measurements are unavailable",
        ),
        (
            "not_ready",
            "publication_inputs_expired",
            "publication_inputs_expired",
            "Planning inputs expired before publication",
        ),
        ("failed", "candidate_rejected", "candidate_rejected", "Planning is blocked"),
        (
            "not_ready",
            "appliance_forecast_boundary_unavailable",
            "appliance_forecast_boundary_unavailable",
            "Waiting for consumption forecasts",
        ),
        (
            "not_ready",
            "ev_forecast_boundary_unavailable",
            "ev_forecast_boundary_unavailable",
            "Forecast coverage is unavailable",
        ),
        (
            "failed",
            "consumption_objective_rejected",
            "consumption_objective_rejected",
            "Planning is blocked",
        ),
        ("private-phase", "password=secret-example", "other", "Planning is blocked"),
    ],
)
def test_missing_plan_receipt_reports_readiness_without_plan_ids(
    monkeypatch, phase, reason, expected_reason, title
):
    """Keep useful stop codes visible without leaking untrusted phase, reason or plan IDs."""
    status = {
        "plan_id": "private-plan",
        "acknowledged_plan": "private-old-plan",
        "planning": {"status": phase, "reason": reason},
        "enabled": True,
    }

    def request(route):
        """Keep the receipt unconfirmed and supply a separate solver timeout record."""
        if route == "ha/plan-status":
            return status
        assert route == "planning-performance"
        return {
            "calculations": [
                {
                    "id": "private-calculation",
                    "stop_reason": "time_limit",
                    "first_candidate_seconds": None,
                }
            ]
        }

    monkeypatch.setattr(supervisor_smoke, "app_request", request)
    monkeypatch.setattr(
        supervisor_smoke, "_bounded_last_calculation", supervisor_smoke._last_calculation
    )

    def poll(operation, _description):
        """Read one unacknowledged plan and simulate the bounded poll timing out."""
        assert operation() is None
        raise RuntimeError("Plan acknowledgement timed out")

    monkeypatch.setattr(supervisor_smoke, "wait_for", poll)
    with pytest.raises(RuntimeError, match=title) as caught:
        supervisor_smoke.verify_48_hour_plan()
    summary = json.loads(str(caught.value).split("Last planning state: ", 1)[1])
    assert summary["phase"] == (None if phase == "private-phase" else phase)
    assert summary["reason"] == expected_reason
    assert summary["last_calculation_today"] == {
        "stop_reason": "time_limit",
        "first_candidate_seen": False,
    }
    assert '"has_plan": true' in str(caught.value)
    assert '"has_matching_receipt": false' in str(caught.value)
    assert "private-plan" not in str(caught.value)
    assert "private-old-plan" not in str(caught.value)
    assert "private-calculation" not in str(caught.value)
    assert "secret-example" not in str(caught.value)


@pytest.mark.parametrize("lookup_failure", ["supervisor", "http", "deadline"])
def test_missing_plan_receipt_survives_failed_performance_lookup(monkeypatch, lookup_failure):
    """Retain the saved timeout and readiness when optional evidence fails or stalls."""

    def request(route):
        """Supply the expired measurement state before simulating a failed lookup."""
        if route == "ha/plan-status":
            return {
                "plan_id": None,
                "acknowledged_plan": None,
                "planning": {"status": "not_ready", "reason": "report_expired"},
            }
        assert route == "planning-performance"
        if lookup_failure == "http":
            raise IncompleteRead(b"private details", 10)
        raise RuntimeError("Supervisor command failed (private details)")

    def poll(operation, _description):
        """Read the readiness state and simulate the receipt deadline expiring."""
        assert operation() is None
        raise RuntimeError("Plan acknowledgement timed out")

    monkeypatch.setattr(supervisor_smoke, "app_request", request)
    monkeypatch.setattr(supervisor_smoke, "wait_for", poll)
    if lookup_failure == "deadline":

        def stalled_lookup(command, *, timeout, stdout, stderr, check):
            """Simulate a child process that exceeds the diagnostic deadline."""
            assert 0 < timeout <= 10
            assert stdout == subprocess.PIPE and stderr == subprocess.DEVNULL and check
            raise subprocess.TimeoutExpired(command, timeout)

        monkeypatch.setattr(supervisor_smoke.subprocess, "run", stalled_lookup)
    else:
        monkeypatch.setattr(
            supervisor_smoke, "_bounded_last_calculation", supervisor_smoke._last_calculation
        )
    with pytest.raises(RuntimeError, match="Plan acknowledgement timed out") as caught:
        supervisor_smoke.verify_48_hour_plan()
    diagnostics = str(caught.value)
    summary = json.loads(diagnostics.split("Last planning state: ", 1)[1])
    assert summary["reason"] == "report_expired"
    assert summary["last_calculation_today"] is None
    assert "private details" not in diagnostics


@pytest.mark.parametrize("delayed", [False, True])
@pytest.mark.parametrize("update_stops", [False, True])
@pytest.mark.parametrize("verify_models", [False, True])
def test_update_observes_stopped_state_before_both_database_snapshots(
    tmp_path, monkeypatch, delayed, update_stops, verify_models
):
    """Wait for stopped-state confirmation before each database snapshot.

    The stuck post-update case takes the baseline snapshot, then times out before
    the second database read and any restart or completion checks.
    """
    revision = "a" * 40
    monkeypatch.setenv("OEP_TEST_SOURCE_REVISION", revision)
    monkeypatch.setattr(supervisor_smoke, "SUPERVISOR_ROOT", tmp_path)
    app = tmp_path / "apps/local/open-energy-planner"
    integration = tmp_path / "homeassistant/custom_components/open_energy_planner"
    (app / "src/open_energy_planner").mkdir(parents=True)
    integration.mkdir(parents=True)
    for path in (app / "config.yaml", integration / "manifest.json"):
        path.write_text('{"version": "old"}')
    elapsed_seconds = 0

    def advance_clock(seconds):
        """Advance real polling delays deterministically without waiting on the wall clock."""
        nonlocal elapsed_seconds
        elapsed_seconds += seconds

    monkeypatch.setattr(provision_supervisor, "sleep", advance_clock)
    monkeypatch.setattr(provision_supervisor, "monotonic", lambda: elapsed_seconds)
    phase = "running"
    pending_states = iter(())
    snapshots = []

    def supervisor(*arguments, expected_store_version=None):
        """Model cached state lag and the upstream update's restoration of its observed initial state."""
        nonlocal phase, pending_states
        if arguments[:2] == ("apps", "stop"):
            phase = "stopping"
            pending_states = iter(["started", "stopped"] if delayed else ["stopped"])
        elif arguments[:2] == ("apps", "info"):
            if phase == "updating" and not update_stops:
                return {"state": "started", "update_available": True}
            if phase in ("stopping", "updating"):
                state = next(pending_states)
                if state == "stopped":
                    phase = "stopped" if phase == "stopping" else "updated_stopped"
                return {"state": state, "update_available": True}
            return {"state": "stopped", "update_available": True}
        elif arguments[:2] == ("apps", "update"):
            assert phase == "stopped" and snapshots == ["stopped"]
            phase = "updating"
            pending_states = iter(["unknown", "stopped"] if delayed else ["stopped"])
        elif arguments[:2] == ("core", "restart"):
            assert phase == "updated_stopped"
            assert snapshots == ["stopped", "updated_stopped"]
        elif arguments[:2] == ("store", "reload"):
            assert expected_store_version == "0.0.0.dev1"
        elif arguments[:2] != ("apps", "start"):
            pytest.fail("Unexpected Supervisor operation")
        return {}

    def snapshot():
        """Require quiescence before reading either complete database image."""
        assert phase in ("stopped", "updated_stopped")
        snapshots.append(phase)
        return {"retained_table": ["original record"]}

    monkeypatch.setattr(supervisor_smoke, "ha", supervisor)
    monkeypatch.setattr(supervisor_smoke, "database_rows", snapshot)
    catalogue_statuses = iter(
        [
            {"revision": None, "confirmed_at": None},
            {"revision": "new-catalogue", "confirmed_at": "2026-11-25T18:00:00+00:00"},
        ]
    )
    checks = []

    def app_request(route, *, data=None):
        """Require a refresh request with the standard POST after proving retention."""
        checks.append(route)
        if route == "replan":
            assert data == b""
            return {}
        assert data is None
        if route == "ha/catalogue/refresh":
            return next(catalogue_statuses)
        assert route == "version"
        return {
            "status": "matched",
            "app": {
                "version": "0.0.0.dev1",
                "build": None,
                "revision": revision,
                "release_tag": None,
            },
            "integration": {"version": "0.0.0.dev1", "build": None},
        }

    monkeypatch.setattr(supervisor_smoke, "app_request", app_request)
    monkeypatch.setattr(
        supervisor_smoke,
        "verify_retained",
        lambda *, verify_models: checks.append(("retained", verify_models)),
    )
    monkeypatch.setattr(
        supervisor_smoke,
        "verify_48_hour_plan",
        lambda *, generated_after: checks.append(("planned", generated_after.tzinfo)),
    )
    monkeypatch.setattr(supervisor_smoke, "browser_ingress", lambda: checks.append("ingress"))
    if update_stops:
        supervisor_smoke.update(verify_models=verify_models)
        assert snapshots == ["stopped", "updated_stopped"]
        assert checks == [
            "version",
            "ha/catalogue/refresh",
            "ha/catalogue/refresh",
            ("retained", verify_models),
            "replan",
            ("planned", UTC),
            "ingress",
        ]
    else:
        with pytest.raises(RuntimeError, match="stopped updated app before database comparison"):
            supervisor_smoke.update()
        assert snapshots == ["stopped"]
        assert checks == [] and phase == "updating"


def test_update_stop_timeout_prevents_snapshot_and_source_changes(tmp_path, monkeypatch):
    """Never continue with an app whose stopped state has not been observed within the bound."""
    monkeypatch.setenv("OEP_TEST_SOURCE_REVISION", "a" * 40)
    monkeypatch.setattr(supervisor_smoke, "SUPERVISOR_ROOT", tmp_path)
    clock = iter([0, 0, 181])
    monkeypatch.setattr(provision_supervisor, "monotonic", lambda: next(clock))
    monkeypatch.setattr(provision_supervisor, "sleep", lambda _seconds: None)
    operations = []

    def supervisor(*arguments):
        """Accept a stop request but never publish its stopped state."""
        operations.append(arguments[:2])
        return {"state": "started"}

    def unexpected_snapshot():
        """Refuse reading the database while a writer may still be active."""
        pytest.fail("Database read before stopped state")

    monkeypatch.setattr(supervisor_smoke, "ha", supervisor)
    monkeypatch.setattr(supervisor_smoke, "database_rows", unexpected_snapshot)
    with pytest.raises(RuntimeError, match="stopped app before update snapshot"):
        supervisor_smoke.update()
    assert operations == [("apps", "stop"), ("apps", "info")]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("failure", ["report", "compose_down", "image_remove", "image_status"])
@pytest.mark.parametrize("primary_failure", [False, True])
def test_acceptance_cleanup_attempts_every_owned_resource_despite_an_earlier_cleanup_failure(
    tmp_path, monkeypatch, failure, primary_failure
):
    """All cleanup runs and its failures cannot mask a primary acceptance failure."""
    monkeypatch.delenv("OEP_DEVELOPER_ENVIRONMENT", raising=False)
    monkeypatch.setattr(check_supervisor.dev, "ROOT", tmp_path)
    monkeypatch.setattr(check_supervisor.dev, "prepare_acceptance_sources", lambda: None)
    monkeypatch.setattr(check_supervisor.dev, "require_local_engine", lambda: "outer-engine")
    monkeypatch.setattr(check_supervisor, "uuid4", lambda: SimpleNamespace(hex="abcdef1234567890"))
    monkeypatch.setattr(
        check_supervisor.subprocess, "check_output", lambda *args, **kwargs: "a" * 40
    )
    (tmp_path / ".local").mkdir()
    commands = []
    original_write = Path.write_text

    def write(path, *arguments, **kwargs):
        """Fail only timing-report output, leaving temporary Compose setup intact."""
        if failure == "report" and path.name == "supervisor-timings.json":
            raise OSError("Report directory became unavailable")
        return original_write(path, *arguments, **kwargs)

    def run(command, **kwargs):
        """Record cleanup attempts and simulate a daemon timeout during Compose down."""
        commands.append(command)
        if primary_failure and "exec" in command:
            raise ValueError("Original acceptance failure")
        if failure == "compose_down" and "down" in command:
            raise subprocess.TimeoutExpired(command, 1200)
        if failure == "image_remove" and command[:3] == ["docker", "image", "rm"]:
            raise subprocess.TimeoutExpired(command, 60)
        if failure == "image_status" and command[:3] == ["docker", "image", "rm"]:
            if kwargs.get("check"):
                raise subprocess.CalledProcessError(1, command)
            return SimpleNamespace(returncode=1)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(Path, "write_text", write)
    monkeypatch.setattr(check_supervisor.subprocess, "run", run)
    expected = (
        ValueError
        if primary_failure
        else {
            "report": OSError,
            "compose_down": subprocess.TimeoutExpired,
            "image_remove": subprocess.TimeoutExpired,
            "image_status": subprocess.CalledProcessError,
        }[failure]
    )
    with pytest.raises(expected) as captured:
        check_supervisor.main()
    if primary_failure:
        assert str(captured.value) == "Original acceptance failure"
        assert any("Supervisor cleanup failed:" in note for note in captured.value.__notes__)
    assert commands[-2][-3:] == ["down", "--volumes", "--remove-orphans"]
    assert commands[-1] == ["docker", "image", "rm", "oep-supervisor-check-abcdef123456-dev"]


def test_retained_state_detects_replaced_or_missing_administration_token(tmp_path, monkeypatch):
    """Detect changed authority, old Recorder evidence or consumers while ignoring transient catalogue versions."""
    monkeypatch.setattr(supervisor_smoke, "SUPERVISOR_ROOT", tmp_path)
    core = tmp_path / "homeassistant"
    (core / ".storage").mkdir(parents=True)
    (core / ".storage/core.config_entries").write_text(json.dumps({"data": {"entries": []}}))
    for name in ("configuration.yaml", "automations.yaml"):
        (core / name).write_text("original")
    token = tmp_path / "apps/data/local_open_energy_planner/administration-token"
    token.parent.mkdir(parents=True)
    token.write_bytes(b"original-private-authority")
    original_consumers = [
        {"entity_id": "sensor.washer", "weather_sensitive": False},
        {"entity_id": "sensor.heat_pump", "weather_sensitive": True},
    ]
    consumers = {"selected": original_consumers, "version": "initial-catalogue"}
    history = {
        "hour": [{"start": 100, "sum": 50, "state": 1050}],
        "5minute": [{"start": 200, "sum": 75, "state": 1075}],
    }
    monkeypatch.setattr(
        supervisor_smoke,
        "app_request",
        lambda route: (
            {"instance_id": "original"}
            if route == "snapshot"
            else consumers
            if route == "consumers"
            else {
                "installation": {},
                "solar": {},
                "demand": {},
                "version": "saved",
                "configuration_version": "saved",
            }
        ),
    )
    monkeypatch.setattr(
        supervisor_smoke,
        "ha_preferences",
        lambda **kwargs: {
            "energy/get_prefs": {},
            "config/entity_registry/list": [],
            "config/device_registry/list": [],
            "recorder_history": json.loads(json.dumps(history)),
        },
    )

    def plan_snapshot(*, plans_only):
        """The running-state check only needs plan retention."""
        assert plans_only
        return {"oep_archive_plans": []}

    monkeypatch.setattr(supervisor_smoke, "database_rows", plan_snapshot)
    before = supervisor_smoke.retained_state()
    assert "original-private-authority" not in json.dumps(before)
    assert supervisor_smoke.retained_state() == before
    consumers["version"] = "refreshed-catalogue-after-restart"
    consumers["selected"] = list(reversed(original_consumers))
    assert supervisor_smoke.retained_state() == before
    consumers["selected"] = [{"entity_id": "sensor.dishwasher", "weather_sensitive": False}]
    assert supervisor_smoke.retained_state() != before
    consumers["selected"] = original_consumers
    history["5minute"][0]["sum"] = 76
    assert supervisor_smoke.retained_state() != before
    history["5minute"][0]["sum"] = 75
    history["hour"] = []
    assert supervisor_smoke.retained_state() != before
    history["hour"] = [{"start": 100, "sum": 50, "state": 1050}]
    assert supervisor_smoke.retained_state() == before
    token.write_bytes(b"replacement-private-authority")
    assert supervisor_smoke.retained_state() != before
    token.unlink()
    with pytest.raises(FileNotFoundError):
        supervisor_smoke.retained_state()


@pytest.mark.parametrize("temporary_failure", ["missing_table", "locked"])
def test_pending_forecast_sqlite_timeout_keeps_bounded_chained_diagnostics(
    tmp_path, monkeypatch, temporary_failure
):
    """Real SQLite failures remain retryable without leaking raw messages through the final traceback."""
    directory = tmp_path / "apps/data" / supervisor_smoke.APP_SLUG
    directory.mkdir(parents=True)
    connect = sqlite3.connect
    writer = connect(directory / "archive.sqlite3")
    if temporary_failure == "locked":
        writer.execute("CREATE TABLE oep_documents (namespace TEXT, name TEXT, payload TEXT)")
        writer.commit()
        writer.execute("BEGIN EXCLUSIVE")

    def immediate_lock_check(*arguments, **keywords):
        """Expose the real SQLite lock immediately without changing production connection budgets."""
        return connect(*arguments, **keywords, timeout=0)

    def bounded_wait(operation, description):
        """Exercise the real retry and timeout chain with a deterministic one-attempt deadline."""
        return provision_supervisor.wait_for(operation, description, timeout=1)

    monkeypatch.setattr(supervisor_smoke, "SUPERVISOR_ROOT", tmp_path)
    monkeypatch.setattr(supervisor_smoke.sqlite3, "connect", immediate_lock_check)
    monkeypatch.setattr(
        supervisor_smoke,
        "app_request",
        lambda route: (
            {"annual_estimate": {"days": 28, "start": 0, "end": 28 * 86400}}
            if route == "setup"
            else {}
        ),
    )
    clock = iter((0.0, 0.0, 2.0))
    monkeypatch.setattr(provision_supervisor, "monotonic", lambda: next(clock))
    monkeypatch.setattr(provision_supervisor, "sleep", lambda _seconds: None)
    monkeypatch.setattr(supervisor_smoke, "wait_for", bounded_wait)
    try:
        with pytest.raises(RuntimeError, match="Actual model readiness:") as caught:
            supervisor_smoke.model_history()
    finally:
        writer.close()
    timeout = caught.value.__cause__
    assert str(timeout) == (
        "Timed out waiting for actual history-trained appliance alternatives and matched daily model selection"
    )
    retryable = timeout.__cause__
    assert str(retryable) == "Pending forecast captures are not ready."
    assert isinstance(retryable.__context__, sqlite3.OperationalError)
    raw_message = {
        "missing_table": "no such table: oep_documents",
        "locked": "database is locked",
    }[temporary_failure]
    assert str(retryable.__context__) == raw_message
    diagnostic = "".join(traceback.format_exception(caught.value))
    assert "Actual model readiness: {}" in diagnostic
    assert str(timeout) in diagnostic
    assert "Pending forecast captures are not ready." in diagnostic
    assert raw_message not in diagnostic
    assert "sqlite3.OperationalError" not in diagnostic
    assert retryable.__cause__ is None and retryable.__suppress_context__


@pytest.mark.parametrize("temporary_failure", ["missing_table", "locked"])
def test_wait_for_retries_actual_pending_forecast_sqlite_read(
    tmp_path, monkeypatch, temporary_failure
):
    """The existing poll retries an actual missing-table or locked read and accepts the repaired archive."""
    directory = tmp_path / "apps/data" / supervisor_smoke.APP_SLUG
    directory.mkdir(parents=True)
    connect = sqlite3.connect
    writer = connect(directory / "archive.sqlite3")
    if temporary_failure == "locked":
        writer.execute(
            "CREATE TABLE oep_documents (namespace TEXT, name TEXT, payload BLOB, encoding INTEGER)"
        )
        writer.commit()
        writer.execute("BEGIN EXCLUSIVE")
    expected = {"baseline": {"model": "weekday-hour-v2"}}
    failures, repairs = [], []

    def immediate_lock_check(*arguments, **keywords):
        """Expose the real SQLite lock immediately without changing production connection budgets."""
        return connect(*arguments, **keywords, timeout=0)

    def read_pending():
        """Observe real SQLite failures independently of the returned model document."""
        try:
            return supervisor_smoke.pending_model_forecasts()
        except RuntimeError as error:
            failures.append(type(error.__context__))
            raise

    def repair_after_first_attempt(_seconds):
        """Publish the archive schema/row only after the first genuine failed read."""
        assert not repairs
        repairs.append(temporary_failure)
        if temporary_failure == "missing_table":
            writer.execute(
                "CREATE TABLE oep_documents (namespace TEXT, name TEXT, payload BLOB, encoding INTEGER)"
            )
        writer.execute(
            "INSERT INTO oep_documents VALUES (?, ?, ?, ?)",
            (
                "demand",
                "accuracy-pending-fixture.json",
                json.dumps({"capture": {"forecasts": expected}}).encode("utf-8"),
                0,
            ),
        )
        writer.commit()

    monkeypatch.setattr(supervisor_smoke, "SUPERVISOR_ROOT", tmp_path)
    monkeypatch.setattr(supervisor_smoke.sqlite3, "connect", immediate_lock_check)
    # The repair hook bounds retries independently of host scheduling delays.
    monkeypatch.setattr(provision_supervisor, "monotonic", lambda: 0.0)
    monkeypatch.setattr(provision_supervisor, "sleep", repair_after_first_attempt)
    try:
        actual = provision_supervisor.wait_for(read_pending, "retained pending captures", timeout=1)
    finally:
        writer.close()
    assert actual == [expected]
    assert failures == [sqlite3.OperationalError]
    assert repairs == [temporary_failure]
