"""Preserve exact test selection and stop packaged-load failures before long suites."""

import json
import runpy
import subprocess
import sys
from pathlib import Path

import pytest

from script.ci import check_images
from script.ci.pytest_suites import pytest_arguments
from tests.ci.browser_evidence import write_browser_evidence


def test_ha_image_default_uses_the_same_directory_runner_as_compose():
    """A bare image cannot retain a deleted scenario path while Compose masks its stale default."""
    recipe = (Path(__file__).resolve().parents[2] / "Dockerfile.chain-test").read_text(
        encoding="utf-8"
    )
    command = next(
        line.removeprefix("CMD ") for line in recipe.splitlines() if line.startswith("CMD ")
    )
    assert json.loads(command) == ["-m", "script.ci.check_ha"]


@pytest.mark.parametrize(
    "suite", ["native", "documentation", "databases", "browser", "ha-contracts"]
)
def test_collection_changes_only_execution_mode_and_report(suite):
    """Collection retains execution's files, filters and plugins while replacing its result report."""
    real = pytest_arguments(suite, arguments=("-k", "retained"))
    collected = pytest_arguments(suite, arguments=("-k", "retained"), collect_only=True)
    assert "--collect-only" in collected
    assert [argument for argument in real if not argument.startswith("--junitxml=")] == [
        argument for argument in collected if argument != "--collect-only"
    ]
    assert collected[-2:] == ["-k", "retained"]


def test_browser_collection_preserves_worker_assignment_and_ui_report():
    """The browser image collects and runs the same worker's assigned tests."""
    options = ["tests/frontend/browser", "-p", "script.ci.browser_shard", "--browser-shard", "1"]
    for collect_only, report in (
        (True, "--collect-only"),
        (False, "--junitxml=results/ci/ui.xml"),
    ):
        arguments = pytest_arguments("browser", worker=1, collect_only=collect_only)
        assert arguments == ["-m", "pytest", "-q", *options, report, "-p", "no:cacheprovider"]
    with pytest.raises(ValueError, match="Invalid browser worker"):
        pytest_arguments("browser", worker=-1, collect_only=True)


@pytest.mark.parametrize("worker", [0, 1])
def test_ha_collection_uses_the_real_worker_partition(worker):
    """Each preflight worker loads the same HA files and partition plugin as its real process."""
    arguments = pytest_arguments("ha", worker=worker, collect_only=True)
    assert arguments[arguments.index("--ha-shard") + 1] == str(worker)
    assert "tests/custom_component/integration" in arguments
    assert arguments[arguments.index("-p") + 1] == "script.ci.ha_shard"


@pytest.mark.parametrize("failure", [False, True])
def test_packaged_collection_preserves_diagnostics_and_stops_on_failure(
    monkeypatch, tmp_path, failure
):
    """Real command boundaries forbid dependencies and builds. A load error is retained and blocks later suites."""
    monkeypatch.chdir(tmp_path)
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    calls = []

    def run(command, **options):
        """Emulate a packaged missing import without starting Docker or test fixtures."""
        calls.append(command)
        assert "--no-deps" in command
        assert command[command.index("--pull") + 1] == "never"
        assert "--build" not in command
        assert "--collect-only" in command
        assert options == {"capture_output": True, "text": True, "check": False}
        if "--browser-shard" in command:
            mount = command[command.index("--volume") + 1]
            location = Path(mount.removesuffix(":/workspace/results/ci"))
            write_browser_evidence(location.parent, collected_only=True)
        return subprocess.CompletedProcess(
            command,
            2
            if failure
            else 5
            if "--browser-shard" in command and command[command.index("--browser-shard") + 1] != "0"
            else 0,
            "ModuleNotFoundError: missing_fixture_module\n" if failure else "4 tests collected\n",
            "",
        )

    monkeypatch.setattr(check_images.subprocess, "run", run)
    if failure:
        with pytest.raises(subprocess.CalledProcessError):
            check_images.check_images(["docker", "compose"], "oep-test", "frontend", {"browser"})
        assert len(calls) == 1
        assert "missing_fixture_module" in summary.read_text()
        assert "missing_fixture_module" in Path("results/ci/preflight-native.log").read_text()
    else:
        check_images.check_images(["docker", "compose"], "oep-test", "frontend", {"browser"})
        assert len(calls) == 7
        assert calls[0][calls[0].index("--entrypoint") + 2 :] == [
            "native",
            *pytest_arguments("native", collect_only=True),
        ]
        for worker, command in enumerate(calls[1:]):
            assert command[command.index("--entrypoint") + 2 :] == [
                "ui-worker",
                *pytest_arguments("browser", worker=worker, collect_only=True),
            ]
        assert "oep-test-ui-tests" in summary.read_text()
        assert summary.read_text().count("**PASS**") == 7


@pytest.mark.parametrize("existing_reports", [False, True])
def test_real_browser_collection_prepares_only_its_collection_file(
    monkeypatch, tmp_path, existing_reports
):
    """The real collector creates its mount or clears stale collection without changing execution evidence."""
    monkeypatch.chdir(tmp_path)
    output = tmp_path / "results/ci"
    preserved = {}
    if existing_reports:
        for worker in (0, 1, 2, 3, 4, 5):
            location = output / f"browser-{worker}"
            location.mkdir(parents=True)
            (location / "browser-collected.json").write_bytes(b"stale collection")
            for name in ("browser-executed.json", "ui.xml"):
                path = location / name
                preserved[path] = f"previous execution {worker} {name}".encode()
                path.write_bytes(preserved[path])
    identities = [
        "tests/frontend/browser/test_sentinel.py::test_first",
        "tests/frontend/browser/test_sentinel.py::test_second",
    ]

    def run(command, **options):
        """Observe preparation immediately before the real collection subprocess boundary."""
        if "--browser-shard" in command:
            worker = int(command[command.index("--browser-shard") + 1])
            location = output / f"browser-{worker}"
            assert location.is_dir()
            assert not (location / "browser-collected.json").exists()
            assert {path: path.read_bytes() for path in preserved} == preserved
            (location / "browser-collected.json").write_text(
                json.dumps(
                    {"worker": worker, "all": identities, "selected": identities[worker::6]}
                ),
                encoding="utf-8",
            )
        return subprocess.CompletedProcess(command, 0, "Collection completed\n", "")

    monkeypatch.setattr(check_images.subprocess, "run", run)
    check_images.check_images(["docker", "compose"], "oep-test", "selected:browser,ci", {"browser"})
    assert {path: path.read_bytes() for path in preserved} == preserved


def test_inconsistent_browser_inventory_has_concrete_failure_diagnostics(monkeypatch, tmp_path):
    """Individually successful collectors with incompatible inventories fail visibly before execution."""
    monkeypatch.chdir(tmp_path)
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    def run(command, **options):
        """Return successful processes whose worker inventories disagree about selected tests."""
        if "--browser-shard" in command:
            worker = int(command[command.index("--browser-shard") + 1])
            write_browser_evidence(Path("results/ci"), collected_only=True)
            if worker == 5:
                path = Path("results/ci/browser-5/browser-collected.json")
                record = json.loads(path.read_text())
                record["all"] = ["tests/frontend/browser/test_different.py::test_different"]
                path.write_text(json.dumps(record))
        return subprocess.CompletedProcess(command, 0, "Collection completed\n", "")

    monkeypatch.setattr(check_images.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="browser collection"):
        check_images.check_images(["docker", "compose"], "oep-test", "frontend", {"browser"})
    assert "**FAIL**" in summary.read_text()
    assert "Browser inventory validation failed" in summary.read_text()
    assert (
        "Browser inventory validation failed"
        in Path("results/ci/preflight-browser-5.log").read_text()
    )


def test_failed_preflight_prevents_long_suites_but_keeps_cleanup(monkeypatch, tmp_path):
    """A failed image gate reaches logs and project cleanup without starting native, DB, HA or browser execution."""
    root = Path(__file__).resolve().parents[2]
    calls = []
    monkeypatch.setattr(sys, "argv", ["ci.py", "--profile", "frontend"])
    monkeypatch.setattr(subprocess, "run", lambda command, **options: calls.append(command))

    def reject(*arguments):
        """Represent a discovered missing packaged module before any real tests start."""
        raise subprocess.CalledProcessError(2, ["collect"])

    monkeypatch.setattr(check_images, "check_images", reject)
    with pytest.raises(subprocess.CalledProcessError):
        runpy.run_path(str(root / "script/ci/ci.py"), run_name="__main__")
    assert not any("run" in command for command in calls)
    assert any("logs" in command for command in calls)
    assert calls[-1][-3:] == ["down", "--volumes", "--remove-orphans"]


def test_successful_full_preflight_stops_before_suites_and_supervisor(monkeypatch):
    """Successful full-profile collection must not start long tests or real Supervisor acceptance."""
    root = Path(__file__).resolve().parents[2]
    calls = []
    profiles = []
    monkeypatch.setattr(sys, "argv", ["ci.py", "--profile", "full", "--stage", "preflight"])
    monkeypatch.setattr(subprocess, "run", lambda command, **options: calls.append(command))
    monkeypatch.setattr(
        check_images,
        "check_images",
        lambda compose, project, profile, suites: profiles.append(profile),
    )
    runpy.run_path(str(root / "script/ci/ci.py"), run_name="__main__")
    assert profiles == ["full"]
    assert not any("run" in command for command in calls)
    assert not any("script.supervisor.check_supervisor" in command for command in calls)
    assert calls[-1][-3:] == ["down", "--volumes", "--remove-orphans"]
