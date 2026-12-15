"""Keep changed PRs in Draft and verify resolved discussions before candidate admission."""

import json
import re
from dataclasses import dataclass
from datetime import datetime
from os import environ
from pathlib import Path

from script.ci.check_commit_signatures import GitHub, VerificationError, identity

MAX_THREAD_PAGES = 10
FORMAL_REVIEW_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      state headRefOid baseRefOid reviewDecision
      latestOpinionatedReviews(first: 100, after: $cursor, writersOnly: false) {
        totalCount
        nodes { id state submittedAt commit { oid } author { __typename login ... on Node { id } } }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""
THREAD_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $cursor) {
        nodes { id isResolved }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""
DRAFT_MUTATION = """
mutation($id: ID!) {
  convertPullRequestToDraft(input: {pullRequestId: $id}) {
    pullRequest { id isDraft headRefOid }
  }
}
"""


def _formal_review_page(response, head, base):
    """Require the frozen open revision and return its opinionated review page."""
    if response.get("errors"):
        raise VerificationError("Formal review evidence unavailable")
    current = response["data"]["repository"]["pullRequest"]
    if current["state"] != "OPEN" or current["headRefOid"] != head or current["baseRefOid"] != base:
        raise VerificationError("PR changed during formal review verification")
    decision = current["reviewDecision"]
    if decision not in {None, "APPROVED", "REVIEW_REQUIRED", "CHANGES_REQUESTED"}:
        raise VerificationError("Invalid formal review decision")
    connection = current["latestOpinionatedReviews"]
    rows, page, total = (
        connection["nodes"],
        connection["pageInfo"],
        connection["totalCount"],
    )
    return decision, rows, page, total


def _require_formal_actor(review, reviewers):
    """Require one unambiguous GitHub User or Bot per opinionated review."""
    author = review.get("author")
    if (
        not isinstance(author, dict)
        or author.get("__typename") not in {"User", "Bot"}
        or not isinstance(author.get("id"), str)
        or not author["id"]
        or author["id"] in reviewers
        or not isinstance(author.get("login"), str)
        or not author["login"]
    ):
        raise VerificationError("Missing or ambiguous formal reviewer identity")
    reviewers.add(author["id"])


def _formal_review_id(review, seen):
    """Require a known review state and a unique stable review ID."""
    if not isinstance(review, dict):
        raise VerificationError("Invalid or duplicate formal review evidence")
    review_id = review.get("id")
    if not isinstance(review_id, str) or not review_id or review_id in seen:
        raise VerificationError("Invalid or duplicate formal review evidence")
    if review.get("state") not in {
        "PENDING",
        "COMMENTED",
        "APPROVED",
        "CHANGES_REQUESTED",
        "DISMISSED",
    }:
        raise VerificationError("Invalid or duplicate formal review evidence")
    return review_id


def _predates_reassessment(review, head, cutoff):
    """Prove a change request belongs to a different revision and predates the new review."""
    commit = review.get("commit")
    oid = commit.get("oid") if isinstance(commit, dict) else None
    if cutoff is None or oid == head or not isinstance(oid, str):
        return False
    try:
        submitted_at = datetime.fromisoformat(review["submittedAt"])
        return re.fullmatch(r"[a-f0-9]{40}", oid) is not None and submitted_at < cutoff
    except (KeyError, TypeError, ValueError):
        return False


class _FormalReviewHistory:
    """Track the frozen count, identities and pagination across formal review pages."""

    def __init__(self, reassessment_before):
        """Start with no accepted review evidence."""
        self.reviews = set()
        self.reviewers = set()
        self.cursors = set()
        self.total = None
        self.reassessment_before = reassessment_before
        self.historical_objection = False

    def _accept_reviewers(self, rows, head):
        """Record distinct review and actor identities across pages.

        Accept a change request during reassessment only when its reviewed
        revision and submission time establish that it is historical.
        """
        if not isinstance(rows, list) or len(rows) > 100:
            raise VerificationError("Invalid formal review evidence")
        for review in rows:
            self.reviews.add(_formal_review_id(review, self.reviews))
            _require_formal_actor(review, self.reviewers)
            if review["state"] != "CHANGES_REQUESTED":
                continue
            if not _predates_reassessment(review, head, self.reassessment_before):
                raise VerificationError(
                    "Outstanding CHANGES_REQUESTED review. "
                    "Keep Draft and follow the individual review-disposition procedure"
                )
            self.historical_objection = True

    def _accept_count(self, total):
        if type(total) is not int or total < 0:
            raise VerificationError("Formal review count changed or is invalid")
        if self.total is not None and total != self.total:
            raise VerificationError("Formal review count changed or is invalid")
        self.total = total

    def _require_remaining_reviews(self, has_next_page, rows):
        if has_next_page is not True or not rows or len(self.reviews) >= self.total:
            raise VerificationError("Incomplete formal review history")

    def _next_cursor(self, page, rows):
        if page["hasNextPage"] is False:
            if len(self.reviews) != self.total:
                raise VerificationError("Incomplete formal review history")
            return None
        cursor = page["endCursor"]
        self._require_remaining_reviews(page["hasNextPage"], rows)
        if not isinstance(cursor, str) or not cursor or cursor in self.cursors:
            raise VerificationError("Incomplete formal review history")
        self.cursors.add(cursor)
        return cursor

    def accept_page(self, response, head, base):
        decision, rows, page, total = _formal_review_page(response, head, base)
        self._accept_count(total)
        self._accept_reviewers(rows, head)
        next_cursor = self._next_cursor(page, rows)
        if decision == "CHANGES_REQUESTED" and not self.historical_objection:
            if self.reassessment_before is not None and next_cursor is not None:
                return next_cursor
            raise VerificationError("GitHub still reports CHANGES_REQUESTED")
        return next_cursor


@dataclass(frozen=True)
class FormalReviewRequest:
    """Frozen PR revision and client used for one formal review clearance check."""

    repository: str
    number: int
    head: str
    base: str
    client: object
    reassessment_before: object = None


def require_clear_formal_reviews(request):
    """Reject effective formal objections, independent of thread and provider completion.

    Paginate GitHub's own latest opinionated review per actor on the frozen open
    revision, including non-writers. A later APPROVED can supersede that actor's
    change request. COMMENTED, resolved threads and successful checks cannot.
    Missing or duplicate actor identities fail closed. No review is mutated.
    Initial Greptile reassessment can supply a cutoff for proven earlier revisions.
    Ready and merge always use the default and reject every effective objection.
    """
    owner, name = request.repository.split("/")
    cursor = None
    history = _FormalReviewHistory(request.reassessment_before)
    for _ in range(MAX_THREAD_PAGES):
        response = request.client.post(
            "graphql",
            {
                "query": FORMAL_REVIEW_QUERY,
                "variables": {
                    "owner": owner,
                    "name": name,
                    "number": request.number,
                    "cursor": cursor,
                },
            },
        )
        try:
            cursor = history.accept_page(response, request.head, request.base)
            if cursor is None:
                return
        except (KeyError, TypeError) as error:
            raise VerificationError("Invalid formal review evidence") from error
    raise VerificationError("Formal reviews exceed the page limit")


def _valid_resolved_thread(row, seen):
    """Identify a resolved thread not repeated from an earlier page."""
    if not isinstance(row, dict) or row.get("isResolved") is not True:
        return False
    thread_id = row.get("id")
    return isinstance(thread_id, str) and thread_id not in seen


def _resolved_thread_page(response, seen):
    """Validate the resolved thread identities and retain them across pages."""
    if response.get("errors"):
        raise VerificationError("Review threads unavailable")
    connection = response["data"]["repository"]["pullRequest"]["reviewThreads"]
    rows = connection["nodes"]
    page = connection["pageInfo"]
    if not isinstance(rows, list) or not all(_valid_resolved_thread(row, seen) for row in rows):
        raise VerificationError("Open or invalid review threads remain")
    identifiers = {row["id"] for row in rows}
    if len(identifiers) != len(rows):
        raise VerificationError("Duplicate review thread evidence")
    seen.update(identifiers)
    return rows, page


def _review_thread_cursor(page, rows, cursor):
    """Accept only completion or an advancing cursor with evidence on this page."""
    if page["hasNextPage"] is False:
        return None
    if page["hasNextPage"] is not True or not rows:
        raise VerificationError("Incomplete review thread evidence")
    next_cursor = page["endCursor"]
    if not isinstance(next_cursor, str) or not next_cursor or next_cursor == cursor:
        raise VerificationError("Incomplete review thread evidence")
    return next_cursor


def require_resolved_threads(repository, number, client):
    """Reject unresolved discussions, including outdated ones, without interpreting comment text.

    Ready for review is the operator's attestation that all findings, including
    outside-diff findings without a GitHub resolution flag, were evaluated.
    Resolved discussions prove acknowledgement, not semantic correctness.
    """
    owner, name = repository.split("/")
    cursor = None
    seen = set()
    for _ in range(MAX_THREAD_PAGES):
        response = client.post(
            "graphql",
            {
                "query": THREAD_QUERY,
                "variables": {
                    "owner": owner,
                    "name": name,
                    "number": number,
                    "cursor": cursor,
                },
            },
        )
        try:
            rows, page = _resolved_thread_page(response, seen)
            cursor = _review_thread_cursor(page, rows, cursor)
            if cursor is None:
                return
        except (KeyError, TypeError) as error:
            raise VerificationError("Invalid review thread evidence") from error
    raise VerificationError("Review threads exceed the page limit")


def _changes_readiness(event):
    """Treat lifecycle events and base changes as invalidating previous readiness."""
    action = event.get("action")
    if action not in {"opened", "synchronize", "reopened", "edited"}:
        return False
    return action != "edited" or bool(event.get("changes", {}).get("base", {}).get("ref"))


def _matching_readiness_pr(current, base, head):
    """Reject malformed metadata while ignoring closed PRs and superseded events."""
    if current.get("state") not in {"open", "closed"} or not all(
        isinstance(current.get(side), dict) for side in ("base", "head")
    ):
        raise VerificationError("Invalid PR readiness metadata")
    return (
        current.get("state") == "open"
        and current.get("head", {}).get("sha") == head
        and current.get("base", {}).get("sha") == base
    )


def _readiness_node_id(current):
    """Require confirmed Draft metadata and the GraphQL mutation identity."""
    node_id = current.get("node_id")
    if type(current.get("draft")) is not bool or not isinstance(node_id, str) or not node_id:
        raise VerificationError("Invalid PR readiness metadata")
    return node_id


def _convert_to_draft(client, node_id):
    """Only report the Draft transition after GitHub confirms the requested identity."""
    response = client.post("graphql", {"query": DRAFT_MUTATION, "variables": {"id": node_id}})
    try:
        result = response["data"]["convertPullRequestToDraft"]["pullRequest"]
        if response.get("errors") or not isinstance(result, dict):
            raise VerificationError("Draft transition was not confirmed")
        if result.get("id") != node_id or result.get("isDraft") is not True:
            raise VerificationError("Draft transition was not confirmed")
    except (KeyError, TypeError) as error:
        raise VerificationError("Draft transition unavailable") from error


def reset_changed_pr(event, repository, client):
    """Return a new/revised open PR to Draft using only trusted metadata and exact event identities."""
    number, base, head = identity(event, repository)
    if not _changes_readiness(event):
        return False
    current = client.get(f"repos/{repository}/pulls/{number}")
    if not _matching_readiness_pr(current, base, head):
        return False
    node_id = _readiness_node_id(current)
    # The existing dependency-review exception has no automated Draft review phase.
    if current.get("user", {}).get("login") == "dependabot[bot]":
        print(
            f"PR {number} retains its Dependabot readiness state. Assess compatibility and "
            "regression coverage, then explicitly request candidate CI with ci: run."
        )
        return False
    if current["draft"]:
        return False
    _convert_to_draft(client, node_id)
    print(
        f"PR {number} returned to Draft. Finish current-head review before choosing Ready for review."
    )
    return True


def main():
    """Execute only immutable base code from the trusted PR metadata workflow."""
    try:
        if environ.get("GITHUB_EVENT_NAME") != "pull_request_target":
            raise VerificationError("Readiness updates require trusted pull_request_target code")
        event = json.loads(Path(environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        reset_changed_pr(event, environ["GITHUB_REPOSITORY"], GitHub(environ["GITHUB_TOKEN"]))
    except VerificationError as error:
        print(f"PR readiness failed: {error}. No candidate was admitted by this workflow.")
        return 1
    except (KeyError, TypeError, ValueError, OSError):
        print("PR readiness metadata unavailable. No candidate was admitted by this workflow.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
