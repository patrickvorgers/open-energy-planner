"""Provide independent browser proof documents and an explicit controller workload boundary."""

import json
import subprocess
from pathlib import Path
from xml.etree import ElementTree

from script.ci import check_browser
from script.ci.browser_suites import machine_workers


def _write_execution_evidence(location, record):
    """Write independent per-worker outcomes and return the worker JUnit suite."""
    selected = record["selected"]
    executed = {
        **record,
        "outcomes": {
            name: {"setup": "passed", "call": "passed", "teardown": "passed"} for name in selected
        },
        "exit_code": 0 if selected else 5,
    }
    (location / "browser-executed.json").write_text(json.dumps(executed), encoding="utf-8")
    suite = ElementTree.Element("testsuite")
    for name in selected:
        case = ElementTree.SubElement(suite, "testcase", classname="independent", name="example")
        properties = ElementTree.SubElement(case, "properties")
        ElementTree.SubElement(properties, "property", name="oep_nodeid", value=name)
    ElementTree.ElementTree(suite).write(location / "ui.xml", encoding="utf-8")
    return suite


def write_browser_evidence(directory, *, collected_only=False, machine=None):
    """Describe one passing independent case and five genuinely empty peers without changing other suite oracles."""
    directory = Path(directory)
    identity = "tests/frontend/browser/test_example.py::test_example"
    suites = []
    for worker in range(6):
        if machine is not None and worker // 2 != machine:
            continue
        location = directory / f"browser-{worker}"
        location.mkdir(parents=True, exist_ok=True)
        selected = [identity] if worker == 0 else []
        record = {"worker": worker, "all": [identity], "selected": selected}
        (location / "browser-collected.json").write_text(json.dumps(record), encoding="utf-8")
        if not collected_only:
            suites.append(_write_execution_evidence(location, record))
    if not collected_only and machine is None:
        combined = ElementTree.Element("testsuites")
        combined.extend(suites)
        ElementTree.ElementTree(combined).write(directory / "ui.xml", encoding="utf-8")


def observe_browser_boundary(monkeypatch):
    """Keep controller mocks at the container-launch boundary while worker proof has actual subprocess tests."""

    def run_workers(compose, *, machine=None):
        """Expose the assigned private commands to the controller test's existing subprocess observer."""
        for worker in machine_workers(machine):
            arguments = check_browser.worker_arguments(Path("results/ci"), worker)
            subprocess.run([*compose, *arguments], check=True)

    monkeypatch.setattr(check_browser, "run_workers", run_workers)
