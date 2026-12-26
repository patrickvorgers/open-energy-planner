"""Select the newest tested Checks bundle for the current main tree."""

import json
import os
import re
import sys
import urllib.request
from collections import defaultdict
from datetime import UTC, datetime

REPOSITORY = "patrickvorgers/open-energy-planner"
REPOSITORY_ID = 1444075572
API_ROOT = f"https://api.github.com/repos/{REPOSITORY}"
BUNDLE_ARTIFACT = "installation-bundle-amd64"
QUALITY_JOB = "Quality and integration (AMD64)"
MAIN_GATE_JOB = "candidate / Candidate and pre-build checks"
MAIN_REUSE_STEP = "Reuse an identical validated main merge when proven"
MAIN_EVENTS = ("push", "workflow_dispatch")
RUNS_API = f"{API_ROOT}/actions/workflows/checks.yaml/runs"
RUN_URL = f"https://github.com/{REPOSITORY}/actions/runs/"
REUSE_RECEIPT = re.compile(
    rf"Reuse \[successful candidate run (?P<run>[1-9][0-9]*)\]"
    rf"\({re.escape(RUN_URL)}(?P=run)\) and its "
    r"\[original installation bundle (?P<build>[1-9][0-9]*\.[1-9][0-9]*)\]"
    rf"\({re.escape(RUN_URL)}(?P=run)/artifacts/(?P<artifact>[1-9][0-9]*)\)\. "
    r"No new installation build was created\."
)
MAX_REUSE_LOG_BYTES = 16 * 1024 * 1024
BUNDLE_STEPS = (
    "Build matched private installation bundle",
    "Preserve matched installation artifacts",
)
SUCCESSFUL_STEP = ("completed", "success")
TREE_STEP_PREFIXES = ("Full CI source tree: ", "Selected CI source tree: ")
TREE_STEP_PATTERN = re.compile(r"^(?:Full|Selected) CI source tree: ([0-9a-f]{40})(?: \([^)]+\))?$")
SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
REQUEST_TIMEOUT_SECONDS = 20
RUNS_PER_PAGE = 30
ARTIFACTS_PER_PAGE = 100
JOBS_PER_PAGE = 100


class BundleSelectionError(RuntimeError):
    """Report why no verified current deployment bundle could be selected."""


def github_get(token):
    """Return a bounded reader for GitHub REST JSON and Actions job logs."""

    def get(url):
        """Read GitHub JSON or one bounded Actions job log."""
        request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json"})
        request.add_unredirected_header("Authorization", f"Bearer {token}")
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            if url.endswith("/logs"):
                data = response.read(MAX_REUSE_LOG_BYTES + 1)
                if len(data) > MAX_REUSE_LOG_BYTES:
                    raise ValueError("The Actions job log exceeds the supported size.")
                return data.decode("utf-8")
            return json.load(response)

    return get


def _read_json(get, url, description):
    """Treat unavailable or malformed API evidence as a selection failure."""
    try:
        document = get(url)
    except (OSError, ValueError) as error:
        raise BundleSelectionError(f"Could not read {description}: {error}") from error
    if not isinstance(document, dict):
        raise BundleSelectionError(f"Could not read {description}: invalid response.")
    return document


def _rows(document, key, description, *, paginated=False):
    """Read evidence rows, allowing further pages only for the run listing."""
    rows = document.get(key)
    if not isinstance(rows, list):
        raise BundleSelectionError(f"Invalid {description} evidence.")
    total_count = document.get("total_count")
    if "total_count" in document and type(total_count) is not int:
        raise BundleSelectionError(f"Invalid {description} evidence.")
    if not paginated and type(total_count) is int and total_count > len(rows):
        raise BundleSelectionError(f"Incomplete {description} evidence.")
    return rows


def _positive_int(value, description):
    """Require a positive API integer for an identifier or run number."""
    if type(value) is not int or value <= 0:
        raise BundleSelectionError(f"Invalid {description}.")
    return value


def _sha(value, description):
    """Require a full lowercase Git SHA from API evidence."""
    if not isinstance(value, str) or SHA_PATTERN.fullmatch(value) is None:
        raise BundleSelectionError(f"Invalid {description}.")
    return value


def _timestamp(value, description):
    """Parse an offset-aware API timestamp for attempt binding."""
    if not isinstance(value, str):
        raise BundleSelectionError(f"Missing {description} timestamp.")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise BundleSelectionError(f"Invalid {description} timestamp.") from error
    if parsed.tzinfo is None:
        raise BundleSelectionError(f"Invalid {description} timestamp.")
    return parsed.astimezone(UTC)


def _current_main(get):
    """Return the current main commit SHA and its Git tree SHA."""
    main = _read_json(get, f"{API_ROOT}/commits/main", "current main commit")
    main_sha = _sha(main.get("sha"), "current main commit SHA")
    main_commit = _read_json(
        get,
        f"{API_ROOT}/git/commits/{main_sha}",
        f"tree for current main commit {main_sha}",
    )
    tree = main_commit.get("tree")
    main_tree = _sha(
        tree.get("sha") if isinstance(tree, dict) else None,
        "current main tree SHA",
    )
    return main_sha, main_tree


def _successful_job(get, run_id, attempt, head_sha, name):
    """Return the named successful job from the exact run attempt, or None when skipped."""
    document = _read_json(
        get,
        f"{API_ROOT}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page={JOBS_PER_PAGE}",
        f"Checks jobs for run {run_id} attempt {attempt}",
    )
    jobs = _rows(document, "jobs", "Checks job")
    matching = [job for job in jobs if isinstance(job, dict) and job.get("name") == name]
    if len(matching) != 1:
        raise BundleSelectionError(f"Run {run_id} has no unique {name} job.")
    job = matching[0]
    if (
        job.get("run_id"),
        job.get("run_attempt"),
        job.get("head_sha"),
    ) != (run_id, attempt, head_sha):
        raise BundleSelectionError(f"Run {run_id} job identity does not match its attempt.")
    if job.get("status") != "completed":
        raise BundleSelectionError(f"Run {run_id} job is incomplete.")
    if job.get("conclusion") != "success":
        return None
    return job


def _step_outcomes(quality_job, run_id):
    """Group each named quality step by its recorded status and conclusion."""
    steps = quality_job.get("steps")
    if not isinstance(steps, list):
        raise BundleSelectionError(f"Run {run_id} has no quality step evidence.")
    outcomes = defaultdict(list)
    for step in steps:
        if isinstance(step, dict) and isinstance(step.get("name"), str):
            outcomes[step["name"]].append((step.get("status"), step.get("conclusion")))
    return outcomes


def _tested_tree(quality_job, run_id):
    """Return the one successful tested-tree marker after verifying packaging."""
    outcomes = _step_outcomes(quality_job, run_id)
    if any(outcomes.get(name) != [SUCCESSFUL_STEP] for name in BUNDLE_STEPS):
        raise BundleSelectionError(f"Run {run_id} did not complete installation packaging.")
    tree_steps = [
        name
        for name, statuses in outcomes.items()
        if name.startswith(TREE_STEP_PREFIXES) and SUCCESSFUL_STEP in statuses
    ]
    if len(tree_steps) != 1 or outcomes[tree_steps[0]].count(SUCCESSFUL_STEP) != 1:
        raise BundleSelectionError(f"Run {run_id} has missing or ambiguous tested tree evidence.")
    match = TREE_STEP_PATTERN.fullmatch(tree_steps[0])
    if match is None:
        raise BundleSelectionError(f"Run {run_id} has invalid tested tree evidence.")
    return match.group(1)


def _bundle_artifacts(document):
    """Return unexpired installation bundle artifacts from one complete run."""
    rows = _rows(document, "artifacts", "artifact")
    return [
        artifact
        for artifact in rows
        if isinstance(artifact, dict)
        and artifact.get("name") == BUNDLE_ARTIFACT
        and artifact.get("expired") is False
    ]


def _artifact_run(artifact):
    """Extract the run identity that GitHub attached to the artifact."""
    workflow_run = artifact.get("workflow_run")
    if not isinstance(workflow_run, dict):
        raise BundleSelectionError("Bundle artifact is missing its Checks run identity.")
    return (
        workflow_run.get("repository_id"),
        workflow_run.get("head_repository_id"),
        workflow_run.get("id"),
        workflow_run.get("head_sha"),
    )


def _artifact_for_job(bundle_artifacts, run_id, head_sha, quality_job):
    """Return the unique bundle artifact created by this successful quality job attempt."""
    job_started = _timestamp(quality_job.get("started_at"), "quality job start")
    job_completed = _timestamp(quality_job.get("completed_at"), "quality job completion")
    matched = []
    for artifact in bundle_artifacts:
        artifact_id = _positive_int(artifact.get("id"), "bundle artifact id")
        if _artifact_run(artifact) != (REPOSITORY_ID, REPOSITORY_ID, run_id, head_sha):
            raise BundleSelectionError("Bundle artifact is not bound to the selected Checks run.")
        created = _timestamp(artifact.get("created_at"), "bundle artifact creation")
        if job_started <= created <= job_completed:
            matched.append(artifact_id)
    if len(matched) > 1:
        raise BundleSelectionError("Run has ambiguous current installation bundle artifacts.")
    return matched[0] if matched else None


def _repository_runs(rows):
    """Yield Checks runs whose workflow and source repository are both upstream."""
    for run in rows:
        if not isinstance(run, dict):
            raise BundleSelectionError("Invalid Checks run evidence.")
        repositories = (run.get("repository"), run.get("head_repository"))
        if all(
            isinstance(repository, dict) and repository.get("id") == REPOSITORY_ID
            for repository in repositories
        ):
            yield run


def _is_main_run(run, main_sha):
    """Recognize GitHub metadata for Checks executed from the current main checkout."""
    return (run.get("head_branch"), run.get("head_sha")) == ("main", main_sha) and run.get(
        "event"
    ) in MAIN_EVENTS


def _reuse_log(get, job_id):
    """Read the trusted main job log without exposing temporary download URLs."""
    job_id = _positive_int(job_id, "main Checks job id")
    try:
        log = get(f"{API_ROOT}/actions/jobs/{job_id}/logs")
    except (OSError, ValueError) as error:
        raise BundleSelectionError(
            f"Could not read the main Checks reuse log for job {job_id}."
        ) from error
    if not isinstance(log, str):
        raise BundleSelectionError(f"Could not read the main Checks reuse log for job {job_id}.")
    return [line.partition(" ")[2] for line in log.splitlines()]


def _reuse_receipt(lines, main_tree):
    """Read the exact candidate identity attested by the trusted main job."""
    receipts = [match for line in lines if (match := REUSE_RECEIPT.fullmatch(line))]
    if not receipts:
        return None
    if len(receipts) != 1 or lines.count(f"Identical tested Git tree: `{main_tree}`.") != 1:
        raise BundleSelectionError("Invalid main Checks reuse evidence for the current tree.")
    receipt = receipts[0]
    return (int(receipt["run"]), receipt["build"]), int(receipt["artifact"])


def _main_reuses(get, main_sha, main_tree):
    """Find original installation bundles verified by successful push Checks on main."""
    url = f"{RUNS_API}?branch=main&event=push&head_sha={main_sha}&status=success&per_page={RUNS_PER_PAGE}"
    document = _read_json(get, url, f"successful push Checks for main commit {main_sha}")
    receipts = {}
    for run in _repository_runs(_rows(document, "workflow_runs", "main workflow run")):
        if not _is_main_run(run, main_sha) or run.get("event") != "push":
            raise BundleSelectionError(f"Invalid Checks reuse run for main commit {main_sha}.")
        run_id = _positive_int(run.get("id"), "main Checks run id")
        attempt = _positive_int(run.get("run_attempt"), "main Checks run attempt")
        job = _successful_job(get, run_id, attempt, main_sha, MAIN_GATE_JOB)
        if job is None or _step_outcomes(job, run_id).get(MAIN_REUSE_STEP) != [SUCCESSFUL_STEP]:
            continue
        receipt = _reuse_receipt(_reuse_log(get, job.get("id")), main_tree)
        if receipt is None:
            continue
        candidate, artifact = receipt
        if receipts.setdefault(candidate, artifact) != artifact:
            raise BundleSelectionError("Main Checks reported conflicting reuse evidence.")
    return receipts


def _verified_artifact(get, run, main_tree):
    """Return the unexpired artifact from the exact successful tested job."""
    run_id, attempt = run["id"], run["run_attempt"]
    head_sha = _sha(run.get("head_sha"), "Checks run head SHA")
    artifacts = _read_json(
        get,
        f"{API_ROOT}/actions/runs/{run_id}/artifacts?per_page={ARTIFACTS_PER_PAGE}",
        f"artifacts for Checks run {run_id}",
    )
    bundle_artifacts = _bundle_artifacts(artifacts)
    if not bundle_artifacts:
        return None
    quality_job = _successful_job(get, run_id, attempt, head_sha, QUALITY_JOB)
    if quality_job is None or _tested_tree(quality_job, run_id) != main_tree:
        return None
    return _artifact_for_job(bundle_artifacts, run_id, head_sha, quality_job)


def _matching_run(get, rows, main_sha, main_tree, receipts):
    """Return the first tested bundle backed by main for the current tree."""
    for run in _repository_runs(rows):
        run_id = _positive_int(run.get("id"), "Checks run id")
        attempt = _positive_int(run.get("run_attempt"), "Checks run attempt")
        run_number = _positive_int(run.get("run_number"), "Checks run number")
        build = f"{run_number}.{attempt}"
        reused_artifact_id = receipts.get((run_id, build))
        if reused_artifact_id is None and not _is_main_run(run, main_sha):
            continue
        artifact_id = _verified_artifact(get, run, main_tree)
        if artifact_id is None:
            continue
        if reused_artifact_id is not None and artifact_id != reused_artifact_id:
            raise BundleSelectionError(
                f"Bundle artifact for Checks run {run_id} differs from main's reuse evidence."
            )
        return run_id, artifact_id, build
    return None


def select_latest_bundle(get):
    """Return the newest successful Checks run, artifact and build verified for main's tree.

    Raises BundleSelectionError naming the current main SHA when no run matches.
    """
    main_sha, main_tree = _current_main(get)
    receipts = _main_reuses(get, main_sha, main_tree)
    page = 1
    while True:
        runs = _read_json(
            get,
            f"{RUNS_API}?status=success&per_page={RUNS_PER_PAGE}&page={page}",
            f"successful Checks runs page {page}",
        )
        rows = _rows(runs, "workflow_runs", "workflow run", paginated=True)
        selection = _matching_run(get, rows, main_sha, main_tree, receipts)
        if selection is not None:
            return selection
        if len(rows) < RUNS_PER_PAGE:
            break
        page += 1
    raise BundleSelectionError(
        f"No successful Checks run has a verified unexpired {BUNDLE_ARTIFACT} artifact "
        f"for the current main commit {main_sha}."
    )


def main():
    """Print verified run, artifact and build identifiers, or reject the deployment."""
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        print("GITHUB_TOKEN is required to select a dev bundle.", file=sys.stderr)
        return 1
    try:
        run_id, artifact_id, build = select_latest_bundle(github_get(token))
    except BundleSelectionError as error:
        print(error, file=sys.stderr)
        return 1
    print(run_id, artifact_id, build)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
