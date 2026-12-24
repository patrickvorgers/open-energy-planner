"""Read current formal review, discussion and provider gates before Ready and again before merge.

This trusted-main workflow never dismisses a review or grants approval. Finding
disposition remains the existing operator attestation, including outside-diff
findings. An owner exception records the required quality check on the frozen
PR head after every non-provider gate passes, so candidate CI can be skipped.
A successful snapshot does not replace the expected-head merge guard.
"""

import json
from dataclasses import dataclass
from html import escape
from os import environ
from pathlib import Path
from subprocess import SubprocessError

from script.ci.check_ci_candidate import (
    OWNER_REVIEW_ACCOUNT_ID,
    OWNER_REVIEW_REPOSITORY,
    OWNER_REVIEW_REPOSITORY_ID,
    OWNER_REVIEW_WORKFLOW,
    DispositionRequest,
    ReviewTarget,
    ScanUnchangedRequest,
    changed_files,
    current_checks,
    require_included_base,
    require_prerequisites,
    require_repowise_disposition,
    require_review_evidence,
    require_unchanged_repowise_scan,
    review_comments,
)
from script.ci.check_commit_signatures import GitHub, VerificationError, sha
from script.ci.check_main_ci_reuse import (
    CandidateSuitePolicy,
    require_candidate_suite_results,
    require_completed_pr_candidate,
    require_current_pr_candidate,
)
from script.ci.ci_scope import select_profile
from script.ci.parallel_checks import machine_matrix
from script.ci.pr_readiness import (
    FormalReviewRequest,
    require_clear_formal_reviews,
    require_resolved_threads,
)
from script.ci.proof_git import fetch_pr_history, merged_tree

REQUIRED_CI_CHECK = "Quality and integration (AMD64)"
MERGE_CLEARANCE = "OEP merge clearance"
CLEARANCE_PULL_PAGE_SIZE = 30
CLEARANCE_PULL_PAGE_LIMIT = 10


@dataclass(frozen=True)
class ReviewRequest:
    """Frozen upstream PR revisions for one read-only review-state snapshot."""

    repository: str
    number: int
    head: str
    base: str


def check(request, client, *, granting_exception=False):
    """Recheck a frozen open PR without changing readiness, reviews, comments or CI.

    The formal-review reader checks live head/base on every page. Repeat it after
    the other evidence reads so a new formal objection or revision fails closed.
    Merge callers must still verify candidate proof and recheck immediately
    before the guarded merge. No GitHub API offers an atomic review/base lock.
    """
    repository, number = request.repository, request.number
    if type(number) is not int or number <= 0:
        raise VerificationError("Invalid PR number")
    head, base = sha(request.head), sha(request.base)
    formal_reviews = FormalReviewRequest(repository, number, head, base, client)
    require_clear_formal_reviews(formal_reviews)
    current = client.get(f"repos/{repository}/pulls/{number}")
    _require_open_main_revision(current, repository, head, base)
    comparison = require_included_base(repository, head, base, client)
    checks = current_checks(repository, head, client)
    require_prerequisites(checks)
    if granting_exception:
        changed_files(repository, number, current, client)
    accepted_scan = None
    if current.get("user", {}).get("login") != "dependabot[bot]":
        if not granting_exception:
            require_review_evidence(checks, ReviewTarget(repository, number, head, base, client))
        accepted_scan = require_repowise_disposition(
            DispositionRequest(
                checks,
                review_comments(repository, number, client),
                current,
                comparison,
                repository,
                client,
            )
        )
    require_resolved_threads(repository, number, client)
    require_clear_formal_reviews(formal_reviews)
    require_unchanged_repowise_scan(
        ScanUnchangedRequest(repository, head, base, client, accepted_scan)
    )


def _require_open_main_revision(current, repository, head, base):
    """Bind the read-only snapshot to an open upstream PR with exact revisions."""
    if (
        current.get("state") != "open"
        or current.get("head", {}).get("sha") != head
        or current.get("base", {}).get("sha") != base
        or current.get("base", {}).get("ref") != "main"
        or current.get("base", {}).get("repo", {}).get("full_name") != repository
    ):
        raise VerificationError("Review-state check requires the frozen open PR against main")


def _require_owner_exception_dispatch(event):
    """Require the repository owner and original trusted-main workflow attempt."""
    expected_environment = {
        "GITHUB_ACTOR_ID": str(OWNER_REVIEW_ACCOUNT_ID),
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_WORKFLOW_REF": f"{OWNER_REVIEW_REPOSITORY}/{OWNER_REVIEW_WORKFLOW}@refs/heads/main",
    }
    if (
        any(environ.get(name) != value for name, value in expected_environment.items())
        or event["sender"]["id"] != OWNER_REVIEW_ACCOUNT_ID
        or event["repository"]["id"] != OWNER_REVIEW_REPOSITORY_ID
    ):
        raise VerificationError("Only the repository owner can dispatch a review exception")


def _require_exception_reason(reason):
    """Require a single-line exception reason of at most 500 characters."""
    if (
        not isinstance(reason, str)
        or not 1 <= len(reason.strip()) <= 500
        or reason.splitlines() != [reason]
    ):
        raise VerificationError("Provide a one-line reason of at most 500 characters")


def _require_exception_target(inputs, number, base):
    """Require the exception dispatch to name the PR on the exact current main revision."""
    if inputs["pull_request"] != str(number) or environ["GITHUB_SHA"] != base:
        raise VerificationError(
            "Dispatch the exception on the exact current main revision and PR number"
        )


def _owner_exception_reason(event, number, base):
    """Authorize only the configured owner, on the original trusted-main dispatch attempt."""
    inputs = event["inputs"]
    reason = inputs.get("owner_review_exception_reason", "")
    if not reason:
        return ""
    _require_owner_exception_dispatch(event)
    _require_exception_reason(reason)
    _require_exception_target(inputs, number, base)
    return reason.strip()


def _record_owner_ci_exception(client, request, reason):
    """Record the required quality check on the exact PR head for an owner exception."""
    title = f"Owner CI exception for PR {request.number}"
    summary = (
        f"Candidate CI was skipped by the repository owner for head `{request.head}` "
        f"against base `{request.base}`.\n\nReason: {escape(reason)}"
    )
    payload = {
        "name": REQUIRED_CI_CHECK,
        "head_sha": request.head,
        "external_id": f"owner-ci-exception:{request.number}:{request.head}:{request.base}",
        "status": "completed",
        "conclusion": "success",
        "output": {"title": title, "summary": summary},
    }
    client.create_check_run(request.repository, payload)


def _write_summary(number, head, base, reason):
    """Audit the reason in Actions without publishing an approval or changing PR state."""
    header = f"PR: {number}\n\nHead: `{head}`\n\nBase: `{base}`\n\n"
    lines = (
        "No outstanding formal change requests or unresolved threads were found. "
        "Current-head prerequisites and applicable RepoWise disposition passed. "
        "The operator must still evaluate every finding, including outside-diff findings. "
        "No review was dismissed and no approval was created. "
        "Recheck immediately before Ready and before merge. "
    )
    if reason:
        contents = (
            f"## Owner review exception\n\n{header}Owner account ID: `{OWNER_REVIEW_ACCOUNT_ID}`\n\n"
            f"Reason: <code>{escape(reason)}</code>\n\n{lines}"
            f"The workflow will record the required `{REQUIRED_CI_CHECK}` check on this exact "
            "PR head before it finishes. Candidate CI was skipped. Review the findings and merge "
            "manually with the exact expected head and base.\n"
        )
    else:
        contents = (
            f"## Review-state snapshot\n\n{header}{lines}"
            "Current-head provider completion or an owner review exception was verified when applicable. "
            "This snapshot is not candidate or merge evidence.\n"
        )
    Path(environ["GITHUB_STEP_SUMMARY"]).write_text(contents, encoding="utf-8")


def _read_dispatch():
    """Read and require an upstream trusted-main workflow dispatch event."""
    event = json.loads(Path(environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    repository = environ["GITHUB_REPOSITORY"]
    if (
        environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
        or environ.get("GITHUB_REF") != "refs/heads/main"
        or repository != OWNER_REVIEW_REPOSITORY
        or event["repository"]["full_name"] != repository
        or event["repository"]["default_branch"] != "main"
    ):
        raise VerificationError("Review-state checks require an upstream trusted-main dispatch")
    return event, repository


def _dispatch_request(inputs):
    """Validate the dispatched PR number and expected head and base revisions."""
    number = int(inputs["pull_request"])
    return number, sha(inputs["expected_head"]), sha(inputs["expected_base"])


def _require_current_main(client, request):
    """Reject clearance if the dispatch or live main has moved off the frozen base."""
    ref = client.get(f"repos/{request.repository}/git/ref/heads/main")
    if environ["GITHUB_SHA"] != request.base or ref.get("object", {}).get("sha") != request.base:
        raise VerificationError("Merge clearance requires the exact current main revision")


def _clearance_status(client, request, state, description):
    """Publish one non-skippable status context on the exact PR head."""
    client.create_commit_status(
        request.repository,
        request.head,
        {
            "context": MERGE_CLEARANCE,
            "state": state,
            "description": description,
            "target_url": f"https://github.com/{request.repository}/actions/runs/"
            f"{int(environ['GITHUB_RUN_ID'])}",
        },
    )


def _require_ready_revision(client, request):
    """Confirm the frozen pull request still targets main and remains Ready."""
    path = f"repos/{request.repository}/pulls/{request.number}"
    current = client.get(path)
    _require_open_main_revision(current, request.repository, request.head, request.base)
    if current.get("draft") is not False:
        raise VerificationError("Merge clearance requires the exact PR to be Ready")


def _require_unique_clearance_head(client, request):
    """Refuse a commit-scoped status shared by more than one open PR into main."""
    matching = []
    for page in range(1, CLEARANCE_PULL_PAGE_LIMIT + 1):
        pulls = client.get_list(
            f"repos/{request.repository}/pulls?state=open&base=main"
            f"&per_page={CLEARANCE_PULL_PAGE_SIZE}&page={page}"
        )
        matching.extend(pull["number"] for pull in pulls if pull["head"]["sha"] == request.head)
        if len(pulls) < CLEARANCE_PULL_PAGE_SIZE:
            if matching != [request.number]:
                raise VerificationError(
                    "Merge clearance requires a head unique to the requested PR"
                )
            return
    raise VerificationError("Open pull request evidence exceeds the clearance limit")


def _verify_candidate_execution(client, request):
    """Read immutable Git objects and compute required jobs using trusted main code."""
    run, steps, jobs = require_completed_pr_candidate(client, request)
    fetch_pr_history(request.repository, request.number, environ["GITHUB_TOKEN"])
    tree = merged_tree(request.base, request.head, ".")
    profile = select_profile(request.base, request.head)
    names = frozenset(row["name"] for row in machine_matrix(profile))
    require_candidate_suite_results(
        request, steps, jobs, CandidateSuitePolicy(profile, tree, names)
    )
    return run


def publish_clearance(client, request, reason):
    """Keep the PR blocked while verifying live review state and successful candidate CI."""
    workflow_ref = f"{request.repository}/{OWNER_REVIEW_WORKFLOW}@refs/heads/main"
    if environ.get("GITHUB_WORKFLOW_REF") != workflow_ref:
        raise VerificationError("Merge clearance requires the trusted-main review-state workflow")
    _require_current_main(client, request)
    _require_ready_revision(client, request)
    _require_unique_clearance_head(client, request)
    _clearance_status(client, request, "pending", "Verifying the frozen PR revision")
    run = None if reason else _verify_candidate_execution(client, request)
    check(request, client, granting_exception=bool(reason))
    _require_current_main(client, request)
    _require_ready_revision(client, request)
    _require_unique_clearance_head(client, request)
    _write_summary(request.number, request.head, request.base, reason)
    if reason:
        _record_owner_ci_exception(client, request, reason)
    else:
        require_current_pr_candidate(client, request, run)
    description = (
        "Audited owner exception" if reason else "Current review and exact candidate passed"
    )
    _clearance_status(client, request, "success", description)


def main():
    """Accept an explicit trusted-main snapshot, clearance or owner exception dispatch."""
    try:
        event, repository = _read_dispatch()
        sha(environ["GITHUB_SHA"])
        inputs = event["inputs"]
        number, head, base = _dispatch_request(inputs)
        reason = _owner_exception_reason(event, number, base)
        client = GitHub(environ["GITHUB_TOKEN"])
        request = ReviewRequest(repository, number, head, base)
        if inputs.get("publish_merge_clearance") == "true":
            publish_clearance(client, request, reason)
        elif reason:
            check(request, client, granting_exception=True)
            _write_summary(number, head, base, reason)
            _record_owner_ci_exception(client, request, reason)
        else:
            check(request, client)
            _write_summary(number, head, base, reason)
    except VerificationError as error:
        print(f"Review-state check failed: {error}. No review or PR state was changed.")
        return 1
    except (KeyError, TypeError, ValueError, OSError, SubprocessError):
        print("Review-state evidence unavailable or invalid. No review or PR state was changed.")
        return 1
    print("Review-state snapshot passed. No review or PR state was changed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
