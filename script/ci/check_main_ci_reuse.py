"""Reuse exact verified merges with full or selected coverage and original artifact proof.

The successful quality job publishes its tested Git tree in a fixed step-name
contract. GitHub Actions job metadata owns that evidence. PR descriptions,
labels and arbitrary commit statuses cannot supply it. This is the same
owner-controlled workflow boundary as candidate admission, not protection
against repository writers who can change the workflow itself.
"""

import json
import re
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from os import environ
from pathlib import Path
from subprocess import SubprocessError

from script.ci.check_commit_signatures import GitHub, VerificationError, sha
from script.ci.proof_git import base_test_only_profile, checkout_tree

WORKFLOW_PATH = ".github/workflows/checks.yaml"
QUALITY_JOB = "Quality and integration (AMD64)"
FULL_SUITE_STEP = "Native checks, planner scenarios, app smoke and real HA handoff"
COMPLETION_STEP = "Full CI suite completion"
TREE_STEP_PREFIX = "Full CI source tree: "
TEST_TREE_STEP_PREFIX = "Test-only CI source tree: "
SELECTED_TREE_STEP_PREFIX = "Selected CI source tree: "
BUNDLE_ARTIFACT = "installation-bundle-amd64"
REPORT_ARTIFACT = "test-reports-amd64"
API_PAGE_SIZE = 100


def require(condition, message):
    """Reject incomplete or inconsistent reuse evidence with a credential-free reason."""
    if not condition:
        raise VerificationError(message)


def positive_id(value):
    """Require an actual positive API integer before inserting it into an API path."""
    require(type(value) is int and value > 0, "Invalid evidence identifier")
    return value


def timestamp(value):
    """Parse an explicit offset-aware API timestamp before comparing artifact lifetimes."""
    require(isinstance(value, str), "Missing evidence timestamp")
    result = datetime.fromisoformat(value)
    require(result.tzinfo is not None, "Evidence timestamp has no timezone")
    return result


def _verified_commit_parents(commit, commit_sha, tree_sha):
    """Require the exact signed merge commit and return its two parents."""
    message = "Main merge identity or signature differs"
    require(
        commit.get("sha") == commit_sha and commit.get("tree", {}).get("sha") == tree_sha,
        message,
    )
    verification = commit.get("verification", {})
    require(verification.get("verified") is True and verification.get("reason") == "valid", message)
    parents = commit.get("parents")
    require(isinstance(parents, list) and len(parents) == 2, "Not a two-parent merge")
    return tuple(sha(parent["sha"]) for parent in parents)


def _require_matching_merged_pull(pull, commit_sha, parents, repository):
    """Bind the associated merged PR to the commit, parents and repository."""
    message = "Merged PR does not identify this main merge"
    require(pull.get("merged") is True and pull.get("merge_commit_sha") == commit_sha, message)
    require(pull.get("base", {}).get("ref") == "main", message)
    for side, parent in zip(("base", "head"), parents, strict=True):
        require(pull.get(side, {}).get("sha") == parent, message)
    require(
        all(
            pull.get(side, {}).get("repo", {}).get("full_name") == repository
            for side in ("base", "head")
        ),
        message,
    )


def _platform_merge_reference(commit, repository):
    """Find one direct PR lookup in a standard GitHub merge header after signature verification."""
    message = "Main merge has no unique PR association"
    committer = commit.get("committer")
    require(isinstance(committer, dict), message)
    require(
        (committer.get("name"), committer.get("email")) == ("GitHub", "noreply@github.com"),
        message,
    )
    title = commit.get("message")
    require(isinstance(title, str), message)
    match = re.fullmatch(
        r"Merge pull request #([1-9][0-9]{0,9}) from ([A-Za-z0-9_.-]+)/(\S+)",
        title.partition("\n")[0],
    )
    require(match is not None, message)
    number, owner, branch = match.groups()
    require(owner.lower() == repository.partition("/")[0].lower(), message)
    return int(number), branch


def _merge_pull_reference(associated, commit, repository, commit_sha):
    """Keep ambiguous index results closed and use a direct lookup only when the index is empty."""
    require(len(associated) < API_PAGE_SIZE, "Incomplete PR association evidence")
    if not associated:
        return _platform_merge_reference(commit, repository)
    matching = [
        pull
        for pull in associated
        if pull.get("merge_commit_sha") == commit_sha and pull.get("base", {}).get("ref") == "main"
    ]
    require(len(matching) == 1, "Main merge has no unique PR association")
    return positive_id(matching[0]["number"]), None


def _main_merge_parents(client, repository, commit_sha, tree_sha):
    """Return the exact merge parents after verifying the signature, tree and merged PR."""
    root = f"repos/{repository}"
    commit = client.get(f"{root}/git/commits/{commit_sha}")
    parents = _verified_commit_parents(commit, commit_sha, tree_sha)
    associated = client.get_list(f"{root}/commits/{commit_sha}/pulls?per_page={API_PAGE_SIZE}")
    number, branch = _merge_pull_reference(associated, commit, repository, commit_sha)
    pull = client.get(f"{root}/pulls/{number}")
    _require_matching_merged_pull(pull, commit_sha, parents, repository)
    if branch is not None:
        require(
            positive_id(pull.get("number")) == number and pull.get("head", {}).get("ref") == branch,
            "Direct merged PR does not match the platform merge reference",
        )
    return parents


def _complete_evidence_rows(document, key, message):
    """Require a complete and bounded page before interpreting its evidence."""
    rows = document.get(key)
    require(
        isinstance(rows, list)
        and type(document.get("total_count")) is int
        and document["total_count"] == len(rows) <= API_PAGE_SIZE,
        message,
    )
    return rows


def _is_completed_pr_trigger(run, repository):
    """Only trust completed first attempts of the upstream PR workflow as skippable."""
    return (
        (run.get("run_attempt"), run.get("status"), run.get("conclusion"))
        in ((1, "completed", "success"), (1, "completed", "skipped"))
        and (run.get("path"), run.get("event")) == (WORKFLOW_PATH, "pull_request")
        and all(
            run.get(field, {}).get("full_name") == repository
            for field in ("repository", "head_repository")
        )
    )


def _non_candidate_run(client, root, run):
    """Recognize exact parked or ignored runs without dropping real candidate failures."""
    if not _is_completed_pr_trigger(run, root.removeprefix("repos/")):
        return False
    run_id = positive_id(run.get("id"))
    path = f"{root}/actions/runs/{run_id}/attempts/1/jobs?per_page={API_PAGE_SIZE}"
    jobs = _complete_evidence_rows(client.get(path), "jobs", "Incomplete parked candidate evidence")
    if not all(
        (job.get("run_id"), job.get("run_attempt"), job.get("head_sha"))
        == (run_id, 1, run.get("head_sha"))
        for job in jobs
    ):
        raise VerificationError("Parked candidate job identity mismatch")
    if run.get("conclusion") == "success" and _has_parked_admission_step(jobs):
        return True
    return _has_skipped_admission(jobs)


def _has_skipped_admission(jobs):
    """An ignored event skipped admission itself and every dependent job."""
    admission = [job for job in jobs if job.get("name") == "candidate"]
    return len(admission) == 1 and all(
        (job.get("status"), job.get("conclusion")) == ("completed", "skipped") for job in jobs
    )


def _has_parked_admission_step(jobs):
    """Recognize the sole successful admission job and its explicit parked marker."""
    active = [job for job in jobs if job.get("conclusion") != "skipped"]
    if len(active) != 1 or (
        active[0].get("name"),
        active[0].get("status"),
        active[0].get("conclusion"),
    ) != ("candidate / Candidate and pre-build checks", "completed", "success"):
        return False
    steps = active[0].get("steps", [])
    parked = [step for step in steps if step.get("name") == "Parked before heavy candidate CI"]
    return len(parked) == 1 and (parked[0].get("status"), parked[0].get("conclusion")) == (
        "completed",
        "success",
    )


def _latest_candidate_run(client, root, head_sha):
    """Select the newest complete run list without hiding later failures or pending work."""
    runs = client.get(
        f"{root}/actions/workflows/checks.yaml/runs?event=pull_request"
        f"&head_sha={head_sha}&per_page={API_PAGE_SIZE}"
    )
    message = "Missing or incomplete candidate run evidence"
    candidates = _complete_evidence_rows(runs, "workflow_runs", message)
    require(bool(candidates), message)
    require(
        len({positive_id(candidate["id"]) for candidate in candidates}) == len(candidates)
        and len({positive_id(candidate["run_number"]) for candidate in candidates})
        == len(candidates),
        "Ambiguous candidate run evidence",
    )
    for candidate in sorted(
        candidates, key=lambda row: positive_id(row["run_number"]), reverse=True
    ):
        if not _non_candidate_run(client, root, candidate):
            return candidate
    raise VerificationError(message)


def _candidate_quality_steps(client, root, run_attempt, head_sha):
    """Require one passing quality job for the exact attempt before reading its steps."""
    run_id, attempt = run_attempt
    jobs = client.get(
        f"{root}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page={API_PAGE_SIZE}"
    )
    rows = _complete_evidence_rows(jobs, "jobs", "Incomplete candidate job evidence")
    quality = [job for job in rows if job.get("name") == QUALITY_JOB]
    require(len(quality) == 1, "Missing or ambiguous quality job")
    quality = quality[0]
    message = "Quality job did not pass this candidate attempt"
    require(
        quality.get("status") == "completed" and quality.get("conclusion") == "success", message
    )
    require(
        (quality.get("run_id"), quality.get("run_attempt"), quality.get("head_sha"))
        == (run_id, attempt, head_sha),
        message,
    )
    steps = quality.get("steps")
    require(isinstance(steps, list), "Missing candidate suite step evidence")
    return quality, steps, rows


def _successful_quality_step(steps, name):
    """Return a uniquely successful candidate step with the specified name."""
    matching_steps = [step for step in steps if step.get("name") == name]
    require(
        len(matching_steps) == 1
        and matching_steps[0].get("status") == "completed"
        and matching_steps[0].get("conclusion") == "success",
        "Candidate suite or identical tested tree not proven",
    )
    return matching_steps[0]


def require_completed_pr_candidate(client, request):
    """Prove the newest candidate passed on the exact frozen PR head and base."""
    root = f"repos/{request.repository}"
    workflow = client.get(f"{root}/actions/workflows/checks.yaml")
    run = _latest_candidate_run(client, root, request.head)
    require(
        workflow.get("path") == WORKFLOW_PATH
        and run.get("path") == WORKFLOW_PATH
        and positive_id(run["workflow_id"]) == positive_id(workflow["id"])
        and run.get("event") == "pull_request"
        and run.get("head_sha") == request.head
        and run.get("repository", {}).get("full_name") == request.repository
        and run.get("status") == "completed"
        and run.get("conclusion") == "success",
        "Latest PR candidate did not succeed",
    )
    attempt = positive_id(run["id"]), positive_id(run["run_attempt"])
    _, steps, jobs = _candidate_quality_steps(client, root, attempt, request.head)
    marker = f"PR candidate #{request.number}: {request.head} on {request.base}"
    _successful_quality_step(steps, marker)
    require_current_pr_candidate(client, request, run)
    return run, steps, jobs


def require_current_pr_candidate(client, request, run):
    """Reject a new run or attempt after checking the frozen candidate's evidence."""
    root = f"repos/{request.repository}"
    require(
        _latest_candidate_run(client, root, request.head) == run,
        "Candidate changed while reading its evidence",
    )


@dataclass(frozen=True)
class CandidateSuitePolicy:
    """Trusted main's selection for the frozen PR source."""

    profile: str
    tree: str
    machines: frozenset[str]


def _successful_candidate_job(jobs, name):
    """Require one completed job from the frozen candidate attempt."""
    matching = [job for job in jobs if job.get("name") == name]
    require(
        len(matching) == 1
        and matching[0].get("status") == "completed"
        and matching[0].get("conclusion") == "success",
        f"Missing successful selected CI job: {name}",
    )
    return matching[0]


def require_candidate_suite_results(request, steps, jobs, policy):
    """Check execution and coverage independently of the PR's revision marker."""
    for name in sorted(policy.machines):
        job = _successful_candidate_job(jobs, f"Selected tests ({name})")
        _successful_quality_step(job.get("steps") or [], "Execute this machine's assigned suites")
    if policy.profile == "documentation":
        _successful_quality_step(steps, "Documentation, Ruff and CI routing checks")
    else:
        _candidate_coverage(steps, request.base, request.head, policy.tree)
    if "ha" in policy.machines:
        _successful_candidate_job(jobs, "Home Assistant minimum compatibility (AMD64)")


def _full_tree_step(marker, base_sha, commit_sha, tree_sha):
    """Accept the legacy full marker or verify the profile-qualified tree and scope."""
    tree_step = TREE_STEP_PREFIX + tree_sha
    if marker == tree_step:
        return tree_step
    performance = base_test_only_profile(
        base_sha, commit_sha, selector="performance_queries_required"
    )
    proven_profile = marker.removeprefix(TREE_STEP_PREFIX + tree_sha + " (")
    require(
        proven_profile in {"full)", "full+performance-queries)"},
        "Candidate suite or identical tested tree not proven",
    )
    require(
        performance is not True or proven_profile == "full+performance-queries)",
        "Immutable base policy requires query performance evidence",
    )
    return tree_step + " (" + proven_profile


def _successful_tree_marker(steps):
    """Read one unambiguous successful tested-tree marker."""
    tree_steps = [
        step
        for step in steps
        if step.get("status") == "completed"
        and step.get("conclusion") == "success"
        and step.get("name", "").startswith(
            (TREE_STEP_PREFIX, TEST_TREE_STEP_PREFIX, SELECTED_TREE_STEP_PREFIX)
        )
    ]
    require(len(tree_steps) == 1, "Missing or ambiguous tested tree proof")
    return tree_steps[0]["name"]


def _tree_coverage(marker, base_sha, commit_sha, tree_sha):
    """Independently verify the scope named by the successful tree marker."""
    test_only = marker.startswith(TEST_TREE_STEP_PREFIX)
    focused_product = marker.startswith(SELECTED_TREE_STEP_PREFIX)
    if not (test_only or focused_product):
        return _full_tree_step(marker, base_sha, commit_sha, tree_sha), False, False, None
    if test_only:
        profile = base_test_only_profile(base_sha, commit_sha)
        prefix = TEST_TREE_STEP_PREFIX
    else:
        profile = base_test_only_profile(base_sha, commit_sha, selector="candidate_reuse_profile")
        prefix = SELECTED_TREE_STEP_PREFIX
    require(profile is not None, "Immutable base policy does not prove focused coverage")
    return f"{prefix}{tree_sha} ({profile})", test_only, focused_product, profile


def _candidate_coverage(steps, base_sha, commit_sha, tree_sha):
    """Bind successful ordered test steps to the exact tree and immutable scope policy."""
    marker = _successful_tree_marker(steps)
    tree_step, test_only, focused_product, profile = _tree_coverage(
        marker, base_sha, commit_sha, tree_sha
    )
    focused = test_only or focused_product
    suite_step = "Selected native and integration suites" if focused else FULL_SUITE_STEP
    completion_step = "Selected CI suite completion" if focused else COMPLETION_STEP
    matched_steps = [
        _successful_quality_step(steps, name) for name in (suite_step, completion_step, tree_step)
    ]
    require(
        positive_id(matched_steps[2].get("number"))
        > positive_id(matched_steps[1].get("number"))
        > positive_id(matched_steps[0].get("number")),
        "Tree proof did not follow suite completion",
    )
    return test_only, focused_product, profile


def _main_push_tree(event, repository, commit_sha, tree_sha):
    """Accept an exact non-forced main push before loading candidate evidence."""
    message = "Not an ordinary main push"
    require(
        re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository or "")
        and event.get("repository", {}).get("full_name") == repository,
        message,
    )
    require(
        event.get("ref") == "refs/heads/main"
        and event.get("after") == sha(commit_sha)
        and event.get("forced") is False,
        message,
    )
    return sha(tree_sha)


def check(event, repository, commit_sha, tree_sha, client, now=None):
    """Return original run/bundle identities only after every reuse invariant passes.

    Only ordinary two-parent, GitHub-verified merges onto main qualify. Inspect
    the associated merged PR and its newest successful Checks candidate. Require
    the exact current-attempt quality job, suite completion, tested-tree marker
    and unexpired original artifact. Focused reuse additionally requires the
    first parent's independent selection and exact profile. Recheck the latest run.
    Any exception is handled by the caller as a request for the full pipeline.
    """
    tree_sha = _main_push_tree(event, repository, commit_sha, tree_sha)
    root = f"repos/{repository}"
    base_sha, head_sha = _main_merge_parents(client, repository, commit_sha, tree_sha)
    workflow = client.get(f"{root}/actions/workflows/checks.yaml")
    workflow_id = positive_id(workflow["id"])
    require(workflow.get("path") == WORKFLOW_PATH, "Unexpected candidate workflow")

    run = _latest_candidate_run(client, root, head_sha)
    run_id = positive_id(run["id"])
    attempt = positive_id(run["run_attempt"])
    build_number = positive_id(run["run_number"])

    numeric_identity = {
        "id": run_id,
        "workflow_id": workflow_id,
        "run_attempt": attempt,
        "run_number": build_number,
    }
    run_attributes = {
        "path": WORKFLOW_PATH,
        "head_sha": head_sha,
        "event": "pull_request",
        "status": "completed",
        "conclusion": "success",
    }

    def eligible_run(value):
        """Bind success to this exact repository, workflow, head and attempt."""
        if not all(
            type(value.get(key)) is int and value[key] == expected
            for key, expected in numeric_identity.items()
        ):
            return False
        if not all(value.get(key) == expected for key, expected in run_attributes.items()):
            return False
        return all(
            value.get(field, {}).get("full_name") == repository
            for field in ("repository", "head_repository")
        )

    require(eligible_run(run), "Untrusted or unsuccessful candidate run")
    quality, steps, _ = _candidate_quality_steps(client, root, (run_id, attempt), head_sha)
    test_only, focused_product, profile = _candidate_coverage(steps, base_sha, commit_sha, tree_sha)
    artifacts = client.get(f"{root}/actions/runs/{run_id}/artifacts?per_page={API_PAGE_SIZE}")
    rows = _complete_evidence_rows(artifacts, "artifacts", "Incomplete artifact evidence")

    def original_artifact(artifact_name):
        """Require an original artifact created during this successful candidate attempt."""
        matching_artifacts = [
            artifact for artifact in rows if artifact.get("name") == artifact_name
        ]
        require(len(matching_artifacts) == 1, f"Missing or ambiguous original {artifact_name}")
        artifact = matching_artifacts[0]
        artifact_id = positive_id(artifact["id"])
        message = f"Original {artifact_name} is expired or belongs to another candidate attempt"
        require(
            artifact.get("expired") is False
            and timestamp(artifact.get("expires_at")) > (now or datetime.now(UTC)),
            message,
        )
        require(
            timestamp(quality.get("started_at"))
            <= timestamp(artifact.get("created_at"))
            <= timestamp(quality.get("completed_at")),
            message,
        )
        origin = artifact.get("workflow_run", {})
        require(origin.get("id") == run_id and origin.get("head_sha") == head_sha, message)
        digest = artifact.get("digest")
        require(isinstance(digest, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", digest), message)
        return artifact_id

    artifact_id = original_artifact(REPORT_ARTIFACT if test_only else BUNDLE_ARTIFACT)
    report_id = original_artifact(REPORT_ARTIFACT) if focused_product else None
    require(
        eligible_run(_latest_candidate_run(client, root, head_sha)),
        "Candidate changed while reading its evidence",
    )
    result = {
        "reuse": "true",
        "tested_run_id": str(run_id),
        "tested_tree": tree_sha,
    }
    if test_only:
        return {**result, "test_only_profile": profile, "test_report_artifact_id": str(artifact_id)}
    return {
        **result,
        "installation_artifact_id": str(artifact_id),
        "installation_build": f"{build_number}.{attempt}",
        **(
            {"candidate_profile": profile, "test_report_artifact_id": str(report_id)}
            if focused_product
            else {}
        ),
    }


def main():
    """Keep full checks on any missing evidence and publish only validated reuse identities."""
    result = {"reuse": "false"}
    if environ.get("GITHUB_EVENT_NAME") == "push":
        try:
            event = json.loads(Path(environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
            commit_sha = sha(environ["GITHUB_SHA"])
            tree_sha = checkout_tree(commit_sha)
            result = check(
                event,
                environ["GITHUB_REPOSITORY"],
                commit_sha,
                tree_sha,
                GitHub(environ["GITHUB_TOKEN"]),
            )
        except VerificationError as error:
            print(f"Full main CI retained: {error}.")
        except (
            OSError,
            KeyError,
            ValueError,
            TypeError,
            AttributeError,
            IndexError,
            SubprocessError,
        ):
            print(
                "Full main CI retained. Exact successful candidate and required artifact not proven."
            )
    else:
        print("Full candidate, manual and release checks retained.")
    with Path(environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write("".join(f"{name}={value}\n" for name, value in result.items()))
    summary = "Full checks required. No candidate evidence was reused.\n"
    if result["reuse"] == "true":
        run_url = (
            f"https://github.com/{environ['GITHUB_REPOSITORY']}/actions/runs/"
            f"{result['tested_run_id']}"
        )
        if "test_only_profile" in result:
            summary = (
                f"Identical test-only Git tree: `{result['tested_tree']}`.\n\n"
                f"Immutable base policy confirms `{result['test_only_profile']}`. "
                f"Reuse [successful candidate run {result['tested_run_id']}]({run_url}) and its "
                f"[original test reports]({run_url}/artifacts/{result['test_report_artifact_id']}). "
                "No installation bundle or deployment is authorized by this evidence.\n"
            )
        else:
            summary = (
                f"Identical tested Git tree: `{result['tested_tree']}`.\n\n"
                f"Reuse [successful candidate run {result['tested_run_id']}]({run_url}) and its "
                f"[original installation bundle {result['installation_build']}]"
                f"({run_url}/artifacts/{result['installation_artifact_id']}). "
                "No new installation build was created.\n"
                + (
                    f"Immutable base policy confirms focused coverage `{result['candidate_profile']}`. "
                    "This is exact selected-suite evidence, not full validation or deployment authorization.\n"
                    if "candidate_profile" in result
                    else ""
                )
            )
        print(summary.strip())
    with Path(environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as output:
        output.write(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
