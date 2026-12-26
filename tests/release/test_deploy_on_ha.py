"""Verify dev deployment bundle selection against mocked GitHub API evidence."""

import pytest

from tools.select_deploy_bundle import BundleSelectionError, select_latest_bundle_run

API = "https://api.github.com/repos/patrickvorgers/open-energy-planner"
MAIN_SHA = "1" * 40
MAIN_TREE = "a" * 40
CANDIDATE_SHA = "2" * 40
OTHER_SHA = "3" * 40
BUNDLE = "installation-bundle-amd64"


def _responses(*runs):
    """Build independent main and workflow run API documents for one test page."""
    return {
        f"{API}/commits/main": {"sha": MAIN_SHA},
        f"{API}/git/commits/{MAIN_SHA}": {"tree": {"sha": MAIN_TREE}},
        f"{API}/actions/workflows/checks.yaml/runs?status=success&per_page=30&page=1": {
            "workflow_runs": list(runs),
        },
    }


def test_selects_newest_unexpired_bundle_whose_tree_matches_current_main():
    """A newer main run without a bundle and older mismatches are skipped for the matching candidate."""
    documents = _responses(
        {"id": 301, "head_sha": OTHER_SHA},
        {"id": 302, "head_sha": CANDIDATE_SHA},
        {"id": 303, "head_sha": OTHER_SHA},
        {"id": 304, "head_sha": CANDIDATE_SHA},
        {"id": 305, "head_sha": CANDIDATE_SHA},
    )
    documents[f"{API}/actions/runs/301/artifacts?per_page=100"] = {"artifacts": []}
    documents[f"{API}/actions/runs/302/artifacts?per_page=100"] = {
        "artifacts": [{"name": BUNDLE, "expired": True}],
    }
    documents[f"{API}/actions/runs/303/artifacts?per_page=100"] = {
        "artifacts": [{"name": BUNDLE, "expired": False}],
    }
    documents[f"{API}/git/commits/{OTHER_SHA}"] = {"tree": {"sha": "b" * 40}}
    documents[f"{API}/actions/runs/304/artifacts?per_page=100"] = {
        "artifacts": [{"name": BUNDLE, "expired": False}],
    }
    documents[f"{API}/git/commits/{CANDIDATE_SHA}"] = {"tree": {"sha": MAIN_TREE}}
    requested = []

    def get(url):
        """Serve only mocked API responses and record the requested URLs."""
        requested.append(url)
        return documents[url]

    assert select_latest_bundle_run(get) == 304
    assert all("branch=" not in url for url in requested)
    assert f"{API}/git/commits/{CANDIDATE_SHA}" in requested
    assert f"{API}/actions/runs/305/artifacts?per_page=100" not in requested


def test_paginates_successful_runs_until_a_matching_bundle_is_found():
    """A complete first page without a match continues with the next successful-run page."""
    first_page = [{"id": 1000 + index, "head_sha": OTHER_SHA} for index in range(30)]
    documents = _responses(*first_page)
    documents[f"{API}/actions/workflows/checks.yaml/runs?status=success&per_page=30&page=2"] = {
        "workflow_runs": [{"id": 2000, "head_sha": CANDIDATE_SHA}]
    }
    documents[f"{API}/actions/runs/2000/artifacts?per_page=100"] = {
        "artifacts": [{"name": BUNDLE, "expired": False}],
    }
    documents[f"{API}/git/commits/{CANDIDATE_SHA}"] = {"tree": {"sha": MAIN_TREE}}

    def get(url):
        """Treat all first-page runs as bundleless and return the matching second page."""
        if url.startswith(f"{API}/actions/runs/10") and url.endswith("/artifacts?per_page=100"):
            return {"artifacts": []}
        return documents[url]

    assert select_latest_bundle_run(get) == 2000


def test_no_matching_bundle_fails_with_current_main_sha():
    """Expired bundles and bundles from another tree never stand in for the current main tree."""
    documents = _responses(
        {"id": 401, "head_sha": CANDIDATE_SHA},
        {"id": 402, "head_sha": OTHER_SHA},
    )
    documents[f"{API}/actions/runs/401/artifacts?per_page=100"] = {
        "artifacts": [{"name": BUNDLE, "expired": False}],
    }
    documents[f"{API}/git/commits/{CANDIDATE_SHA}"] = {"tree": {"sha": "b" * 40}}
    documents[f"{API}/actions/runs/402/artifacts?per_page=100"] = {
        "artifacts": [{"name": BUNDLE, "expired": True}],
    }

    with pytest.raises(BundleSelectionError, match=rf"current main commit {MAIN_SHA}"):
        select_latest_bundle_run(documents.__getitem__)
