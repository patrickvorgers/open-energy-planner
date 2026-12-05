"""Prove browser partition coverage, actual pytest outcomes and joined container failures."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from threading import Event
from xml.etree import ElementTree

import pytest

from script.ci import browser_suites, check_browser
from script.ci.pytest_suites import pytest_arguments
from tests.ci.browser_evidence import observe_browser_boundary

ROOT = Path(__file__).resolve().parents[2]
IDENTIFIERS = [f"tests/frontend/browser/test_cases.py::test_case[{index}]" for index in range(6)]
EXPECTED_CAUSES = {
    "missing_worker": (FileNotFoundError, "browser-collected.json"),
    "inventory": (ValueError, "Browser worker inventories differ"),
    "partition": (ValueError, "Invalid browser worker 1 collection"),
    "collection_worker_type": (ValueError, "Invalid browser worker 1 collection"),
    "execution": (ValueError, "Browser worker 1 execution differs from collection"),
    "missing_phase": (ValueError, "Browser worker 1 execution differs from collection"),
    "execution_worker_type": (ValueError, "Browser worker 1 execution differs from collection"),
    "exit_code_type": (ValueError, "Browser worker 1 execution differs from collection"),
    "junit_identity": (ValueError, "Browser worker 1 JUnit differs from executed identities"),
    "duplicate": (ValueError, "Duplicated browser execution identity"),
    "skip": (ValueError, "Unsuccessful browser execution"),
}


@pytest.fixture
def worker_artifact_sentinels(tmp_path):
    """Keep real collection, execution and JUnit bytes in an independently owned temporary parent directory."""
    directory = tmp_path / "results/ci"
    paths = [directory / "ui.xml"] + [
        directory / f"browser-{worker}" / name
        for worker in (0, 1, 2, 3, 4, 5)
        for name in ("browser-collected.json", "browser-executed.json", "ui.xml")
    ]
    for parent in {path.parent for path in paths}:
        parent.mkdir(parents=True, exist_ok=True)
    expected = {}
    for index, path in enumerate(paths):
        expected[path] = f"parent evidence {index}".encode()
        path.write_bytes(expected[path])
    return directory, expected


@pytest.mark.parametrize("collect_only", [False, True])
def test_worker_argument_construction_preserves_existing_parent_evidence(
    worker_artifact_sentinels, collect_only
):
    """Inspecting any worker command cannot remove or rewrite any parent proof file."""
    directory, expected = worker_artifact_sentinels
    for worker in (0, 1, 2, 3, 4, 5):
        check_browser.worker_arguments(directory, worker, collect_only=collect_only)
    assert {path: path.read_bytes() for path in expected} == expected


@pytest.mark.parametrize("collect_only", [False, True])
def test_worker_argument_construction_does_not_create_directories(tmp_path, collect_only):
    """Constructing commands for an unused output path leaves the filesystem unchanged."""
    directory = tmp_path / "not-created"
    for worker in (0, 1, 2, 3, 4, 5):
        check_browser.worker_arguments(directory, worker, collect_only=collect_only)
    assert not directory.exists()


def test_mock_browser_boundary_preserves_parent_evidence(
    tmp_path, worker_artifact_sentinels, monkeypatch
):
    """Mocked controller commands remain observable without deleting the real parent run's artifacts."""
    _, expected = worker_artifact_sentinels
    monkeypatch.chdir(tmp_path)
    calls = []
    monkeypatch.setattr(
        check_browser.subprocess, "run", lambda command, **options: calls.append(command)
    )
    observe_browser_boundary(monkeypatch)
    check_browser.run_workers(["docker", "compose"])
    assert len(calls) == 6
    assert {path: path.read_bytes() for path in expected} == expected


def pytest_child(project, worker, *, collect_only, arguments=()):
    """Execute the real plugin in its own project without inheriting another pytest session's state."""
    return subprocess.run(
        [
            sys.executable,
            *pytest_arguments(
                "browser",
                worker=worker,
                collect_only=collect_only,
                arguments=("--rootdir=.", *arguments),
            ),
        ],
        cwd=project,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture(scope="module")
def actual_browser_reports(tmp_path_factory):
    """Collect and execute real pytest children with independent files and the production partition plugin."""
    directory = tmp_path_factory.mktemp("browser-workers")
    output = directory / "reports"
    for worker in (0, 1, 2, 3, 4, 5):
        project = directory / f"worker-{worker}"
        source = project / "tests/frontend/browser/test_cases.py"
        source.parent.mkdir(parents=True)
        source.write_text(
            "import pytest\n@pytest.mark.parametrize('value',[0,1,2,3,4,5])\n"
            "def test_case(value):\n    assert value in (0,1,2,3,4,5)\n",
            encoding="utf-8",
        )
        for collect_only in (True, False):
            result = pytest_child(project, worker, collect_only=collect_only)
            assert result.returncode == 0, result.stdout + result.stderr
        shutil.copytree(project / "results/ci", output / f"browser-{worker}")
    return output


def test_real_browser_workers_execute_exactly_their_collected_cases(actual_browser_reports):
    """The actual pytest plugin preserves all parametrized cases exactly once and produces readable original JUnit."""
    records = browser_suites.collections(actual_browser_reports)
    assert records[0]["all"] == IDENTIFIERS
    assert [record["selected"] for record in records] == [[identity] for identity in IDENTIFIERS]
    browser_suites.combine_reports(actual_browser_reports)
    browser_suites.execution_reports(actual_browser_reports, combined=True)
    assert len(ElementTree.parse(actual_browser_reports / "ui.xml").findall(".//testcase")) == 6


def test_filtered_browser_run_allows_only_a_genuinely_empty_peer(tmp_path, actual_browser_reports):
    """Actual pytest filtering keeps the same complete selected identity and proves an empty worker with exit five."""
    output = tmp_path / "reports"
    for worker in (0, 1, 2, 3, 4, 5):
        project = tmp_path / f"worker-{worker}"
        shutil.copytree(
            actual_browser_reports.parent / f"worker-{worker}" / "tests", project / "tests"
        )
        for collect_only in (True, False):
            result = pytest_child(
                project, worker, collect_only=collect_only, arguments=("-k", "test_case[0]")
            )
            assert result.returncode == (0 if worker == 0 else 5), result.stdout + result.stderr
        shutil.copytree(project / "results/ci", output / f"browser-{worker}")
    browser_suites.combine_reports(output)
    assert browser_suites.case_identities(ElementTree.parse(output / "ui.xml").getroot()) == [
        IDENTIFIERS[0]
    ]


@pytest.mark.parametrize("machine,workers", [(0, (0, 1)), (1, (2, 3)), (2, (4, 5))])
def test_machine_reports_prove_only_their_assigned_workers(
    tmp_path, actual_browser_reports, machine, workers
):
    """Each hosted machine can read its pair, while canonical evidence still needs every machine."""
    for worker in workers:
        shutil.copytree(
            actual_browser_reports / f"browser-{worker}", tmp_path / f"browser-{worker}"
        )
    documents = browser_suites.execution_reports(tmp_path, machine=machine)
    assert [browser_suites.case_identities(document) for document in documents] == [
        [IDENTIFIERS[worker]] for worker in workers
    ]
    with pytest.raises(ValueError, match="Canonical browser evidence requires every machine"):
        browser_suites.execution_reports(tmp_path, combined=True, machine=machine)
    with pytest.raises(RuntimeError, match="Complete browser collection is not proven"):
        browser_suites.execution_reports(tmp_path, combined=True)
    assert not (tmp_path / "ui.xml").exists()


def test_combined_report_requires_each_passing_worker_identity(tmp_path, actual_browser_reports):
    """Even complete worker evidence cannot make an incomplete combined report count."""
    output = tmp_path / "reports"
    shutil.copytree(actual_browser_reports, output)
    browser_suites.combine_reports(output)
    path = output / "ui.xml"
    tree = ElementTree.parse(path)
    document = tree.getroot()
    document.remove(document[-1])
    tree.write(path)

    assert len(browser_suites.execution_reports(output)) == browser_suites.BROWSER_WORKERS
    with pytest.raises(RuntimeError, match="Complete browser execution is not proven") as failure:
        browser_suites.execution_reports(output, combined=True)
    assert str(failure.value.__cause__) == "Combined browser JUnit differs from collection"


@pytest.mark.parametrize("failed_phase", ["setup", "call", "teardown"])
def test_actual_browser_phase_failure_prevents_completion(tmp_path, failed_phase):
    """Real fixture and assertion failures retain diagnostics and cannot publish a successful browser union."""
    project = tmp_path / "project"
    source = project / "tests/frontend/browser/test_cases.py"
    source.parent.mkdir(parents=True)
    source.write_text(
        "import pytest\n"
        "@pytest.fixture\n"
        "def lifecycle():\n"
        f"    assert {failed_phase != 'setup'!r}, 'Setup failed'\n"
        "    yield\n"
        f"    assert {failed_phase != 'teardown'!r}, 'Teardown failed'\n"
        "def test_case(lifecycle):\n"
        f"    assert {failed_phase != 'call'!r}, 'Assertion failed'\n",
        encoding="utf-8",
    )
    output = tmp_path / "reports"
    for worker in (0, 1, 2, 3, 4, 5):
        collected = pytest_child(project, worker, collect_only=True)
        assert collected.returncode == (0 if worker == 0 else 5), (
            collected.stdout + collected.stderr
        )
        executed = pytest_child(project, worker, collect_only=False)
        assert executed.returncode == (1 if worker == 0 else 5), executed.stdout + executed.stderr
        shutil.copytree(project / "results/ci", output / f"browser-{worker}")
    failed = json.loads((output / "browser-0/browser-executed.json").read_text())
    identity = "tests/frontend/browser/test_cases.py::test_case"
    assert failed["outcomes"][identity][failed_phase] == "failed"
    with pytest.raises(RuntimeError, match="browser execution"):
        browser_suites.combine_reports(output)
    assert not (output / "ui.xml").exists()


@pytest.mark.parametrize(
    "corruption",
    tuple(EXPECTED_CAUSES),
)
def test_browser_completion_rejects_partial_or_inconsistent_execution(
    tmp_path, actual_browser_reports, corruption
):
    """Each corruption reaches its responsible validator before it can count as coverage."""
    output = tmp_path / "reports"
    shutil.copytree(actual_browser_reports, output)
    worker = output / "browser-1"
    if corruption == "missing_worker":
        (worker / "browser-collected.json").unlink()
    elif corruption in {"inventory", "partition", "collection_worker_type"}:
        path = worker / "browser-collected.json"
        record = json.loads(path.read_text())
        if corruption == "inventory":
            record["all"] = IDENTIFIERS[:2]
            record["selected"] = [IDENTIFIERS[1]]
        elif corruption == "partition":
            record["selected"] = [IDENTIFIERS[0]]
        else:
            record["worker"] = True
        path.write_text(json.dumps(record))
    elif corruption in {"execution", "missing_phase", "execution_worker_type", "exit_code_type"}:
        path = worker / "browser-executed.json"
        record = json.loads(path.read_text())
        if corruption == "execution":
            record["selected"] = [IDENTIFIERS[0]]
        elif corruption == "missing_phase":
            del record["outcomes"][IDENTIFIERS[1]]["teardown"]
        elif corruption == "execution_worker_type":
            record["worker"] = True
        else:
            record["exit_code"] = False
        path.write_text(json.dumps(record))
    else:
        path = worker / "ui.xml"
        document = ElementTree.parse(path)
        case = document.find(".//testcase")
        if corruption == "duplicate":
            document.getroot().append(ElementTree.fromstring(ElementTree.tostring(case)))
        elif corruption == "junit_identity":
            case.find("./properties/property[@name='oep_nodeid']").set("value", IDENTIFIERS[0])
        else:
            ElementTree.SubElement(case, "skipped")
        document.write(path)
    with pytest.raises(RuntimeError, match="browser") as failure:
        browser_suites.combine_reports(output)
    cause = failure.value.__cause__
    expected_type, expected_message = EXPECTED_CAUSES[corruption]
    assert isinstance(cause, expected_type)
    if corruption == "missing_worker":
        assert Path(cause.filename) == worker / expected_message
    else:
        assert str(cause) == expected_message


@pytest.mark.parametrize("failed_worker", [None, 0, 1, 2, 3, 4, 5])
def test_browser_workers_overlap_and_join_before_failure_or_combination(
    tmp_path, actual_browser_reports, monkeypatch, failed_worker
):
    """Each bounded worker pair launches and exits before failure propagates or complete reports are combined."""
    monkeypatch.chdir(tmp_path)
    shutil.copytree(actual_browser_reports, tmp_path / "results/ci")
    (tmp_path / "results/ci/ui.xml").write_bytes(b"stale canonical report")
    started = [Event() for _ in range(6)]
    finished = [Event() for _ in range(6)]

    def run(command, **options):
        """Observe the actual private mount and shared worker selection while returning retained execution evidence."""
        worker = int(command[command.index("--browser-shard") + 1])
        assert options == {"check": False}
        assert command[command.index("--entrypoint") + 2] == "ui-worker"
        assert "--no-deps" in command
        assert command[command.index("--volume") + 1] == (
            f"{tmp_path / 'results/ci' / f'browser-{worker}'}:/workspace/results/ci"
        )
        location = tmp_path / "results/ci" / f"browser-{worker}"
        assert not (tmp_path / "results/ci/ui.xml").exists()
        assert not (location / "browser-executed.json").exists()
        assert not (location / "ui.xml").exists()
        assert (location / "browser-collected.json").read_bytes() == (
            actual_browser_reports / f"browser-{worker}" / "browser-collected.json"
        ).read_bytes()
        started[worker].set()
        assert started[worker ^ 1].wait(5)
        for name in ("browser-executed.json", "ui.xml"):
            shutil.copy2(
                actual_browser_reports / f"browser-{worker}" / name,
                tmp_path / "results/ci" / f"browser-{worker}" / name,
            )
        finished[worker].set()
        return subprocess.CompletedProcess(command, 1 if worker == failed_worker else 0)

    monkeypatch.setattr(check_browser.subprocess, "run", run)
    if failed_worker is None:
        check_browser.run_workers(["docker", "compose"])
        assert (tmp_path / "results/ci/ui.xml").exists()
    else:
        with pytest.raises(subprocess.CalledProcessError):
            check_browser.run_workers(["docker", "compose"])
        assert not (tmp_path / "results/ci/ui.xml").exists()
    assert all(event.is_set() for event in finished)
