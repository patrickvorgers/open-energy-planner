"""Select the newest unexpired deployment bundle built for the current main tree."""

import json
import os
import sys
import urllib.request

REPOSITORY = "patrickvorgers/open-energy-planner"
API_ROOT = f"https://api.github.com/repos/{REPOSITORY}"
BUNDLE_ARTIFACT = "installation-bundle-amd64"
RUNS_PER_PAGE = 30
ARTIFACTS_PER_PAGE = 100


class BundleSelectionError(RuntimeError):
    """Report why no current, unexpired deployment bundle could be selected."""


def github_get(token):
    """Return a reader for GitHub REST JSON endpoints using the supplied token."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }

    def get(url):
        """Read one GitHub REST JSON document."""
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(request) as response:
            return json.load(response)

    return get


def _has_unexpired_bundle(artifacts):
    """Return whether an artifact page contains a current installation bundle."""
    return any(
        artifact.get("name") == BUNDLE_ARTIFACT and artifact.get("expired") is False
        for artifact in artifacts.get("artifacts", [])
    )


def _run_matches_main_tree(get, run_id, head_sha, main_tree):
    """Return whether one successful run has an unexpired bundle for main's tree."""
    try:
        artifacts = get(f"{API_ROOT}/actions/runs/{run_id}/artifacts?per_page={ARTIFACTS_PER_PAGE}")
        if not _has_unexpired_bundle(artifacts):
            return False
        commit = get(f"{API_ROOT}/git/commits/{head_sha}")
    except (OSError, ValueError):
        return False
    return commit.get("tree", {}).get("sha") == main_tree


def _current_main(get):
    """Return the current main commit SHA and its Git tree SHA."""
    main = get(f"{API_ROOT}/commits/main")
    main_sha = main.get("sha")
    if not isinstance(main_sha, str) or not main_sha:
        raise BundleSelectionError("Could not read the current main commit SHA.")
    main_commit = get(f"{API_ROOT}/git/commits/{main_sha}")
    main_tree = main_commit.get("tree", {}).get("sha")
    if not isinstance(main_tree, str) or not main_tree:
        raise BundleSelectionError(f"Could not read the tree for current main commit {main_sha}.")
    return main_sha, main_tree


def _matching_run(get, rows, main_tree):
    """Return the first run on one page with an unexpired bundle for main's tree."""
    for run in rows:
        run_id = run.get("id")
        head_sha = run.get("head_sha")
        if type(run_id) is not int or not isinstance(head_sha, str) or not head_sha:
            continue
        if _run_matches_main_tree(get, run_id, head_sha, main_tree):
            return run_id
    return None


def select_latest_bundle_run(get):
    """Return the newest successful Checks run whose unexpired bundle has main's tree.

    Raises BundleSelectionError naming the current main SHA when no run matches.
    """
    main_sha, main_tree = _current_main(get)
    page = 1
    while True:
        runs = get(
            f"{API_ROOT}/actions/workflows/checks.yaml/runs"
            f"?status=success&per_page={RUNS_PER_PAGE}&page={page}"
        )
        rows = runs.get("workflow_runs", [])
        run_id = _matching_run(get, rows, main_tree)
        if run_id is not None:
            return run_id
        if len(rows) < RUNS_PER_PAGE:
            break
        page += 1
    raise BundleSelectionError(
        f"No successful Checks run has an unexpired {BUNDLE_ARTIFACT} artifact "
        f"matching the current main commit {main_sha}."
    )


def main():
    """Print the selected run ID and reject the deployment when none matches."""
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        raise BundleSelectionError("GITHUB_TOKEN is required to select a dev bundle.")
    try:
        run_id = select_latest_bundle_run(github_get(token))
    except BundleSelectionError as error:
        print(error, file=sys.stderr)
        return 1
    print(run_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
