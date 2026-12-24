"""Prove that resolved findings and green providers cannot erase formal review objections."""

import json
from copy import deepcopy
from pathlib import Path

import pytest

from script.ci import review_state
from script.ci.check_ci_candidate import check as admit_candidate
from script.ci.check_commit_signatures import VerificationError
from script.ci.pr_readiness import FormalReviewRequest, require_clear_formal_reviews
from tests.ci.test_ci_candidate import BASE, HEAD, REPOSITORY, Evidence
from tests.ci.test_ci_candidate import candidate as candidate_evidence


@pytest.fixture
def candidate():
    """Reuse the existing independent green candidate inputs without changing their assertions."""
    return candidate_evidence.__wrapped__()


def review_page(reviews=(), *, more=False, cursor=None, total=None):
    """Supply independent frozen GraphQL evidence with an explicit complete review count."""
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "state": "OPEN",
                    "headRefOid": HEAD,
                    "baseRefOid": BASE,
                    "reviewDecision": None,
                    "latestOpinionatedReviews": {
                        "totalCount": len(reviews) if total is None else total,
                        "nodes": [
                            {
                                **review,
                                "author": {
                                    "__typename": "Bot",
                                    "id": f"actor-{review['id']}",
                                    "login": "synthetic-reviewer",
                                    **review.get("author", {}),
                                },
                            }
                            for review in reviews
                        ],
                        "pageInfo": {"hasNextPage": more, "endCursor": cursor},
                    },
                }
            }
        }
    }


class FormalEvidence(Evidence):
    """Serve review pages alongside the existing candidate fixtures and reject all mutations."""

    def __init__(self, current=None, checks=(), pages=None):
        """Record read-only queries and allow sequential pages or later objections."""
        super().__init__(current or {}, checks)
        self.pages = [review_page()] if pages is None else pages
        self.queries = []

    def post(self, path, payload):
        """Accept only GraphQL queries, never review dismissal, approval or readiness mutations."""
        assert path == "graphql"
        assert payload["query"].lstrip().startswith("query(")
        self.queries.append(deepcopy(payload))
        if "reviewDecision" in payload["query"]:
            if len(self.pages) > 1:
                return deepcopy(self.pages.pop(0))
            return deepcopy(self.pages[0])
        return super().post(path, payload)


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "draft",
        "unavailable_main",
        "wrong_head",
        "shared_head",
        "late_shared_head",
        "candidate",
        "review",
        "advanced_base",
        "new_candidate",
        "summary",
        "owner_summary",
    ],
)
def test_merge_clearance_status_is_success_only_after_all_gates(monkeypatch, tmp_path, fault):
    """The trusted dispatch leaves a blocking status on incomplete or rejected evidence."""
    summary = _configure_formal_snapshot_event(monkeypatch, tmp_path, OWNER_REPOSITORY, None)
    event_path = tmp_path / "event.json"
    event = json.loads(event_path.read_text())
    event["inputs"]["publish_merge_clearance"] = "true"
    event_path.write_text(json.dumps(event))
    request = review_state.ReviewRequest(OWNER_REPOSITORY, 12, HEAD, BASE)
    monkeypatch.setenv("GITHUB_SHA", BASE)
    monkeypatch.setenv("GITHUB_RUN_ID", "56789")
    monkeypatch.setenv(
        "GITHUB_WORKFLOW_REF",
        f"{OWNER_REPOSITORY}/.github/workflows/review-state.yaml@refs/heads/main",
    )
    states = ["success"]
    order = []

    class ClearanceEvidence:
        """Return synthetic live head/base metadata and record only the exact status."""

        def get(self, path):
            """Expose main and the same open PR throughout the requested clearance."""
            if path == f"repos/{request.repository}/git/ref/heads/main":
                if fault == "unavailable_main":
                    raise VerificationError("Main is unavailable")
                base = "3" * 40 if fault == "advanced_base" and order else BASE
                return {"object": {"sha": base}}
            assert path == f"repos/{request.repository}/pulls/12"
            return {
                "state": "open",
                "draft": fault == "draft",
                "head": {"sha": "3" * 40 if fault == "wrong_head" else HEAD},
                "base": {"sha": BASE, "ref": "main", "repo": {"full_name": request.repository}},
            }

        def get_list(self, path):
            """Expose another PR only when the initial or final head check is ambiguous."""
            assert (
                path == f"repos/{request.repository}/pulls?state=open&base=main&per_page=30&page=1"
            )
            pulls = [{"number": request.number, "head": {"sha": HEAD}}]
            if fault == "shared_head" or (fault == "late_shared_head" and order):
                pulls.append({"number": 13, "head": {"sha": HEAD}})
            return pulls

        def create_commit_status(self, repository, head, payload):
            """Require the dedicated commit context and collect its state changes."""
            assert (repository, head, payload["context"]) == (
                request.repository,
                request.head,
                "OEP merge clearance",
            )
            states.append(payload["state"])

    def require_candidate(*args):
        """Let the production candidate verifier's failure stop publication."""
        order.append("candidate")
        if fault == "candidate":
            raise VerificationError("Candidate failed")
        return {"id": 80, "run_attempt": 1}

    def current_candidate(_client, _request, run):
        """A newer attempt can appear while review or live branch evidence is read."""
        assert run == {"id": 80, "run_attempt": 1}
        order.append("final candidate")
        if fault == "new_candidate":
            raise VerificationError("Candidate changed during review and audit")

    def require_review(*args, **kwargs):
        """Let the production review verifier's failure stop publication."""
        order.append("review")
        if fault == "review":
            raise VerificationError("No current review")

    monkeypatch.setattr(review_state, "_verify_candidate_execution", require_candidate)
    monkeypatch.setattr(review_state, "require_current_pr_candidate", current_candidate)
    if fault in {"summary", "owner_summary"}:
        monkeypatch.setattr(review_state, "_write_summary", unavailable_summary)
    if fault == "owner_summary":
        monkeypatch.setattr(review_state, "_owner_exception_reason", lambda *_args: "Owner reason")
    monkeypatch.setattr(review_state, "check", require_review)
    monkeypatch.setattr(review_state, "GitHub", lambda _token: ClearanceEvidence())
    assert review_state.main() == (1 if fault else 0)
    if fault:
        rejected_target = fault in {"draft", "unavailable_main", "wrong_head", "shared_head"}
        assert states == (["success"] if rejected_target else ["success", "pending"])
        assert summary.exists() is (fault == "new_candidate")
        if fault == "new_candidate":
            assert order == ["candidate", "review", "final candidate"]
        if fault == "owner_summary":
            assert order == ["review"]
    else:
        assert states == ["success", "pending", "success"]
        assert order == ["candidate", "review", "final candidate"]
        assert summary.exists()


def unavailable_summary(*args):
    """Fail before any merge-facing success can be published."""
    raise OSError("Summary unavailable")


@pytest.mark.parametrize("reviewer", ["kody-ai[bot]", "coderabbitai[bot]", "human-reviewer"])
@pytest.mark.parametrize("action", ["ready_for_review", "labeled"])
def test_formal_objection_blocks_green_candidate_despite_later_comment(candidate, reviewer, action):
    """A later clean comment and resolved threads cannot supersede a formal change request."""
    event, current, checks = candidate
    event["action"] = action
    reviews = [
        {"id": "PRR_17", "state": "CHANGES_REQUESTED", "author": {"login": reviewer}},
    ]
    response = review_page(reviews)
    response["data"]["repository"]["pullRequest"]["reviews"] = {
        "nodes": [*reviews, {"id": "PRR_18", "state": "COMMENTED", "author": {"login": reviewer}}]
    }
    client = FormalEvidence(current, checks, [response])
    with pytest.raises(VerificationError, match="CHANGES_REQUESTED review"):
        admit_candidate(event, REPOSITORY, client)


@pytest.mark.parametrize("later_state", ["APPROVED", "COMMENTED", "DISMISSED"])
@pytest.mark.parametrize("human_objection", [False, True])
def test_native_effective_reviews_preserve_approval_comment_and_independent_actor_semantics(
    candidate, later_state, human_objection
):
    """GitHub's effective opinion accepts later approval or dismissal but preserves comments and other objections."""
    event, current, checks = candidate
    original = {"id": "PRR_17", "state": "CHANGES_REQUESTED"}
    later = {"id": "PRR_18", "state": later_state}
    effective = original if later_state == "COMMENTED" else later
    response = review_page([effective])
    pull_request = response["data"]["repository"]["pullRequest"]
    pull_request["reviews"] = {"nodes": [original, later]}
    if human_objection:
        human_review = {
            "id": "PRR_19",
            "state": "CHANGES_REQUESTED",
            "author": {"id": "human-actor", "__typename": "User", "login": "human-reviewer"},
        }
        pull_request["latestOpinionatedReviews"]["nodes"].append(human_review)
        pull_request["latestOpinionatedReviews"]["totalCount"] += 1
    client = FormalEvidence(current, checks, [response])
    if later_state == "COMMENTED" or human_objection:
        with pytest.raises(VerificationError, match="CHANGES_REQUESTED"):
            admit_candidate(event, REPOSITORY, client)
    else:
        assert admit_candidate(event, REPOSITORY, client) == HEAD


def test_dependabot_exception_does_not_erase_formal_objections(candidate):
    """The provider exception cannot override a formal change request from any reviewer."""
    event, current, checks = candidate
    current["user"]["login"] = "dependabot[bot]"
    client = FormalEvidence(
        current,
        checks[:2] + checks[3:],
        [review_page([{"id": "PRR_17", "state": "CHANGES_REQUESTED"}])],
    )
    with pytest.raises(VerificationError, match="CHANGES_REQUESTED"):
        admit_candidate(event, REPOSITORY, client)


def test_individually_dismissed_history_is_read_only_and_repeatable(candidate):
    """An actual dismissal permits admission without creating an approval or another mutation."""
    event, current, checks = candidate
    client = FormalEvidence(
        current,
        checks,
        [
            review_page(
                [{"id": "PRR_17", "state": "DISMISSED"}, {"id": "PRR_18", "state": "COMMENTED"}]
            )
        ],
    )
    assert admit_candidate(event, REPOSITORY, client) == HEAD
    assert admit_candidate(event, REPOSITORY, client) == HEAD


def test_formal_objection_on_later_page_cannot_hide_behind_approval():
    """Read every page even when initial reviews are approved or dismissed."""
    client = FormalEvidence(
        pages=[
            review_page([{"id": "PRR_17", "state": "APPROVED"}], more=True, cursor="next", total=2),
            review_page([{"id": "PRR_18", "state": "CHANGES_REQUESTED"}], total=2),
        ]
    )
    with pytest.raises(VerificationError, match="CHANGES_REQUESTED review"):
        require_clear_formal_reviews(FormalReviewRequest(REPOSITORY, 12, HEAD, BASE, client))
    assert [query["variables"]["cursor"] for query in client.queries] == [None, "next"]


def test_complete_paginated_history_allows_resolved_formal_states():
    """A bounded complete review inventory accepts COMMENTED, DISMISSED, APPROVED and PENDING."""
    client = FormalEvidence(
        pages=[
            review_page(
                [{"id": "PRR_17", "state": "DISMISSED"}], more=True, cursor="next", total=4
            ),
            review_page(
                [
                    {"id": f"PRR_{index}", "state": state}
                    for index, state in [(18, "COMMENTED"), (19, "APPROVED"), (20, "PENDING")]
                ],
                total=4,
            ),
        ]
    )
    require_clear_formal_reviews(FormalReviewRequest(REPOSITORY, 12, HEAD, BASE, client))
    assert len(client.queries) == 2


@pytest.mark.parametrize(
    "fault",
    [
        "head",
        "base",
        "closed",
        "decision",
        "errors",
        "missing",
        "count",
        "rows",
        "duplicate",
        "id",
        "state",
        "cursor",
        "author",
        "actor-type",
        "actor-id",
    ],
)
def test_unavailable_or_ambiguous_formal_evidence_blocks(fault):
    """Identity drift, incomplete pages, malformed reviews and API errors never pass admission."""
    response = review_page([{"id": "PRR_17", "state": "COMMENTED"}])
    current = response["data"]["repository"]["pullRequest"]
    reviews = current["latestOpinionatedReviews"]
    if fault in {"head", "base"}:
        current[f"{fault}RefOid"] = "3" * 40
    elif fault == "closed":
        current["state"] = "CLOSED"
    elif fault == "decision":
        current["reviewDecision"] = "CHANGES_REQUESTED"
    elif fault == "errors":
        response["errors"] = [{"message": "private provider details"}]
    elif fault == "missing":
        del current["reviewDecision"]
    elif fault == "count":
        reviews["totalCount"] = 2
    elif fault == "rows":
        reviews["nodes"] = None
    elif fault == "duplicate":
        reviews["nodes"] *= 2
        reviews["totalCount"] = 2
    elif fault == "id":
        reviews["nodes"][0]["id"] = True
    elif fault == "state":
        reviews["nodes"][0]["state"] = "unknown"
    elif fault == "author":
        reviews["nodes"][0]["author"] = None
    elif fault == "actor-type":
        reviews["nodes"][0]["author"]["__typename"] = "Unknown"
    elif fault == "actor-id":
        reviews["nodes"][0]["author"]["id"] = ""
    else:
        reviews["pageInfo"] = {"hasNextPage": True, "endCursor": None}
        reviews["totalCount"] = 2
    with pytest.raises(VerificationError):
        require_clear_formal_reviews(
            FormalReviewRequest(REPOSITORY, 12, HEAD, BASE, FormalEvidence(pages=[response]))
        )


@pytest.mark.parametrize(
    "fault", ["head", "base", "count", "duplicate", "reviewer", "cycle", "limit"]
)
def test_formal_review_pagination_detects_races_and_nontermination(monkeypatch, fault):
    """A changed revision, changing history, duplicate review or looping cursor blocks safely."""
    first = review_page([{"id": "PRR_17", "state": "COMMENTED"}], more=True, cursor="next", total=3)
    second = review_page(
        [{"id": "PRR_18", "state": "COMMENTED"}], more=True, cursor="after", total=3
    )
    current = second["data"]["repository"]["pullRequest"]
    if fault in {"head", "base"}:
        current[f"{fault}RefOid"] = "3" * 40
    elif fault == "count":
        current["latestOpinionatedReviews"]["totalCount"] = 4
    elif fault == "duplicate":
        current["latestOpinionatedReviews"]["nodes"][0]["id"] = "PRR_17"
    elif fault == "reviewer":
        current["latestOpinionatedReviews"]["nodes"][0]["author"]["id"] = "actor-PRR_17"
    elif fault == "cycle":
        current["latestOpinionatedReviews"]["pageInfo"]["endCursor"] = "next"
    else:
        monkeypatch.setattr("script.ci.pr_readiness.MAX_THREAD_PAGES", 1)
    with pytest.raises(VerificationError):
        require_clear_formal_reviews(
            FormalReviewRequest(REPOSITORY, 12, HEAD, BASE, FormalEvidence(pages=[first, second]))
        )


@pytest.mark.parametrize(
    "fault", [None, "objection", "head", "base", "provider", "identity", "repowise"]
)
def test_pre_ready_and_premerge_snapshot_rechecks_live_objections(candidate, fault):
    """The operator's read-only gate checks genuine review coverage and notices a new objection or revision."""
    _, current, checks = candidate
    current["base"].update(ref="main", repo={"full_name": REPOSITORY})
    final = review_page()
    if fault in {"head", "base"}:
        final["data"]["repository"]["pullRequest"][f"{fault}RefOid"] = "3" * 40
    elif fault == "objection":
        final = review_page([{"id": "PRR_19", "state": "CHANGES_REQUESTED"}])
    elif fault == "provider":
        checks[2]["output"]["title"] = "Review skipped"
    elif fault == "identity":
        checks[2]["app"]["id"] = 123
    client = FormalEvidence(current, checks, [review_page(), final])
    if fault == "repowise":
        client.repowise.pop()
    if fault:
        with pytest.raises(VerificationError):
            review_state.check(review_state.ReviewRequest(REPOSITORY, 12, HEAD, BASE), client)
    else:
        review_state.check(review_state.ReviewRequest(REPOSITORY, 12, HEAD, BASE), client)
        assert sum("reviewDecision" in query["query"] for query in client.queries) == 2


def _configure_formal_snapshot_event(monkeypatch, tmp_path, repository, fault):
    """Publish the frozen trusted-main event or exactly one invalid authority input."""
    event = {
        "repository": {"full_name": repository, "default_branch": "main"},
        "inputs": {"pull_request": "12", "expected_head": HEAD, "expected_base": BASE},
    }
    if fault == "head":
        event["inputs"]["expected_head"] = "bad"
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps(event), encoding="utf-8")
    summary = tmp_path / "summary.md"
    for name, value in {
        "GITHUB_EVENT_PATH": str(event_path),
        "GITHUB_EVENT_NAME": "push" if fault == "event" else "workflow_dispatch",
        "GITHUB_REF": "refs/heads/untrusted" if fault == "ref" else "refs/heads/main",
        "GITHUB_SHA": "4" * 40,
        "GITHUB_REPOSITORY": "fork/planner" if fault == "repository" else repository,
        "GITHUB_TOKEN": "private-fixture-token",
        "GITHUB_STEP_SUMMARY": str(summary),
    }.items():
        monkeypatch.setenv(name, value)
    return summary


@pytest.mark.parametrize("fault", [None, "ref", "event", "repository", "head", "api"])
def test_trusted_dispatch_uses_read_only_snapshot_and_safe_failures(
    candidate, monkeypatch, tmp_path, capsys, fault
):
    """Only an upstream main dispatch can publish a summary and failures never expose provider details."""
    _, current, checks = candidate
    repository = "patrickvorgers/open-energy-planner"
    current["base"].update(ref="main", repo={"full_name": repository})
    client = FormalEvidence(current, checks)
    calls = []

    def check(request, selected_client):
        """Capture the dispatch boundary while simulating a safe transport failure."""
        calls.append(
            (request.repository, request.number, request.head, request.base, selected_client)
        )
        if fault == "api":
            raise VerificationError("Formal review evidence unavailable")

    summary = _configure_formal_snapshot_event(monkeypatch, tmp_path, repository, fault)
    monkeypatch.setattr(review_state, "GitHub", lambda token: client)
    monkeypatch.setattr(review_state, "check", check)
    assert review_state.main() == (1 if fault else 0)
    assert "private-fixture-token" not in capsys.readouterr().out
    assert summary.exists() is (fault is None)
    if fault is None:
        assert calls == [(repository, 12, HEAD, BASE, client)]
        assert "No review was dismissed" in summary.read_text()
    elif fault != "api":
        assert calls == []


def test_review_snapshot_workflow_never_executes_public_pr_code_or_mutates_reviews():
    """The explicit review snapshot pins trusted main, has read-only permissions and no secrets."""
    workflow = (
        Path(__file__).resolve().parents[2] / ".github/workflows/review-state.yaml"
    ).read_text()
    assert "workflow_dispatch:" in workflow
    assert "github.ref == 'refs/heads/main'" in workflow
    assert "ref: ${{ github.sha }}" in workflow
    assert "persist-credentials: false" in workflow
    assert "pull-requests: read" in workflow
    assert "checks: write" in workflow
    assert "secrets." not in workflow
    assert "head.sha" not in workflow


@pytest.mark.parametrize(
    "legacy_fields",
    [
        {},
        {"databaseId": None},
        {"databaseId": None, "fullDatabaseId": 9223372036854775807},
        {"databaseId": 2147483647},
        {"databaseId": 2147483648},
    ],
    ids=["omitted", "null", "64-bit", "32-bit-boundary", "above-32-bit"],
)
def test_nonnull_review_node_id_accepts_approval_without_legacy_database_identity(legacy_fields):
    """A valid effective approval uses its required node ID despite missing or 64-bit legacy metadata."""
    response = review_page()
    response["data"]["repository"]["pullRequest"]["latestOpinionatedReviews"].update(
        totalCount=1,
        nodes=[
            {
                "id": "PRR_effective_approval",
                "state": "APPROVED",
                "author": {"__typename": "User", "id": "actor-approval", "login": "reviewer"},
                **legacy_fields,
            }
        ],
    )
    client = FormalEvidence(pages=[response])
    assert (
        require_clear_formal_reviews(FormalReviewRequest(REPOSITORY, 12, HEAD, BASE, client))
        is None
    )
    assert [query["variables"] for query in client.queries] == [
        {"owner": "owner", "name": "planner", "number": 12, "cursor": None}
    ]


@pytest.mark.parametrize(
    "review_identity",
    [
        {},
        {"id": None},
        {"id": True},
        {"id": False},
        {"id": 17},
        {"id": 9223372036854775807},
        {"id": ""},
    ],
    ids=["missing", "null", "true", "false", "integer", "64-bit-integer", "empty"],
)
def test_missing_or_nonstring_review_node_id_blocks_even_with_valid_legacy_id(review_identity):
    """A legacy numeric ID cannot conceal an absent or malformed required review node identity."""
    response = review_page()
    response["data"]["repository"]["pullRequest"]["latestOpinionatedReviews"].update(
        totalCount=1,
        nodes=[
            {
                "databaseId": 23,
                "state": "APPROVED",
                "author": {"__typename": "User", "id": "actor-approval", "login": "reviewer"},
                **review_identity,
            }
        ],
    )
    with pytest.raises(VerificationError, match="formal review evidence"):
        require_clear_formal_reviews(
            FormalReviewRequest(REPOSITORY, 12, HEAD, BASE, FormalEvidence(pages=[response]))
        )


def test_duplicate_review_node_id_across_distinct_actors_is_ambiguous():
    """Distinct legacy IDs and reviewers cannot make a duplicate GraphQL review identity trustworthy."""
    response = review_page()
    response["data"]["repository"]["pullRequest"]["latestOpinionatedReviews"].update(
        totalCount=2,
        nodes=[
            {
                "id": "PRR_duplicate",
                "databaseId": legacy_id,
                "state": "APPROVED",
                "author": {"__typename": "User", "id": actor, "login": actor},
            }
            for legacy_id, actor in [(23, "first-reviewer"), (24, "second-reviewer")]
        ],
    )
    with pytest.raises(VerificationError, match="formal review evidence"):
        require_clear_formal_reviews(
            FormalReviewRequest(REPOSITORY, 12, HEAD, BASE, FormalEvidence(pages=[response]))
        )


def test_formal_objection_uses_fixed_guidance_without_external_review_id():
    """A valid external review identity remains internal when the helper blocks an objection."""
    sentinel = "EXTERNAL_REVIEW_NODE_SENTINEL"
    client = FormalEvidence(pages=[review_page([{"id": sentinel, "state": "CHANGES_REQUESTED"}])])
    with pytest.raises(VerificationError) as failure:
        require_clear_formal_reviews(FormalReviewRequest(REPOSITORY, 12, HEAD, BASE, client))
    assert sentinel not in str(failure.value)
    assert str(failure.value) == (
        "Outstanding CHANGES_REQUESTED review. "
        "Keep Draft and follow the individual review-disposition procedure"
    )


def test_snapshot_logging_uses_fixed_objection_message_without_external_review_id(
    monkeypatch, tmp_path, capsys
):
    """The actual snapshot entrypoint blocks and logs fixed guidance without echoing a review identity."""
    sentinel = "SNAPSHOT_EXTERNAL_REVIEW_NODE_SENTINEL"
    client = FormalEvidence(pages=[review_page([{"id": sentinel, "state": "CHANGES_REQUESTED"}])])
    repository = "patrickvorgers/open-energy-planner"
    event = {
        "repository": {"full_name": repository, "default_branch": "main"},
        "inputs": {"pull_request": "12", "expected_head": HEAD, "expected_base": BASE},
    }
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps(event), encoding="utf-8")
    summary = tmp_path / "summary.md"
    for name, value in {
        "GITHUB_EVENT_PATH": str(event_path),
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_SHA": "4" * 40,
        "GITHUB_REPOSITORY": repository,
        "GITHUB_TOKEN": "private-fixture-token",
        "GITHUB_STEP_SUMMARY": str(summary),
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(review_state, "GitHub", lambda token: client)
    assert review_state.main() == 1
    captured = capsys.readouterr()
    assert sentinel not in captured.out + captured.err
    assert captured.err == ""
    assert captured.out == (
        "Review-state check failed: Outstanding CHANGES_REQUESTED review. "
        "Keep Draft and follow the individual review-disposition procedure. "
        "No review or PR state was changed.\n"
    )
    assert not summary.exists()


OWNER_REPOSITORY = "patrickvorgers/open-energy-planner"
OWNER_ACCOUNT = 10108665
OWNER_REPOSITORY_ID = 1444075572
OWNER_WORKFLOW_PATH = ".github/workflows/review-state.yaml"


def owner_run():
    """Represent the GitHub metadata of a successful run after an owner dispatch."""
    return {
        "id": 725,
        "display_title": f"Owner review exception for PR 12 at {HEAD} on {BASE}",
        "path": OWNER_WORKFLOW_PATH,
        "event": "workflow_dispatch",
        "head_branch": "main",
        "head_sha": BASE,
        "status": "completed",
        "conclusion": "success",
        "run_attempt": 1,
        "actor": {"id": OWNER_ACCOUNT},
        "triggering_actor": {"id": OWNER_ACCOUNT},
        "head_repository": {"id": OWNER_REPOSITORY_ID},
        "repository": {"id": OWNER_REPOSITORY_ID},
    }


class OwnerEvidence(FormalEvidence):
    """Serve the existing exact-revision proof through the actual upstream repository path."""

    def __init__(self, candidate, runs, pages=None):
        """Remove provider completion and supply independently configured Actions evidence."""
        event, current, checks = candidate
        event["repository"]["full_name"] = OWNER_REPOSITORY
        current["base"].update(ref="main", repo={"full_name": OWNER_REPOSITORY})
        checks[2]["conclusion"] = "failure"
        super().__init__(current, checks, pages)
        self.runs = runs
        self.actions_reads = []
        self.check_runs = []
        self.unresolved = False

    def get(self, path):
        """Return the authoritative workflow runs only for the exact expected query."""
        if "/actions/" in path:
            expected = (
                f"repos/{OWNER_REPOSITORY}/actions/workflows/review-state.yaml/runs"
                f"?event=workflow_dispatch&branch=main&head_sha={BASE}&status=success&per_page=50"
            )
            assert path == expected
            self.actions_reads.append(path)
            return {"workflow_runs": deepcopy(self.runs)}
        return super().get(path.replace(OWNER_REPOSITORY, REPOSITORY, 1))

    def get_list(self, path):
        """Reuse the existing RepoWise and file inventory fixtures without a provider result."""
        return super().get_list(path.replace(OWNER_REPOSITORY, REPOSITORY, 1))

    def post(self, path, payload):
        """Expose a pending inline finding independently of the available run evidence."""
        response = super().post(path, payload)
        if self.unresolved and "reviewThreads" in payload["query"]:
            response["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"] = [
                {"isResolved": False}
            ]
        return response

    def create_check_run(self, repository, payload):
        """Record the required quality check recorded by an owner exception."""
        assert repository == OWNER_REPOSITORY
        self.check_runs.append(deepcopy(payload))
        return {"id": 9001, "status": "completed", "conclusion": "success"}


def test_owner_run_authorizes_both_gates(candidate, capsys):
    """The successful exact owner dispatch is accepted on ordinary Ready and final checks."""
    event, _, _ = candidate
    client = OwnerEvidence(candidate, [owner_run()])
    assert admit_candidate(event, OWNER_REPOSITORY, client) == HEAD
    review_state.check(review_state.ReviewRequest(OWNER_REPOSITORY, 12, HEAD, BASE), client)
    assert len(client.actions_reads) == 2
    assert "Actions run 725" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("actor", {"id": 99}),
        ("triggering_actor", {"id": 99}),
        ("run_attempt", 2),
        ("head_repository", {"id": 99}),
        ("repository", {"id": 99}),
        ("head_branch", "feature"),
        ("head_sha", "3" * 40),
        ("event", "pull_request"),
        ("path", ".github/workflows/other.yaml"),
        ("status", "in_progress"),
        ("conclusion", "failure"),
        ("display_title", f"Owner review exception for PR 13 at {HEAD} on {BASE}"),
        ("display_title", f"Owner review exception for PR 12 at {'3' * 40} on {BASE}"),
        ("display_title", f"Owner review exception for PR 12 at {HEAD} on {'3' * 40}"),
        ("display_title", "Formal review state (trusted main)"),
    ],
)
def test_candidate_rejects_mismatched_owner_run(candidate, field, value):
    """A similar run or owner-authored PR comment cannot authorize another candidate."""
    event, _, _ = candidate
    client = OwnerEvidence(candidate, [{**owner_run(), field: value}])
    client.comments.append(
        {"id": 882, "body": owner_run()["display_title"], "user": {"id": OWNER_ACCOUNT}}
    )
    with pytest.raises(VerificationError, match="No completed current-head"):
        admit_candidate(event, OWNER_REPOSITORY, client)


@pytest.mark.parametrize("blocked", ["objection", "thread", "repowise", "codeql", "inventory"])
def test_candidate_keeps_non_provider_gates_with_owner_run(candidate, blocked):
    """A genuine owner exception cannot stand in for formal clearance or other evidence."""
    event, current, checks = candidate
    reviews = [{"id": "PRR_99", "state": "CHANGES_REQUESTED"}] if blocked == "objection" else []
    client = OwnerEvidence(candidate, [owner_run()], [review_page(reviews)])
    if blocked == "thread":
        client.unresolved = True
    if blocked == "repowise":
        client.repowise.clear()
    if blocked == "codeql":
        checks[3]["conclusion"] = "failure"
    if blocked == "inventory":
        current["changed_files"] = 151
    with pytest.raises(VerificationError):
        admit_candidate(event, OWNER_REPOSITORY, client)


def _owner_exception_client(candidate, fault):
    """Build an owner exception client with the selected failing non-provider check."""
    if fault in {"inventory", "dependabot_inventory"}:
        candidate[1]["changed_files"] = 151
    if fault == "dependabot_inventory":
        candidate[1]["user"]["login"] = "dependabot[bot]"
    reviews = [{"id": "PRR_99", "state": "CHANGES_REQUESTED"}] if fault == "objection" else []
    client = OwnerEvidence(candidate, [], [review_page(reviews)])
    if fault == "thread":
        client.unresolved = True
    if fault == "repowise":
        client.repowise.clear()
    return client


def _configure_owner_exception(monkeypatch, event, fault):
    """Apply the selected owner-exception fault to the event and environment."""
    _configure_owner_exception_event(event, fault)
    _configure_owner_exception_environment(monkeypatch, fault)


def _configure_owner_exception_event(event, fault):
    """Apply the selected owner-exception fault to the workflow event fields."""
    event["sender"] = {"id": 99 if fault == "sender" else OWNER_ACCOUNT}
    event["repository"]["id"] = 99 if fault == "foreign" else OWNER_REPOSITORY_ID
    event["inputs"]["owner_review_exception_reason"] = (
        " " if fault == "reason" else "Quota exceeded <in provider>"
    )
    if fault == "number":
        event["inputs"]["pull_request"] = "012"


def _configure_owner_exception_environment(monkeypatch, fault):
    """Apply the selected owner-exception fault to the workflow environment."""
    workflow = ".github/workflows/other.yaml" if fault == "other_workflow" else OWNER_WORKFLOW_PATH
    monkeypatch.setenv("GITHUB_ACTOR_ID", "99" if fault == "actor" else str(OWNER_ACCOUNT))
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2" if fault == "rerun" else "1")
    monkeypatch.setenv("GITHUB_SHA", "3" * 40 if fault == "new_main" else BASE)
    monkeypatch.setenv("GITHUB_WORKFLOW_REF", f"{OWNER_REPOSITORY}/{workflow}@refs/heads/main")


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "actor",
        "sender",
        "rerun",
        "foreign",
        "other_workflow",
        "new_main",
        "number",
        "reason",
        "objection",
        "thread",
        "repowise",
        "inventory",
        "dependabot_inventory",
    ],
)
def test_issue_owner_exception_only_from_trusted_original_dispatch(
    candidate, monkeypatch, tmp_path, fault
):
    """Only the fixed owner can issue an exception, and issuance retains the non-provider checks."""
    client = _owner_exception_client(candidate, fault)
    summary = _configure_formal_snapshot_event(monkeypatch, tmp_path, OWNER_REPOSITORY, None)
    event_path = tmp_path / "event.json"
    event = json.loads(event_path.read_text())
    _configure_owner_exception(monkeypatch, event, fault)
    event_path.write_text(json.dumps(event))
    monkeypatch.setattr(review_state, "GitHub", lambda _token: client)
    assert review_state.main() == (1 if fault else 0)
    assert summary.exists() is (fault is None)
    if fault is None:
        assert "Owner review exception" in summary.read_text()
        assert "Quota exceeded &lt;in provider&gt;" in summary.read_text()
        assert "Candidate CI was skipped" in summary.read_text()
        assert not client.actions_reads
        assert client.check_runs == [
            {
                "name": "Quality and integration (AMD64)",
                "head_sha": HEAD,
                "external_id": f"owner-ci-exception:12:{HEAD}:{BASE}",
                "status": "completed",
                "conclusion": "success",
                "output": {
                    "title": "Owner CI exception for PR 12",
                    "summary": (
                        f"Candidate CI was skipped by the repository owner for head `{HEAD}` "
                        f"against base `{BASE}`.\n\nReason: Quota exceeded &lt;in provider&gt;"
                    ),
                },
            }
        ]
    else:
        assert client.check_runs == []
