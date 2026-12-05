"""Require successful execution evidence for every suite selected by a candidate."""

import argparse
import json
from os import environ
from pathlib import Path
from xml.etree import ElementTree

from script.ci.browser_suites import execution_reports
from script.ci.ci_scope import selected_suites
from script.ci.ha_suites import HA_WORKERS
from script.ci.proof_git import checkout_tree

REPORT = Path("results/ci/suite-completion.json")
MINIMUM_PERFORMANCE_QUERY_CASES = 12


def required_suites(profile):
    """Include provisioning explicitly even though it shares HA's impact boundary."""
    if profile == "documentation":
        return {"documentation"}
    suites = set(selected_suites(profile))
    if "ha" in suites:
        suites.update({"ha-contracts", "provisioning"})
    return suites


def junit_reports(profile, directory=None):
    """Identify current-run pytest evidence, including the Supervisor environment replay."""
    directory = REPORT.parent if directory is None else directory
    names = {
        "browser": ("ui",),
        "ha": tuple(f"ha-{worker}" for worker in range(HA_WORKERS)),
        "supervisor": ("supervisor-replay",),
    }
    return {
        suite: tuple(directory / (name + ".xml") for name in names.get(suite, (suite,)))
        for suite in required_suites(profile)
        if suite != "provisioning"
    }


def _read_test_cases(suite, reports):
    """Read the selected suite's JUnit cases, including empty shards."""
    cases = []
    try:
        for report in reports:
            cases.extend(ElementTree.parse(report).findall(".//testcase"))
    except (OSError, ElementTree.ParseError) as error:
        raise RuntimeError(f"Missing or unreadable execution evidence for {suite}") from error
    return cases


def _executed_count(suite, cases):
    """Reject failed, skipped or insufficient execution evidence."""
    if any(case.find("failure") is not None or case.find("error") is not None for case in cases):
        raise RuntimeError(f"Failed test evidence for {suite}")
    if any(case.find("skipped") is not None for case in cases):
        raise RuntimeError(f"Skipped test evidence for selected suite {suite}")
    if not cases:
        raise RuntimeError(f"No executed test cases for selected suite {suite}")
    if suite == "performance-queries" and len(cases) < MINIMUM_PERFORMANCE_QUERY_CASES:
        raise RuntimeError("Insufficient executed test cases for performance-queries")
    return len(cases)


def execution_counts(profile, directory=None, *, suites=None):
    """Count execution evidence instead of trusting an exit status alone."""
    counts = {}
    for suite, reports in junit_reports(profile, directory).items():
        if suites is not None and suite not in suites:
            continue
        if suite == "browser":
            # The worker union and the canonical report have the same proven identities.
            documents = execution_reports(reports[0].parent, combined=True)
            cases = [case for document in documents for case in document.findall(".//testcase")]
        else:
            cases = _read_test_cases(suite, reports)
        counts[suite] = _executed_count(suite, cases)
    return counts


def write_completion(profile, completed, *, expected_tree=None):
    """Publish evidence only after every selected command succeeded in this invocation."""
    required = required_suites(profile)
    if completed != required:
        raise RuntimeError(
            f"Suite completion mismatch: required={sorted(required)}, completed={sorted(completed)}"
        )
    counts = execution_counts(profile)
    source_tree = checkout_tree()
    if expected_tree is not None and source_tree != expected_tree:
        raise RuntimeError("Checkout changed while joining parallel evidence")
    REPORT.write_text(
        json.dumps(
            {
                "profile": profile,
                "source_tree": source_tree,
                "completed": sorted(completed),
                "executed_tests": counts,
            }
        ),
        encoding="utf-8",
    )
    print(f"Selected suites completed: {', '.join(sorted(completed))}", flush=True)
    summary = environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with Path(summary).open("a", encoding="utf-8") as output:
            output.write("\n## Executed suites\n\n" + ", ".join(sorted(completed)) + "\n")


def _matches_required_suites(completed, profile):
    """Require each selected suite exactly once."""
    if not isinstance(completed, list) or not all(isinstance(suite, str) for suite in completed):
        return False
    distinct = set(completed)
    return len(completed) == len(distinct) and distinct == required_suites(profile)


def _valid_counts(counts):
    """Only positive integer case counts constitute execution evidence."""
    return isinstance(counts, dict) and all(
        type(count) is int and count > 0 for count in counts.values()
    )


def verify_completion(profile, source_tree, report=REPORT):
    """Reject stale, partial, differently scoped or malformed evidence before tree publication."""
    document = json.loads(report.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise TypeError("Suite completion report must be an object")
    counts = document.get("executed_tests")
    identity_matches = (document.get("profile"), document.get("source_tree")) == (
        profile,
        source_tree,
    )
    if (
        not identity_matches
        or not _matches_required_suites(document.get("completed"), profile)
        or not _valid_counts(counts)
    ):
        raise RuntimeError(
            "Selected suite completion is not proven for this source tree and profile"
        )
    if counts != execution_counts(profile, report.parent):
        raise RuntimeError("Recorded execution counts differ from current test evidence")


def main():
    """Check a completed candidate's report using the caller's immutable scope and source tree."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--tree", required=True)
    options = parser.parse_args()
    verify_completion(options.profile, options.tree)


if __name__ == "__main__":
    main()
