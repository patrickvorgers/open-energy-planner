"""Distribute selected suites across hosted machines and join their source-bound evidence."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from xml.etree import ElementTree

from script.ci import check_suite_completion as completion
from script.ci.browser_suites import (
    BROWSER_MACHINES,
    collections,
    combine_reports,
    execution_reports,
    machine_workers,
    worker_directory,
)
from script.ci.ci_groups import selected_suites
from script.ci.proof_git import checkout_tree

DATABASE_SERVICES = {
    "sqlite": None,
    "postgresql": "postgres-test",
    "mariadb": "mariadb-test",
    "mysql": "mysql-test",
}
DATABASE_CONTRACT_LANES = {
    f"database-contracts-{backend}": backend for backend in DATABASE_SERVICES
}
LANES = (
    "native",
    "ha",
    "browser",
    *DATABASE_CONTRACT_LANES,
    "databases",
    "performance-queries",
    "supervisor",
)
PREPARED = Path(".local/ci-prepared")
LANE_REPORTS = Path(".local/ci-lanes")


def lane_suites(profile):
    """Assign every selected workload to its isolated hosted runner."""
    required = completion.required_suites(profile)
    groups = {
        "browser": required & {"browser"},
        "ha": {suite for suite in required if suite == "ha" or suite.startswith("ha-")}
        | (required & {"provisioning"}),
        "databases": required & {"databases", "database-migrations"},
        "performance-queries": required & {"performance-queries"},
        "supervisor": required & {"supervisor"},
    }
    contracts = required & {"databases", "database-contracts"}
    groups.update(dict.fromkeys(DATABASE_CONTRACT_LANES, contracts))
    groups["native"] = required - set().union(*groups.values())
    return {lane: groups[lane] for lane in LANES if groups[lane]}


def lane_images(profile, lane):
    """Load only images used on this machine, sharing the native image with the database lane."""
    suites = lane_suites(profile).get(lane, set())
    if not suites:
        raise ValueError("Unselected CI lane")
    if lane == "supervisor":
        return []
    if lane == "browser":
        return ["ui-tests"]
    if lane != "ha":
        return ["native"]
    images = ["native"] if "provisioning" in suites else []
    if suites - {"provisioning"}:
        images.append("ha-tests")
    if suites & {"ha", "ha-controls", "ha-solver", "provisioning"}:
        images.append("app")
    return images


def machine_matrix(profile):
    """Expand the browser lane across its machines without changing suite selection."""
    machines = []
    for lane in lane_suites(profile):
        indices = range(BROWSER_MACHINES) if lane == "browser" else (None,)
        for machine in indices:
            machines.append(
                {
                    "lane": lane,
                    "name": lane if machine is None else f"browser-{machine}",
                    "browser_machine": machine,
                    "images": lane_images(profile, lane),
                }
            )
    return machines


def browser_counts(directory, machine):
    """Count one machine's proven assigned cases without claiming the entire browser suite passed."""
    execution_reports(directory, machine=machine)
    return {
        "browser": sum(
            len(record["selected"]) for record in collections(directory, machine=machine)
        )
    }


def identity(profile):
    """Bind transferred images and reports to this exact checkout and Actions attempt."""
    return {
        "profile": profile,
        "source_tree": checkout_tree(),
        "run_id": os.environ["GITHUB_RUN_ID"],
        "run_attempt": os.environ["GITHUB_RUN_ATTEMPT"],
        "tested_commit": os.environ["GITHUB_SHA"],
    }


def file_digest(path):
    """Hash potentially large image archives without loading them into memory."""
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def read_plan(profile):
    """Reject stale plans or altered suite assignments before loading images or joining evidence."""
    plan = json.loads((PREPARED / "parallel-plan.json").read_text(encoding="utf-8"))
    if (
        any(plan.get(key) != value for key, value in identity(profile).items())
        or plan.get("lanes")
        != {lane: sorted(suites) for lane, suites in lane_suites(profile).items()}
        or plan.get("machines") != machine_matrix(profile)
    ):
        raise RuntimeError("Parallel plan does not match this candidate")
    return plan


def _export_image_ids(tags_by_target):
    """Inspect all selected tags once and verify each target's shared image aliases."""
    tags = [tag for group in tags_by_target.values() for tag in group]
    if not tags:
        return {}
    images = json.loads(subprocess.check_output(["docker", "image", "inspect", *tags]))
    ids_by_tag = {tag: image["Id"] for image in images for tag in image["RepoTags"]}
    ids_by_target = {}
    for target, group in tags_by_target.items():
        identifiers = {ids_by_tag.get(f"{tag}:latest") for tag in group}
        if len(identifiers) != 1 or None in identifiers:
            raise RuntimeError("Shared image aliases do not identify the same build")
        (ids_by_target[target],) = identifiers
    return ids_by_target


def export_images(profile):
    """Save built images with exact identities and publish machine and report-transfer outputs."""
    PREPARED.mkdir(parents=True, exist_ok=True)
    plan = identity(profile)
    plan["lanes"] = {lane: sorted(suites) for lane, suites in lane_suites(profile).items()}
    plan["machines"] = machine_matrix(profile)
    plan["images"] = {}
    project = os.environ["COMPOSE_PROJECT_NAME"]
    targets = sorted({image for machine in plan["machines"] for image in machine["images"]})
    tags_by_target = {target: [f"{project}-{target}"] for target in targets}
    if "native" in tags_by_target:
        tags_by_target["native"].extend([f"{project}-db-tests", f"{project}-provision-tests"])
    image_ids = _export_image_ids(tags_by_target)
    for target, tags in tags_by_target.items():
        archive = PREPARED / f"{target}.tar"
        subprocess.run(["docker", "image", "save", "-o", str(archive), *tags], check=True)
        plan["images"][target] = {
            "sha256": file_digest(archive),
            "image_id": image_ids[target],
            "tags": tags,
        }
    (PREPARED / "parallel-plan.json").write_text(json.dumps(plan, indent=2), encoding="utf-8")
    shutil.copytree("results/ci", PREPARED / "preflight", dirs_exist_ok=True)
    matrix = {"include": plan["machines"]}
    report_download_path = LANE_REPORTS
    # The downloader places a single matching artifact directly in its configured directory.
    if len(plan["machines"]) == 1:
        report_download_path /= f"ci-reports-{plan['machines'][0]['name']}"
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write("matrix=" + json.dumps(matrix) + "\n")
        output.write("report_download_path=" + report_download_path.as_posix() + "\n")


def _load_prepared_image(target, expected):
    """Load one exact archive, verify each tag and remove the archive after success."""
    archive = PREPARED / f"{target}.tar"
    if file_digest(archive) != expected["sha256"]:
        raise RuntimeError("Transferred test image checksum mismatch")
    subprocess.run(["docker", "image", "load", "-i", str(archive)], check=True)
    actual = json.loads(subprocess.check_output(["docker", "image", "inspect", *expected["tags"]]))
    if len(actual) != len(expected["tags"]) or any(
        image["Id"] != expected["image_id"] for image in actual
    ):
        raise RuntimeError("Loaded test image differs from the prepared build")
    archive.unlink()


def load_images(profile, lane, *, browser_machine=None):
    """Verify transferred archive bytes and loaded image IDs before running any lane workload."""
    if lane != "browser" and browser_machine is not None:
        raise ValueError("Only browser lanes have a browser machine")
    plan = read_plan(profile)
    for target in lane_images(profile, lane):
        _load_prepared_image(target, plan["images"][target])
    if lane == "browser":
        for worker in machine_workers(browser_machine):
            source = worker_directory(PREPARED / "preflight", worker) / "browser-collected.json"
            target = completion.REPORT.parent / source.relative_to(PREPARED / "preflight")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)


def write_lane_completion(profile, lane, completed, *, browser_machine=None):
    """Publish successful lane evidence only for its exact assigned suites and passing reports."""
    expected = lane_suites(profile).get(lane)
    if not expected or completed != expected:
        raise RuntimeError("Lane suite completion mismatch")
    document = identity(profile)
    if lane == "browser":
        if browser_machine is None:
            raise RuntimeError("Browser lane completion requires its machine identity")
        counts = browser_counts(completion.REPORT.parent, browser_machine)
        document["browser_machine"] = browser_machine
        name = f"browser-{browser_machine}"
    else:
        if browser_machine is not None:
            raise RuntimeError("Only browser lanes have a browser machine")
        counts = completion.execution_counts(profile, suites=completed)
        name = lane
    document.update(
        lane=lane,
        completed=sorted(completed),
        executed_tests=counts,
    )
    path = completion.REPORT.parent / f"lane-completion-{name}.json"
    path.write_text(json.dumps(document, indent=2), encoding="utf-8")


def _copy_lane_reports(source, destination, split_reports, database_reports):
    """Keep unique artifacts and defer merging database JUnit fragments."""
    for path in source.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(source)
        target = destination / relative
        if path.is_symlink() or target.exists():
            raise RuntimeError("Duplicate or unsafe parallel report path")
        if relative in split_reports:
            database_reports.setdefault(target, []).append(path)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)


def _write_database_reports(database_reports):
    """Merge independently validated fragments into the canonical suite reports."""
    for target, fragments in database_reports.items():
        if target.exists():
            raise RuntimeError("Duplicate database report path")
        merged = ElementTree.Element("testsuites")
        for path in fragments:
            fragment = ElementTree.parse(path).getroot()
            merged.extend([fragment] if fragment.tag == "testsuite" else list(fragment))
        ElementTree.ElementTree(merged).write(target, encoding="utf-8", xml_declaration=True)


def _validated_browser_reports(source, machine_index, document):
    """Prove the assigned machine executed its original preflight browser inventory."""
    reported_machine = document.get("browser_machine")
    if type(reported_machine) is not int or reported_machine != machine_index:
        raise RuntimeError("Browser machine evidence does not match its assignment")
    counts = browser_counts(source, machine_index)
    allowed_reports = set()
    for worker in machine_workers(machine_index):
        location = worker_directory(source, worker)
        original = worker_directory(PREPARED / "preflight", worker) / "browser-collected.json"
        expected = json.loads(original.read_text("utf-8"))
        collected = json.loads((location / "browser-collected.json").read_text("utf-8"))
        if collected != expected:
            raise RuntimeError("Browser execution inventory differs from original preflight")
        allowed_reports.add((location / "ui.xml").relative_to(source))
    return counts, allowed_reports


def _copy_preflight_reports(destination):
    """Retain the original diagnostics after lane browser inventories are joined."""
    preflight = PREPARED / "preflight"
    for path in preflight.rglob("*"):
        if not path.is_file() or path.name == "browser-collected.json":
            continue
        target = destination / path.relative_to(preflight)
        if target.exists():
            raise RuntimeError("Duplicate preflight report path")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)


def _validate_lane_reports(source, machine, suites, expected_identity):
    """Verify a machine's completion marker and assigned JUnit artifacts."""
    lane = machine["lane"]
    name = machine["name"]
    browser_machine = machine["browser_machine"]
    profile = expected_identity["profile"]
    document = json.loads((source / f"lane-completion-{name}.json").read_text("utf-8"))
    if lane == "browser":
        counts, allowed_reports = _validated_browser_reports(source, browser_machine, document)
    else:
        counts = completion.execution_counts(profile, source, suites=suites)
        allowed_reports = {
            path.relative_to(source)
            for suite, paths in completion.junit_reports(profile, source).items()
            if suite in suites
            for path in paths
        }
    expected_document = {
        **expected_identity,
        "lane": lane,
        "completed": sorted(suites),
        "executed_tests": counts,
    }
    if any(document.get(key) != value for key, value in expected_document.items()):
        raise RuntimeError("Parallel lane evidence does not match this candidate")
    actual_reports = {path.relative_to(source) for path in source.rglob("*.xml")}
    if actual_reports != allowed_reports:
        raise RuntimeError("Unexpected or missing lane test reports")
    return allowed_reports


def join_reports(profile, directory):
    """Reject missing, duplicate or foreign lanes, then require the original whole-profile proof."""
    completion.REPORT.unlink(missing_ok=True)
    plan = read_plan(profile)
    database_reports = {}
    expected_identity = identity(profile)
    required = lane_suites(profile)
    machines = machine_matrix(profile)
    if {path.name for path in directory.iterdir()} != {
        f"ci-reports-{machine['name']}" for machine in machines
    }:
        raise RuntimeError("Missing or unexpected parallel lane artifacts")
    destination = completion.REPORT.parent
    destination.mkdir(parents=True, exist_ok=True)
    completed = set()
    for machine in machines:
        lane = machine["lane"]
        name = machine["name"]
        suites = required[lane]
        source = directory / f"ci-reports-{name}"
        allowed_reports = _validate_lane_reports(source, machine, suites, expected_identity)
        split_reports = (
            allowed_reports if lane in DATABASE_CONTRACT_LANES or lane == "databases" else set()
        )
        _copy_lane_reports(source, destination, split_reports, database_reports)
        completed.update(suites)
    _write_database_reports(database_reports)
    if "browser" in completed:
        combine_reports(destination)
    _copy_preflight_reports(destination)
    shutil.copyfile(PREPARED / "parallel-plan.json", destination / "parallel-plan.json")
    completion.write_completion(profile, completed, expected_tree=plan["source_tree"])


def main():
    """Prepare, load or join exactly the selected machines without changing scope policy."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("export", "load", "join"))
    parser.add_argument("--profile", required=True)
    parser.add_argument("--lane", choices=LANES)
    parser.add_argument("--browser-machine", type=int, choices=range(BROWSER_MACHINES))
    options = parser.parse_args()
    selected_suites(options.profile)
    if options.action == "export":
        export_images(options.profile)
    elif options.action == "load":
        if options.lane != "browser" and options.browser_machine is not None:
            parser.error("--browser-machine requires the browser lane")
        load_images(options.profile, options.lane, browser_machine=options.browser_machine)
    else:
        join_reports(options.profile, LANE_REPORTS)


if __name__ == "__main__":
    main()
