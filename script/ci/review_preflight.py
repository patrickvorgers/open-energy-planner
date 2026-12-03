"""Check a frozen Draft before a person requests one CodeRabbit review. Never post or spend credits."""

import json
import re
from os import environ
from pathlib import Path

from script.ci.check_ci_candidate import (
    CODERABBIT_APP_ID,
    CODEX_APP_ID,
    GREPTILE_APP_ID,
    changed_files,
    codex_review_state,
    current_checks,
    greptile_review_summary,
    latest_check,
    require_coderabbit_review,
    require_included_base,
    require_prerequisites,
    review_comments,
)
from script.ci.check_commit_signatures import GitHub, VerificationError, sha
from script.ci.pr_readiness import require_resolved_threads

MAX_PAGES = 10
GITHUB_ACTIONS_BOT_ID = 41898282
GITHUB_ACTIONS_BOT_LOGIN = "github-actions[bot]"


def _record_commit_page(rows, commits):
    """Retain the unique commits from one complete bounded GitHub page."""
    if not isinstance(rows, list) or not rows or len(rows) > 100:
        raise VerificationError("Incomplete PR commit evidence")
    for row in rows:
        commit = sha(row.get("sha") if isinstance(row, dict) else None)
        if commit in commits:
            raise VerificationError("Duplicate PR commit evidence")
        commits.add(commit)


def require_pr_history(repository, number, current, client):
    """Require complete bounded PR history containing the frozen head."""
    expected = current.get("commits")
    if type(expected) is not int or not 1 <= expected <= 250:
        raise VerificationError("A complete PR history of at most 250 commits is required")
    commits = set()
    for page in range(1, 4):
        rows = client.get_list(
            f"repos/{repository}/pulls/{number}/commits?per_page=100&page={page}"
        )
        _record_commit_page(rows, commits)
        if len(commits) == expected:
            if current["head"]["sha"] not in commits:
                raise VerificationError("Frozen head is not in this PR history")
            return
        if len(commits) > expected or len(rows) < 100:
            raise VerificationError("PR commit count does not match its history")
    raise VerificationError("PR commit evidence exceeds the page limit")


def _same_head_review_request(row, head):
    """Recognize a linked request from a repository participant or the trusted controller."""
    user = row.get("user")
    trusted = isinstance(user, dict) and (
        (
            user.get("type") == "User"
            and row.get("author_association") in {"OWNER", "MEMBER", "COLLABORATOR"}
        )
        or (
            user.get("type") == "Bot"
            and user.get("login") == GITHUB_ACTIONS_BOT_LOGIN
            and user.get("id") == GITHUB_ACTIONS_BOT_ID
        )
    )
    lines = [line.strip() for line in row["body"].splitlines()]
    return trusted and any(
        f"<!-- oep-{provider}-head:{head} -->" in lines
        and any(line.lower() in commands for line in lines)
        for provider, commands in (
            ("coderabbit", {"@coderabbitai review"}),
            ("kody", {"@kody start-review", "@kody review --force"}),
            ("greptile", {"@greptileai review this draft"}),
            ("codex", {"@codex review"}),
        )
    )


def _record_request_row(row, seen):
    """Reject duplicate or incomplete metadata before using a request marker."""
    if not isinstance(row, dict) or type(row.get("id")) is not int:
        raise VerificationError("Incomplete or duplicate review-request history")
    if row["id"] in seen or not isinstance(row.get("body"), str):
        raise VerificationError("Incomplete or duplicate review-request history")
    seen.add(row["id"])


def require_no_request(repository, number, head, client):
    """Reject an existing same-head reviewer command from a participant or the trusted controller."""
    seen = set()
    for page in range(1, MAX_PAGES + 1):
        rows = client.get_list(
            f"repos/{repository}/issues/{number}/comments?per_page=100&page={page}"
        )
        if not isinstance(rows, list) or len(rows) > 100:
            raise VerificationError("Invalid review-request history")
        for row in rows:
            _record_request_row(row, seen)
            if _same_head_review_request(row, head):
                raise VerificationError("A reviewer request already exists for this head")
        if len(rows) < 100:
            return
    raise VerificationError("Review-request history exceeds the page limit")


def _is_open_draft(current):
    """Require metadata for an open Draft and the identities used to validate its revisions."""
    return (
        current.get("state") == "open"
        and current.get("draft") is True
        and all(isinstance(current.get(side), dict) for side in ("head", "base", "user"))
        and all(isinstance(current[side].get("repo"), dict) for side in ("head", "base"))
    )


def _matches_selected_revision(current, repository, head, base):
    """Bind the observed Draft to the selected head and main of the requested repository."""
    return (
        current.get("head", {}).get("sha") == head
        and current.get("base", {}).get("sha") == base
        and isinstance(current["head"]["repo"].get("full_name"), str)
        and re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", current["head"]["repo"]["full_name"])
        and current.get("base", {}).get("repo", {}).get("full_name") == repository
        and current.get("base", {}).get("ref") == "main"
        and current.get("user", {}).get("login") != "dependabot[bot]"
    )


class _FrozenDraft:
    """Bind all preflight reads to one selected GitHub repository and revision pair."""

    def __init__(self, repository, number, head, base):
        """Store the exact target selected before any evidence reads."""
        self.repository = repository
        self.number = number
        self.head = head
        self.base = base

    def current(self, client):
        """Read the selected Draft and recheck the actual main tip."""
        current = client.get(f"repos/{self.repository}/pulls/{self.number}")
        if not _is_open_draft(current) or not _matches_selected_revision(
            current, self.repository, self.head, self.base
        ):
            raise VerificationError(
                "Review preflight requires the selected open Draft against main"
            )
        main_object = client.get(f"repos/{self.repository}/git/ref/heads/main").get("object")
        if not isinstance(main_object, dict) or main_object.get("sha") != self.base:
            raise VerificationError(
                "Selected base is not the live main tip. Update the PR and retest"
            )
        return current


def _require_no_provider_review(target, checks, client):
    """Require existing checks and comments to show no active or completed provider review."""
    if any(row.get("app", {}).get("id") in {GREPTILE_APP_ID, CODEX_APP_ID} for row in checks):
        raise VerificationError(
            "Another reviewer already has evidence for this head. Inspect it first"
        )
    comments = review_comments(target.repository, target.number, client)
    if codex_review_state(comments, target.head) or greptile_review_summary(
        comments, target.repository, target.head
    ):
        raise VerificationError(
            "Another reviewer already has publication evidence for this head. Inspect it first"
        )
    review = latest_check(checks, "CodeRabbit", CODERABBIT_APP_ID)
    if not review:
        return
    if review.get("status") != "completed":
        raise VerificationError("CodeRabbit is already reviewing this head")
    try:
        require_coderabbit_review(checks)
    except VerificationError:
        # A completed check without actual review evidence leaves manual preflight available.
        return
    raise VerificationError("CodeRabbit already completed an actual review of this head")


def _valid_repository(repository):
    """Check repository path syntax without allowing a URL or extra path component."""
    return isinstance(repository, str) and re.fullmatch(
        r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", repository
    )


def _require_unchanged_counts(final, current, file_count):
    """Refuse an inventory change during reads of the frozen Draft."""
    counts = final.get("changed_files"), final.get("commits")
    if any(type(value) is not int for value in counts):
        raise VerificationError("PR changed during review preflight")
    if counts != (file_count, current.get("commits")):
        raise VerificationError("PR changed during review preflight")


def preflight(repository, number, head, base, client):
    """Require current prerequisites and identity before emitting a manual command, without API writes."""
    if not _valid_repository(repository) or type(number) is not int or number <= 0:
        raise VerificationError("Invalid review request identity")
    head, base = sha(head), sha(base)
    target = _FrozenDraft(repository, number, head, base)
    current = target.current(client)
    require_included_base(repository, head, base, client)
    file_count = changed_files(repository, number, current, client)
    require_pr_history(repository, number, current, client)
    checks = current_checks(repository, head, client)
    require_prerequisites(checks)
    _require_no_provider_review(target, checks, client)
    require_resolved_threads(repository, number, client)
    require_no_request(repository, number, head, client)
    _require_unchanged_counts(target.current(client), current, file_count)
    return (
        f"## Manual CodeRabbit review preflight\n\nPR: {number}\n\n"
        f"Head: `{head}`\n\nBase: `{base}`\n\n"
        f"Changed files: {file_count}\n\n"
        "The operator attests that existing findings are dispositioned. "
        "This is not machine proof of their correctness. CodeRabbit provides the independent review. "
        "No review has been requested.\n\n"
        "Keep the head frozen, coordinate the shared queue and verify actual provider availability. "
        "Recheck this head immediately before posting the following comment manually:\n\n"
        f"```text\n@coderabbitai review\n<!-- oep-coderabbit-head:{head} -->\n```\n\n"
        "A successful preflight does not reserve quota or prevent another person from posting. "
        "Never retry automatically. A rate-limited request needs deliberate operator handling.\n"
    )


def _require_trusted_dispatch(event, repository):
    """Require a trusted main workflow identity before reading dispatch inputs."""
    if not isinstance(event, dict) or not isinstance(event.get("repository"), dict):
        raise VerificationError("Invalid workflow event")
    context = (
        environ.get("GITHUB_EVENT_NAME"),
        environ.get("GITHUB_REF"),
        event["repository"].get("default_branch"),
        event["repository"].get("full_name"),
    )
    if context != ("workflow_dispatch", "refs/heads/main", "main", repository):
        raise VerificationError("Review preflight requires a trusted main workflow dispatch")
    if not _valid_repository(repository):
        raise VerificationError("Review preflight requires a trusted main workflow dispatch")
    sha(environ["GITHUB_SHA"])
    inputs = event["inputs"]
    if not isinstance(inputs, dict):
        raise VerificationError("Invalid workflow inputs")


def _attested_review_request(inputs):
    """Return the frozen request only after the operator attests finding disposition."""
    if (
        inputs.get("findings_dispositioned") is not True
        and inputs.get("findings_dispositioned") != "true"
    ):
        raise VerificationError("Existing finding disposition must be attested")
    number = inputs["pull_request"]
    if not isinstance(number, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", number):
        raise VerificationError("Invalid pull request number")
    return int(number), sha(inputs["expected_head"]), sha(inputs["expected_base"])


def main():
    """Accept only a trusted-main dispatch with an affirmative finding-disposition attestation."""
    try:
        event = json.loads(Path(environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        repository = environ["GITHUB_REPOSITORY"]
        _require_trusted_dispatch(event, repository)
        number, head, base = _attested_review_request(event["inputs"])
        summary = preflight(repository, number, head, base, GitHub(environ["GITHUB_TOKEN"]))
        Path(environ["GITHUB_STEP_SUMMARY"]).write_text(summary, encoding="utf-8")
    except VerificationError as error:
        print(f"Review preflight failed: {error}. No review was requested.")
        return 1
    except (KeyError, TypeError, ValueError, OSError):
        print(
            "Review preflight failed. No review was requested. Check current identities and evidence."
        )
        return 1
    print(
        "Review preflight passed. No review was requested. Follow the manual command in the summary."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
