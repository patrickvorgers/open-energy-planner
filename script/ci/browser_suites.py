"""Own browser partitions and verify complete collection and execution evidence without launching work."""

import json
from pathlib import Path
from xml.etree import ElementTree

BROWSER_MACHINES = 3
BROWSER_WORKERS_PER_MACHINE = 2
BROWSER_WORKERS = BROWSER_MACHINES * BROWSER_WORKERS_PER_MACHINE
NODE_PROPERTY = "oep_nodeid"


def machine_workers(machine=None):
    """Return all worker identities locally or one hosted machine's fixed disjoint pair."""
    if machine is None:
        return tuple(range(BROWSER_WORKERS))
    if type(machine) is not int or machine not in range(BROWSER_MACHINES):
        raise ValueError("Invalid browser machine")
    first = machine * BROWSER_WORKERS_PER_MACHINE
    return tuple(range(first, first + BROWSER_WORKERS_PER_MACHINE))


def partition(identifiers, worker):
    """Assign each selected pytest identity to exactly one stable worker."""
    if worker not in range(BROWSER_WORKERS):
        raise ValueError("Invalid browser worker")
    if not identifiers or any(not isinstance(name, str) or not name for name in identifiers):
        raise ValueError("Browser collection must contain named tests")
    ordered = sorted(identifiers)
    if len(ordered) != len(set(ordered)):
        raise ValueError("Duplicate browser collection identity")
    return ordered[worker::BROWSER_WORKERS]


def worker_directory(directory, worker):
    """Keep every worker's JUnit, collection records and screenshots in its own directory."""
    return Path(directory) / f"browser-{worker}"


def _worker_collection(directory, worker):
    """Read one sorted inventory with the exact partition assigned to its worker."""
    record = json.loads(
        (worker_directory(directory, worker) / "browser-collected.json").read_text(encoding="utf-8")
    )
    if (
        not isinstance(record, dict)
        or type(record.get("worker")) is not int
        or record.get("worker") != worker
        or not isinstance(record.get("all"), list)
        or record.get("selected") != partition(record["all"], worker)
        or record["all"] != sorted(record["all"])
    ):
        raise ValueError(f"Invalid browser worker {worker} collection")
    return record


def collections(directory, *, machine=None):
    """Verify all worker inventories or one hosted machine's assigned pair.

    Whole-suite completion omits the machine argument and requires every worker.
    """
    try:
        records = [_worker_collection(directory, worker) for worker in machine_workers(machine)]
        if any(record["all"] != records[0]["all"] for record in records):
            raise ValueError("Browser worker inventories differ")
        return records
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise RuntimeError("Complete browser collection is not proven") from error


def case_identities(document):
    """Read actual JUnit identities and reject unsuccessful or ambiguous cases."""
    cases = document.findall(".//testcase")
    identifiers = []
    for case in cases:
        if any(case.find(tag) is not None for tag in ("failure", "error", "skipped")):
            raise ValueError("Unsuccessful browser execution")
        identities = [
            prop.get("value")
            for prop in case.findall("./properties/property")
            if prop.get("name") == NODE_PROPERTY
        ]
        if len(identities) != 1 or not identities[0]:
            raise ValueError("Missing browser execution identity")
        identifiers.extend(identities)
    if len(identifiers) != len(set(identifiers)):
        raise ValueError("Duplicated browser execution identity")
    return identifiers


def _matching_junit(path, expected, mismatch):
    """Read passing JUnit evidence and require exactly the expected test identities."""
    document = ElementTree.parse(path).getroot()
    if sorted(case_identities(document)) != expected:
        raise ValueError(mismatch)
    return document


def _matches_collected_cases(executed, collected):
    """Check the worker identity and its original case lists."""
    if not isinstance(executed, dict):
        return False
    worker = executed.get("worker")
    return type(worker) is int and all(
        executed.get(key) == collected[key] for key in ("worker", "all", "selected")
    )


def _passed_selected_cases(executed, selected):
    """Require the exit status and all three passing phases for every selected case."""
    code = executed.get("exit_code")
    expected = 0 if selected else 5
    if type(code) is not int or code != expected:
        return False
    return executed.get("outcomes") == {
        identity: {"setup": "passed", "call": "passed", "teardown": "passed"}
        for identity in selected
    }


def _worker_execution_report(directory, collected):
    """Match one worker's execution metadata and passing JUnit to its collected partition."""
    worker = collected["worker"]
    location = worker_directory(directory, worker)
    executed = json.loads((location / "browser-executed.json").read_text(encoding="utf-8"))
    selected = collected["selected"]
    if not _matches_collected_cases(executed, collected) or not _passed_selected_cases(
        executed, selected
    ):
        raise ValueError(f"Browser worker {worker} execution differs from collection")
    return _matching_junit(
        location / "ui.xml",
        selected,
        f"Browser worker {worker} JUnit differs from executed identities",
    )


def execution_reports(directory, *, combined=False, machine=None, preflight=None):
    """Bind passing cases to collected inventories and, when supplied, original preflight."""
    if combined and machine is not None:
        raise ValueError("Canonical browser evidence requires every machine")
    records = collections(directory, machine=machine)
    if preflight is not None and records != collections(preflight, machine=machine):
        raise RuntimeError("Browser execution inventory differs from original preflight")
    try:
        documents = [_worker_execution_report(directory, collected) for collected in records]
        if combined:
            _matching_junit(
                Path(directory) / "ui.xml",
                records[0]["all"],
                "Combined browser JUnit differs from collection",
            )
        return documents
    except (OSError, ValueError, TypeError, KeyError, ElementTree.ParseError) as error:
        raise RuntimeError("Complete browser execution is not proven") from error


def combine_reports(directory):
    """Publish the canonical browser report only after every machine's complete workers pass."""
    documents = execution_reports(directory)
    combined = ElementTree.Element("testsuites")
    for document in documents:
        combined.extend(list(document) if document.tag == "testsuites" else [document])
    destination = Path(directory) / "ui.xml"
    ElementTree.ElementTree(combined).write(destination, encoding="utf-8", xml_declaration=True)
    execution_reports(directory, combined=True)
