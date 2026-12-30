"""Exercise authorized review orchestration, durable recovery and provider isolation without billing."""

import json
import re
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from script.ci import review_orchestration as review
from script.ci.check_commit_signatures import VerificationError

REPOSITORY = "patrickvorgers/open-energy-planner"
HEAD = "2" * 40
BASE = "1" * 40
NOW = datetime(2030, 1, 2, 12, tzinfo=UTC)
AVAILABLE = (
    "<!-- This is an auto-generated reply by CodeRabbit -->\n"
    "Your [plan](https://docs.coderabbit.ai/management/plans) includes PR reviews "
    "subject to [rate limits](https://docs.coderabbit.ai/management/plans#rate-limits). "
    "Reviews are available now."
)
LIMITED = (
    "<!-- This is an auto-generated reply by CodeRabbit -->\n"
    "You're currently rate limited under our [Fair Usage Limits Policy]"
    "(https://docs.coderabbit.ai/management/rate-limits#fair-usage-limits-policy). "
    "Your current included review allowance is based on your included PR review "
    "attempts over the past 7 days. Your next review will be available in 30 minutes."
)
NEW_PLAN_QUOTA = (
    "<!-- coderabbit-ai-generated:v1 -->\n\n"
    "<!-- This is an auto-generated reply by CodeRabbit -->\n"
    "Your [plan](https://docs.coderabbit.ai/management/plans) includes PR reviews "
    "subject to [rate limits](https://docs.coderabbit.ai/management/plans#rate-limits). "
    "More reviews will be available in {minutes} minutes."
)

RATE_LIMITED_REVIEW = (
    "<!-- coderabbit-ai-generated:v1 -->\n\n"
    "<!-- This is an auto-generated comment: summarize by coderabbit.ai -->\n"
    "<!-- This is an auto-generated comment: rate limited by coderabbit.ai -->\n\n"
    "> [!WARNING]\n"
    "> ## Review limit reached\n"
    "> \n"
    "> You've used all free OSS reviews for now. Wait for the free limit to reset "
    "to keep reviewing this public repository.\n"
    "> \n"
    "> **Next included review available in 59 minutes.**\n"
    "> \n"
    "> [Check out review usage here]"
    "(https://app.coderabbit.ai/dashboard/review-capacity?"
    "orgId=00000000-0000-4000-8000-000000000001).\n"
    "> \n"
    "> <details>\n"
    "> <summary><strong>View limit details</strong></summary>\n"
    "> <dl>\n"
    "> <dd>\n"
    "> <br>\n"
    "> \n"
    "> **Limit details:** You’ve used the included review currently available.\n"
    "> \n"
    "> </dd>\n"
    "> </dl>\n"
    "> </details>\n\n"
    "<!-- end of auto-generated comment: rate limited by coderabbit.ai -->\n\n"
    "<!-- autopilot:start -->\n"
    "- [ ] <strong>Autofix</strong>\n"
    "<!-- autopilot:end -->\n"
    "<!-- tips_start -->\n"
    "Thanks for using [CodeRabbit](https://coderabbit.ai)!\n"
    "<!-- tips_end -->"
)

QUOTA_ACKNOWLEDGEMENT = "@review-publisher I’ll check your CodeRabbit review quota."
RATE_LIMIT_ACKNOWLEDGEMENT = "@review-publisher I’ll check your CodeRabbit review rate limit."
CURRENT_QUOTA_ACKNOWLEDGEMENT = (
    "@review-publisher I’ll check your current CodeRabbit review rate limit."
)
RATE_LIMIT_LEARNING_NOTE = (
    "\n\n\n\n---\n\n"
    "> I couldn't check this conversation for new learnings, so no new learning was saved."
)
QUOTA_LEARNING_NOTE = (
    "\n\n\n\n\n---\n\n"
    "> I couldn't check this conversation for new learnings, so no new learning was saved."
)
GREPTILE_NO_CREDITS = (
    "Your organization has run out of review credits. "
    "[Add credits](https://app.greptile.com/-/switch-tenant?"
    "tenant=fixture-team&next=%2Fsettings%2Fbilling) to resume code reviews.\n\n"
    "<!-- greptile-credit-pause:00000000-0000-4000-8000-000000000001 -->"
)


# Captured provider notice. Keep the fixture independent of the production matcher.
KODY_INCOMPLETE_NOTICE = """# Kody Review Complete
**Great news!** 🎉
No issues were found that match your current review configurations.

Keep up the excellent work! 🚀

> ⚠️ Note: some checks couldn't be completed in this run, so auto-approval (when enabled) was skipped. Check the details at https://app.kodus.io/pull-requests and then comment `@kody review` on this PR to retry once the issue is resolved.


<details>
<summary>Kody Guide: Usage and Configuration</summary>

<details>
<summary>Interacting with Kody</summary>

- **Request a Review:** Ask Kody to review your PR manually by adding a comment with the `@kody start-review` command at the root of your PR.

- **Validate Business Logic:** Ask Kody to validate your code against business rules by adding a comment with the `@kody -v business-logic` command.

- **Provide Feedback:** Help Kody learn and improve by reacting to its comments with a 👍 for helpful suggestions or a 👎 if improvements are needed.

</details>

<details>
<summary>Current Kody Configuration</summary>

<details>
<summary>Review Options</summary>

The following review options are enabled or disabled:

| Options                        | Enabled |
|-------------------------------|---------|
| **Bug** | ✅ |
| **Performance** | ✅ |
| **Security** | ✅ |
| **Business Logic** | ✅ |

</details>

**[Access your configuration settings here.](https://app.kodus.io/settings/code-review/global/general)**

</details>
</details>

"""


def acknowledged_plan_quota(sentence, *, acknowledgement=QUOTA_ACKNOWLEDGEMENT, learning_note=""):
    """Produce the observed v1 wrapper with a synthetic GitHub login."""
    return (
        "<!-- coderabbit-ai-generated:v1 -->\n\n"
        "<!-- This is an auto-generated reply by CodeRabbit -->\n"
        f"{acknowledgement}{learning_note}\n\n"
        "Your [plan](https://docs.coderabbit.ai/management/plans) includes PR reviews "
        "subject to [rate limits](https://docs.coderabbit.ai/management/plans#rate-limits). "
        f"{sentence}"
    )


class UserPublisher:
    """Expose only user identity and provider-comment publication through the second credential."""

    def __init__(self, owner):
        """Share durable comments while preserving a distinct authenticated user account."""
        self.owner = owner
        self.user = {"type": "User", "login": "review-publisher", "id": 4242}

    def get(self, path):
        """Return the account attached to this token without granting metadata-client access."""
        assert path == "user"
        return deepcopy(self.user)

    def post(self, path, payload):
        """Permit only a provider command and retain its real user author after uncertain writes."""
        assert payload["query"] == review.ADD_COMMENT
        assert payload["variables"]["body"].startswith(
            ("@coderabbitai", "@greptileai", "@kody", "@codex")
        )
        before = len(self.owner.comments)
        try:
            return self.owner.post(path, payload)
        finally:
            for comment in self.owner.comments[before:]:
                comment["user"] = deepcopy(self.user)
                comment["author_association"] = "COLLABORATOR"


@pytest.fixture(autouse=True)
def configured_publisher_token(monkeypatch):
    """Supply a synthetic second credential without reading host credentials in entrypoint tests."""
    monkeypatch.setenv("OEP_REVIEW_COMMAND_TOKEN", "synthetic-command-token")
    monkeypatch.delenv("OEP_GREPTILE_PAUSED", raising=False)
    monkeypatch.delenv("OEP_KODY_PAUSED", raising=False)


class GitHubEvidence:
    """Emulate bounded GitHub reads and durable comment mutations using independent wire fixtures."""

    def __init__(self):
        """Create an eligible Draft and an explicit maintainer command, without any provider work."""
        self.now = NOW
        self.comments = []
        self.reviews = []
        self.publisher = UserPublisher(self)
        self.permission = "write"
        self.main = BASE
        self.unresolved = False
        self.lose_response = False
        self.fail_before_send = False
        self.mutate_after_intent = False
        self.calls = []
        self.current = {
            "number": 12,
            "node_id": "PR_12",
            "state": "open",
            "draft": True,
            "head": {"sha": HEAD, "repo": {"full_name": REPOSITORY}},
            "base": {"sha": BASE, "ref": "main", "repo": {"full_name": REPOSITORY}},
            "user": {"login": "author", "type": "User", "id": 1001},
            "changed_files": 1,
            "commits": 1,
        }
        self.checks = [
            {
                "id": number,
                "name": name,
                "head_sha": HEAD,
                "app": {"id": app},
                "status": "completed",
                "conclusion": "success",
            }
            for number, name, app in (
                (1, "Quick checks", 15368),
                (2, "GitHub Verified PR commits", 15368),
                (3, "CodeQL", 57789),
            )
        ]
        self.command = self.comment("/oep-reviewer review", "developer", "User")

    def comment(self, body, login="github-actions[bot]", kind="Bot"):
        """Persist one uniquely identified synthetic comment, including its immutable author metadata."""
        number = 100 + len(self.comments)
        row = {
            "id": number,
            "node_id": f"COMMENT_{number}",
            "body": body,
            "created_at": self.now.isoformat(),
            "updated_at": self.now.isoformat(),
            "user": {
                "login": login,
                "type": kind,
                "id": 41898282 if login == "github-actions[bot]" else 99,
            },
            "author_association": "OWNER" if kind == "User" else "NONE",
        }
        self.comments.append(row)
        return row

    def get(self, path):
        """Serve independently specified identities, ancestry and exact-head check pages."""
        self.calls.append(("GET", path))
        if path.endswith("/permission"):
            return {"permission": "write" if "/review-publisher/" in path else self.permission}
        if path.endswith(f"/pulls/{self.current['number']}"):
            return deepcopy(self.current)
        if path.endswith("/git/ref/heads/main"):
            return {"object": {"sha": self.main}}
        if "/compare/" in path:
            return {"merge_base_commit": {"sha": BASE}, "status": "ahead"}
        assert f"/commits/{self.current['head']['sha']}/check-runs?" in path
        return {"check_runs": deepcopy(self.checks), "total_count": len(self.checks)}

    def get_list(self, path):
        """Return real bounded metadata lists rather than trusting advertised counts."""
        self.calls.append(("GET", path))
        if "/comments?" in path:
            page = int(path.rsplit("=", 1)[1])
            return deepcopy(self.comments[(page - 1) * 100 : page * 100])
        if "/reviews?" in path:
            page = int(path.rsplit("=", 1)[1])
            return deepcopy(self.reviews[(page - 1) * 100 : page * 100])
        if "/files?" in path:
            return [{"filename": "docs/development/example.md"}]
        if "/commits?" in path:
            return [{"sha": self.current["head"]["sha"]}]
        assert "/pulls?state=open" in path
        return [deepcopy(self.current)]

    def post(self, path, payload):
        """Apply only known comment mutations and the existing read-only discussion query."""
        assert path == "graphql"
        self.calls.append(("POST", payload["query"]))
        variables = payload["variables"]
        if "updateIssueComment" in payload["query"]:
            row = next(row for row in self.comments if row["node_id"] == variables["id"])
            row["body"] = variables["body"]
            return {
                "data": {
                    "updateIssueComment": {
                        "issueComment": {"id": row["node_id"], "body": row["body"]}
                    }
                }
            }
        if "addComment" in payload["query"]:
            body = variables["body"]
            is_command = body.startswith("@")
            if is_command and self.fail_before_send:
                raise VerificationError("Synthetic uncertain publication")
            row = self.comment(body)
            if body.startswith("<!-- oep-review-state:") and self.mutate_after_intent:
                self.current["head"]["sha"] = "3" * 40
            if is_command and self.lose_response:
                raise VerificationError("Synthetic response loss after durable write")
            return {
                "data": {
                    "addComment": {
                        "commentEdge": {
                            "node": {
                                "id": row["node_id"],
                                "databaseId": row["id"],
                                "body": body,
                                "createdAt": row["created_at"],
                            }
                        }
                    }
                }
            }
        if "reviewDecision" in payload["query"]:
            return {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "state": "OPEN",
                            "headRefOid": self.current["head"]["sha"],
                            "baseRefOid": self.current["base"]["sha"],
                            "reviewDecision": None,
                            "latestOpinionatedReviews": {
                                "totalCount": 0,
                                "nodes": [],
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                            },
                        }
                    }
                }
            }
        assert "reviewThreads" in payload["query"]
        return {
            "data": {
                "repository": {
                    "pullRequest": {
                        "reviewThreads": {
                            "nodes": [{"id": "thread", "isResolved": False}]
                            if self.unresolved
                            else [],
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                        }
                    }
                }
            }
        }

    def run(self, explicit=False, minutes=0):
        """Execute the real controller against persisted metadata after an optional elapsed interval."""
        self.now = NOW + timedelta(minutes=minutes)
        return review.process_pr(
            review.ProcessRequest(
                REPOSITORY,
                12,
                self,
                self.now,
                self.command["id"] if explicit else None,
                self.publisher,
            )
        )

    def state(self):
        """Decode durable state after rereading comments, as a restarted worker would."""
        return review.read_state(deepcopy(self.comments))

    def provider_commands(self):
        """Collect published provider commands independently of internal counters or phases."""
        return [
            row["body"].splitlines()[0]
            for row in self.comments
            if row["body"].startswith(("@coderabbitai", "@greptileai", "@kody", "@codex"))
        ]

    def reply(self, body):
        """Publish a genuine provider-identity response after the most recent controller command."""
        return self.comment(body, "coderabbitai[bot]")

    def greptile_credit_denial(self):
        """Publish the observed refusal with GitHub's independent app and bot identities."""
        row = self.comment(GREPTILE_NO_CREDITS, "greptile-apps[bot]")
        row["user"]["id"] = 165735046
        row["performed_via_github_app"] = {"id": 867647}
        return row

    def published_result(self, provider):
        """Publish independently recorded success fields with this fixture's repository and head."""
        fixtures = json.loads(
            (Path(__file__).parent / "fixtures/review_providers.json")
            .read_text(encoding="utf-8")
            .replace("@HEAD@", HEAD)
            .replace("@REPOSITORY@", REPOSITORY)
        )
        if provider == "greptile":
            check = fixtures["greptile_check"]
            check["id"] = max(row["id"] for row in self.checks) + 1
            self.checks.append(check)
        row = fixtures[f"{provider}_comment"]
        comment = self.comment(row["body"], row["user"]["login"])
        comment["user"] = row["user"]
        comment["performed_via_github_app"] = row["performed_via_github_app"]
        return comment

    def greptile_timeout(self):
        """Supply a terminal GitHub timeout for the exact requested Greptile head, then resume."""
        assert self.state()["phase"] == "greptile"
        self.checks.insert(
            3,
            {
                "id": max(row["id"] for row in self.checks) + 1,
                "name": "Greptile Review",
                "head_sha": HEAD,
                "app": {"id": 867647},
                "status": "completed",
                "conclusion": "timed_out",
            },
        )
        self.run()

    def kody_result(self, conclusion="success", title="Code Review Complete"):
        """Supply a new exact-head provider check with independently specified completion text."""
        self.checks.append(
            {
                "id": max(row["id"] for row in self.checks) + 1,
                "name": "Kody Code Review",
                "head_sha": HEAD,
                "app": {"id": 413034},
                "status": "completed",
                "conclusion": conclusion,
                "output": {
                    "title": title,
                    "summary": "Review finished successfully. Suggestions (if any) were posted as PR/file comments.",
                },
            }
        )


@pytest.mark.parametrize(
    ("availability", "commit", "submitted_at", "expected_provider"),
    [
        (AVAILABLE, "3" * 40, NOW - timedelta(minutes=5), "coderabbit"),
        (LIMITED, "3" * 40, NOW - timedelta(minutes=5), "greptile"),
        (LIMITED, HEAD, NOW - timedelta(minutes=5), None),
        (LIMITED, "3" * 40, NOW + timedelta(seconds=1), None),
        (LIMITED, "3" * 40, None, None),
        (LIMITED, None, NOW - timedelta(minutes=5), None),
    ],
)
def test_formal_objections_allow_only_proven_historical_reassessment(
    availability, commit, submitted_at, expected_provider
):
    """The controller obtains fresh coverage without treating completion as review dismissal authority."""
    client = GitHubEvidence()
    query = client.post

    def old_formal_objection(path, payload):
        """Expose an outstanding bot review while preserving existing comment publication."""
        if "reviewDecision" in payload["query"]:
            return {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "state": "OPEN",
                            "headRefOid": HEAD,
                            "baseRefOid": BASE,
                            "reviewDecision": "CHANGES_REQUESTED",
                            "latestOpinionatedReviews": {
                                "totalCount": 1,
                                "nodes": [
                                    {
                                        "id": "PRR_17",
                                        "state": "CHANGES_REQUESTED",
                                        "commit": {"oid": commit} if commit else None,
                                        "submittedAt": submitted_at.isoformat()
                                        if submitted_at
                                        else None,
                                        "author": {
                                            "__typename": "Bot",
                                            "id": "synthetic-bot",
                                            "login": "synthetic-reviewer",
                                        },
                                    }
                                ],
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                            },
                        }
                    }
                }
            }
        return query(path, payload)

    client.post = old_formal_objection
    client.run(explicit=True)
    client.reply(availability)
    client.run()
    if expected_provider is None:
        assert client.state()["phase"] == "blocked"
        assert client.provider_commands() == ["@coderabbitai rate limit"]
        return
    if expected_provider == "coderabbit":
        _publish_expected_substantive_completion(client, expected_provider)
    else:
        client.published_result(expected_provider)
    client.run()
    assert client.provider_commands() == [
        "@coderabbitai rate limit",
        "@coderabbitai review"
        if expected_provider == "coderabbit"
        else "@greptileai review this draft",
    ]
    assert client.state()["phase"] == "complete"
    assert "formal review clearance is blocked" in client.state()["message"]
    assert "Keep Draft" in client.state()["message"]
    assert client.current["draft"] is True
    assert not any("dismissPullRequestReview" in str(call) for call in client.calls)


def test_no_explicit_command_means_no_provider_request():
    """Periodic resumes cannot start a review merely because an eligible PR exists."""
    client = GitHubEvidence()
    client.comments.clear()
    client.run()
    assert client.provider_commands() == []
    assert client.state() is None


def test_available_coderabbit_is_preferred_and_duplicate_command_is_idempotent():
    """Fresh included capacity selects one CodeRabbit request despite repeated event delivery."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(AVAILABLE)
    client.run()
    client.run(explicit=True)
    client.run()
    assert client.provider_commands() == ["@coderabbitai rate limit", "@coderabbitai review"]
    assert client.state()["phase"] == "coderabbit"


def test_confirmed_quota_selects_kody_and_findings_do_not_trigger_a_fallback():
    """Successful Kody review with unresolved findings completes orchestration but cannot dispose of findings."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(LIMITED)
    client.run()
    client.greptile_timeout()
    client.kody_result()
    client.unresolved = True
    client.run()
    assert client.provider_commands() == [
        "@coderabbitai rate limit",
        "@greptileai review this draft",
        "@kody start-review",
    ]
    assert client.state()["phase"] == "complete"
    assert client.unresolved
    assert not any("convertPullRequestToDraft" in str(call) for call in client.calls)


def test_kody_manual_approval_wording_completes_the_ordinary_review_request():
    """Recognize the genuine completed check without publishing a duplicate provider command."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(LIMITED)
    client.run()
    client.greptile_timeout()
    client.kody_result(title="Kody review passed · Human approval required")
    check = client.checks[-1]
    check.update(
        started_at=NOW.strftime("%Y-%m-%dT%H:%M:%SZ"),
        completed_at=(NOW + timedelta(seconds=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        output={
            "title": "Kody review passed · Human approval required",
            "summary": "Automatic approval is disabled.",
        },
    )
    client.run(minutes=1)
    assert client.state()["phase"] == "kody"
    issued = int(NOW.timestamp()) * 1000 + 1000
    receipt = client.comment(
        f"# Kody Review Complete\n<!-- kody-codereview-completed-{issued}-evidence -->\n"
        "<!-- kody-codereview -->\n&#8203;",
        "kody-ai[bot]",
    )
    receipt["user"]["id"] = 148880201
    receipt["performed_via_github_app"] = {"id": 413034}
    client.run(minutes=2)
    assert client.state()["phase"] == "complete"
    assert client.provider_commands() == [
        "@coderabbitai rate limit",
        "@greptileai review this draft",
        "@kody start-review",
    ]


def test_kody_technical_failure_requests_one_final_codex_review():
    """A terminal Kody failure advances once to the authorized account-linked GitHub review."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(LIMITED)
    client.run()
    client.greptile_timeout()
    client.kody_result("failure", "Code Review Failed")
    client.run(minutes=5)
    assert client.state()["phase"] == "codex"
    client.run(minutes=30)
    client.published_result("codex")
    client.run(minutes=30)
    assert client.state()["phase"] == "complete"
    assert client.provider_commands() == [
        "@coderabbitai rate limit",
        "@greptileai review this draft",
        "@kody start-review",
        "@codex review",
    ]


def _incomplete_kody_attempt(client):
    """Emit the real Kody warning after an explicit request and two earlier thread replies."""
    client.run(explicit=True)
    client.reply(LIMITED)
    client.run()
    client.greptile_timeout()
    submitted = datetime.fromisoformat(client.state()["sent"])
    client.reviews = [
        {
            "id": number,
            "commit_id": HEAD,
            "state": "COMMENTED",
            "body": "",
            "submitted_at": (submitted - timedelta(seconds=1)).isoformat(),
            "user": {"login": "kody-ai[bot]", "type": "Bot", "id": 148880201},
        }
        for number in (10, 11)
    ]
    client.kody_result("neutral", "Code Review Completed with Warnings")
    check = client.checks[-1]
    started = submitted + timedelta(seconds=1)
    completed = started + timedelta(seconds=2)
    check.update(started_at=started.isoformat(), completed_at=completed.isoformat())
    check["output"].update(
        annotations_count=0,
        text=None,
        summary='- Agent "generalist" could not verify 2 finding(s) — they were not posted and the review did not complete',
    )
    receipt = f"<!-- kody-codereview-completed-{int(completed.timestamp()) * 1000}-fixture -->"
    client.now = started
    notice = client.comment(
        KODY_INCOMPLETE_NOTICE + receipt + "\n<!-- kody-codereview -->\n&#8203;",
        "kody-ai[bot]",
    )
    notice["updated_at"] = completed.isoformat()
    notice["user"]["id"] = 148880201
    notice["performed_via_github_app"] = {"id": 413034}
    return check, notice


def test_incomplete_kody_warning_requests_one_codex_review():
    """The stock notice is technical evidence; completion still needs a substantive review."""
    client = GitHubEvidence()
    _incomplete_kody_attempt(client)
    client.run(minutes=5)
    client.run(minutes=6)
    assert client.state()["phase"] == "codex"
    assert client.provider_commands().count("@codex review") == 1
    client.published_result("codex")
    client.run(minutes=7)
    assert client.state()["phase"] == "complete"


@pytest.mark.parametrize(
    "change",
    [
        "check_app",
        "summary",
        "annotations",
        "notice_app",
        "missing_notice",
        "duplicate_notice",
        "notice_body",
        "notice_edited",
        "fresh_review",
        "open_thread",
        "running",
        "other_feedback",
    ],
)
def test_incomplete_kody_warning_keeps_other_review_evidence_blocking(change):
    """Only authentic terminal metadata and the stock notice permit the technical route."""
    client = GitHubEvidence()
    check, notice = _incomplete_kody_attempt(client)
    if change == "check_app":
        check["app"]["id"] = 1
    elif change == "summary":
        check["output"]["summary"] = "Some checks failed"
    elif change == "annotations":
        check["output"]["annotations_count"] = 1
    elif change == "missing_notice":
        client.comments.remove(notice)
    elif change == "duplicate_notice":
        client.comments.append({**notice, "id": notice["id"] + 1})
    elif change == "notice_app":
        notice["performed_via_github_app"]["id"] = 1
    elif change == "notice_body":
        notice["body"] = notice["body"].replace("Keep up", "A finding was posted. Keep up")
    elif change == "notice_edited":
        notice["updated_at"] = (
            datetime.fromisoformat(check["completed_at"]) + timedelta(seconds=1)
        ).isoformat()
    elif change == "fresh_review":
        client.reviews[0]["submitted_at"] = check["started_at"]
    elif change == "open_thread":
        client.unresolved = True
    elif change == "running":
        check["status"] = "in_progress"
    else:
        client.comment("Review finding outside the diff", "kody-ai[bot]")
    client.run(minutes=121)
    assert client.state()["phase"] == "blocked"
    assert "@codex review" not in client.provider_commands()


def test_kody_notice_identity_is_rechecked_after_saving_intent(monkeypatch):
    """Do not publish if the final snapshot cannot authenticate the same notice."""
    client = GitHubEvidence()
    _, notice = _incomplete_kody_attempt(client)
    snapshot = review._publication_snapshot

    def change_notice_identity(step):
        notice["performed_via_github_app"]["id"] = 1
        return snapshot(step)

    monkeypatch.setattr(review, "_publication_snapshot", change_notice_identity)
    with pytest.raises(VerificationError, match="no unique authenticated PR notice"):
        client.run(minutes=5)
    assert "@codex review" not in client.provider_commands()


@pytest.mark.parametrize(
    "answer,initial_phase",
    [
        ("<!-- This is an auto-generated reply by CodeRabbit -->\nService unavailable", "quota"),
        (AVAILABLE + LIMITED, "blocked"),
        (
            "<!-- This is an auto-generated reply by CodeRabbit -->\nQuota availability unknown.",
            "blocked",
        ),
    ],
)
def test_unknown_or_contradictory_availability_never_infers_quota(answer, initial_phase):
    """Unrecognized and contradictory status replies block without invoking Kody or buying credits."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(answer)
    client.run()
    assert client.state()["phase"] == initial_phase
    client.run(minutes=16)
    assert client.provider_commands() == ["@coderabbitai rate limit"]
    assert client.state()["phase"] == "blocked"


def test_two_fresh_coderabbit_replies_do_not_select_a_provider():
    """Even two separately valid replies are ambiguous for a single availability query."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(AVAILABLE)
    client.reply(AVAILABLE)
    client.run()
    assert client.state()["phase"] == "blocked"
    assert client.provider_commands() == ["@coderabbitai rate limit"]


@pytest.mark.parametrize("permission", ["read", "triage", "none", None])
def test_unauthorized_request_cannot_publish_provider_commands(permission):
    """A commenter who neither owns this PR nor has write authority cannot request its review."""
    client = GitHubEvidence()
    client.permission = permission
    with pytest.raises(VerificationError, match="permission"):
        client.run(explicit=True)
    assert client.provider_commands() == []
    assert client.state() is None


def test_fake_state_and_fake_provider_identity_are_ignored():
    """A contributor cannot spoof a durable bot state or a fresh availability response."""
    client = GitHubEvidence()
    client.comment('<!-- oep-review-state:{"phase":"complete"} -->\n', "developer", "User")
    client.run(explicit=True)
    client.comment(AVAILABLE, "coderabbitai[bot]", "User")
    client.run()
    assert client.provider_commands() == ["@coderabbitai rate limit"]
    assert client.state()["phase"] == "quota"


@pytest.mark.parametrize("mutation", ["head", "base", "main", "closed", "ready"])
def test_revision_or_draft_change_supersedes_waiting_work(mutation):
    """A resume never requests a provider for an obsolete head, base or closed/ready PR."""
    client = GitHubEvidence()
    client.run(explicit=True)
    if mutation in {"head", "base"}:
        client.current[mutation]["sha"] = "3" * 40
    elif mutation == "main":
        client.main = "3" * 40
    elif mutation == "closed":
        client.current["state"] = "closed"
    else:
        client.current["draft"] = False
    client.reply(AVAILABLE)
    client.run()
    assert client.provider_commands() == ["@coderabbitai rate limit"]
    assert client.state()["phase"] == "superseded"


def test_response_loss_recovers_published_command_without_resending():
    """A restart recovers the durable outbox command when publication succeeded but its response was lost."""
    client = GitHubEvidence()
    client.lose_response = True
    with pytest.raises(VerificationError):
        client.run(explicit=True)
    assert client.state()["phase"] == "sending"
    client.lose_response = False
    client.run()
    assert client.provider_commands() == ["@coderabbitai rate limit"]
    assert client.state()["phase"] == "quota"


def test_uncertain_publication_without_command_blocks_instead_of_retrying():
    """A missing command after an interrupted send is uncertain, never permission for duplicate publication."""
    client = GitHubEvidence()
    client.fail_before_send = True
    with pytest.raises(VerificationError):
        client.run(explicit=True)
    client.fail_before_send = False
    client.run()
    assert client.provider_commands() == []
    assert client.state()["phase"] == "blocked"


def test_identity_is_rechecked_after_intent_before_publication():
    """A push arriving during durable-intent publication prevents the provider command."""
    client = GitHubEvidence()
    client.mutate_after_intent = True
    with pytest.raises(VerificationError):
        client.run(explicit=True)
    assert client.provider_commands() == []


@pytest.mark.parametrize("check", ["Quick checks", "GitHub Verified PR commits", "CodeQL"])
def test_failed_cheap_gate_prevents_review_request(check):
    """All original prerequisite gates remain necessary before spending review capacity."""
    client = GitHubEvidence()
    next(row for row in client.checks if row["name"] == check)["conclusion"] = "failure"
    with pytest.raises(VerificationError):
        client.run(explicit=True)
    assert client.provider_commands() == []


def test_unanswered_quota_query_blocks_without_interpreting_outage_as_quota():
    """A missing reply times out without fallback to another reviewer."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.run(minutes=16)
    assert client.provider_commands() == ["@coderabbitai rate limit"]
    assert client.state()["phase"] == "blocked"


def test_kody_content_failure_or_unknown_result_does_not_trigger_technical_fallback():
    """Only explicit technical failure can activate the delayed CodeRabbit route."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(LIMITED)
    client.run()
    client.greptile_timeout()
    client.kody_result("failure", "Code Review Complete")
    client.run()
    client.run(minutes=60)
    assert client.state()["phase"] == "blocked"
    assert client.provider_commands() == [
        "@coderabbitai rate limit",
        "@greptileai review this draft",
        "@kody start-review",
    ]


def test_durable_state_round_trip_contains_no_raw_provider_body():
    """Saved state retains decisions and identities without copying untrusted provider responses."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(LIMITED)
    client.run()
    state = client.state()
    assert state["resume"] == "2030-01-02T12:30:00+00:00"
    assert "Fair Usage" not in json.dumps(state)
    assert state["head"] == HEAD
    assert state["base"] == BASE


def test_periodic_resume_recovers_an_explicit_command_whose_actions_event_was_replaced():
    """A lost queued event does not lose the manually posted request stored in PR comments."""
    client = GitHubEvidence()
    client.run()
    assert client.provider_commands() == ["@coderabbitai rate limit"]
    client.run()
    assert client.provider_commands() == ["@coderabbitai rate limit"]


def test_fixed_prerequisite_requires_a_new_explicit_command():
    """A blocked command does not turn a later successful check into an automatic review trigger."""
    client = GitHubEvidence()
    client.checks[0]["conclusion"] = "failure"
    with pytest.raises(VerificationError):
        client.run(explicit=True)
    client.checks[0]["conclusion"] = "success"
    client.run()
    assert client.provider_commands() == []
    client.command = client.comment("/oep-reviewer review", "developer", "User")
    client.run()
    assert client.provider_commands() == ["@coderabbitai rate limit"]


def test_replayed_old_command_cannot_review_a_newer_head():
    """An earlier explicit event cannot authorize a changed revision after acceptance."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.current["head"]["sha"] = "3" * 40
    client.run(explicit=True)
    assert client.provider_commands() == ["@coderabbitai rate limit"]


def test_quota_can_disappear_between_query_and_actual_review():
    """A confirmed limit on the actual CodeRabbit command selects Kody without repeating CodeRabbit."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(AVAILABLE)
    client.run()
    client.reply(LIMITED)
    client.run()
    assert client.provider_commands() == [
        "@coderabbitai rate limit",
        "@coderabbitai review",
        "@greptileai review this draft",
    ]


def test_rate_limited_comment_reports_exact_retry_deadline():
    """The observed rate-limited review warning supplies its stated retry interval."""
    assert review.quota_reply(RATE_LIMITED_REVIEW, NOW) == (
        "limited",
        NOW + timedelta(minutes=59),
    )


@pytest.mark.parametrize("greptile_paused", [False, True])
def test_rate_limited_review_comment_selects_documented_fallback(monkeypatch, greptile_paused):
    """The observed rate-limited review comment advances to the documented fallback."""
    if greptile_paused:
        monkeypatch.setenv("OEP_GREPTILE_PAUSED", "true")
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(AVAILABLE)
    client.run()
    client.reply(RATE_LIMITED_REVIEW)
    client.run()
    fallback = "@kody start-review" if greptile_paused else "@greptileai review this draft"
    assert client.provider_commands() == [
        "@coderabbitai rate limit",
        "@coderabbitai review",
        fallback,
    ]
    assert client.state()["phase"] == ("kody" if greptile_paused else "greptile")
    assert client.state()["resume"] == (NOW + timedelta(minutes=59)).isoformat()


@pytest.mark.parametrize(
    ("phrase_comment", "retry_minutes"),
    [
        ("Review limit reached", None),
        ("You've used all free OSS reviews for now", None),
        (
            "Layout changed: Review limit reached. Next included review available in 7 minutes.",
            7,
        ),
        ("You've used all free OSS reviews for now. Please wait 5 minutes.", 5),
    ],
)
def test_coderabbit_rate_limit_phrases_select_documented_fallback(phrase_comment, retry_minutes):
    """Either observed rate-limit phrase selects the documented fallback regardless of layout."""
    assert review.quota_reply(phrase_comment, NOW)[0] == "limited"
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(AVAILABLE)
    client.run()
    client.reply(phrase_comment)
    client.run()
    assert client.provider_commands() == [
        "@coderabbitai rate limit",
        "@coderabbitai review",
        "@greptileai review this draft",
    ]
    assert client.state()["phase"] == "greptile"
    expected = (NOW + timedelta(minutes=retry_minutes)).isoformat() if retry_minutes else None
    assert client.state()["resume"] == expected


def test_stale_availability_does_not_authorize_another_provider():
    """A delayed worker does not treat an old availability report as fresh capacity evidence."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(AVAILABLE)
    client.run(minutes=20)
    assert client.state()["phase"] == "quota"
    assert client.provider_commands() == ["@coderabbitai rate limit", "@coderabbitai rate limit"]


def test_kody_skip_is_not_a_technical_failure():
    """Skipped review evidence blocks rather than triggering a competing reviewer."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(LIMITED)
    client.run()
    client.greptile_timeout()
    client.kody_result("skipped", "Code Review Skipped")
    client.checks[-1]["output"]["summary"] = "Unrecognized review skip reason"
    client.run()
    assert client.state()["phase"] == "blocked"
    assert client.provider_commands() == [
        "@coderabbitai rate limit",
        "@greptileai review this draft",
        "@kody start-review",
    ]


def test_no_fallback_while_a_rate_limited_provider_still_reports_running():
    """A quota comment cannot start Kody while CodeRabbit's actual check remains active."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(AVAILABLE)
    client.run()
    client.checks.append(
        {
            "id": 20,
            "name": "CodeRabbit",
            "head_sha": HEAD,
            "app": {"id": 347564},
            "status": "in_progress",
            "conclusion": None,
        }
    )
    client.reply(LIMITED)
    client.run()
    assert client.provider_commands() == ["@coderabbitai rate limit", "@coderabbitai review"]
    client.checks[-1].update(status="completed", conclusion="skipped")
    client.run()
    assert client.provider_commands()[-1] == "@greptileai review this draft"


def test_final_fallback_never_loops_back_to_quota_or_repeats_a_provider():
    """Later quota replies cannot restart the chain after its final Codex request."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(LIMITED)
    client.run()
    client.greptile_timeout()
    client.kody_result("failure", "Code Review Failed")
    client.run()
    for attempt in range(1, 8):
        client.run(minutes=attempt * 30)
        client.reply(LIMITED)
        client.run(minutes=attempt * 30)
    client.run(minutes=240)
    assert client.state()["phase"] == "blocked"
    assert client.provider_commands().count("@coderabbitai rate limit") == 1
    assert client.provider_commands().count("@greptileai review this draft") == 1
    assert client.provider_commands().count("@codex review") == 1
    assert client.provider_commands().count("@kody start-review") == 1


@pytest.mark.parametrize(
    "event_name,body,permission,routed,requested",
    [
        ("schedule", "/oep-reviewer review", "write", True, True),
        ("workflow_dispatch", "/oep-reviewer review", "write", True, True),
        ("check_run", "/oep-reviewer review", "write", True, True),
        ("issue_comment", "/oep-reviewer review", "write", True, True),
        ("issue_comment", "/oep-reviewer review\n", "write", True, True),
        ("issue_comment", "/oep-reviewer review\r\n", "write", True, True),
        ("issue_comment", " \t\n/oep-reviewer review\r\n \t", "write", True, True),
        ("issue_comment", "Please /oep-reviewer review", "write", True, False),
        ("issue_comment", "/oep-reviewer review extra", "write", True, False),
        ("issue_comment", "/OEP-reviewer review", "write", True, False),
        ("issue_comment", "ordinary discussion", "write", False, False),
        ("issue_comment", "/oep-reviewer review\r\n", "read", True, False),
    ],
)
def test_real_entrypoint_runs_only_trusted_main_metadata(
    tmp_path, monkeypatch, event_name, body, permission, routed, requested
):
    """The actual job filter routes whitespace commands to exact authorized, deduplicated parsing."""
    client = GitHubEvidence()
    client.command["body"] = body
    client.permission = permission
    event = {
        "repository": {"full_name": REPOSITORY, "default_branch": "main"},
        "action": "created",
        "issue": {"number": 12, "pull_request": {"url": "synthetic"}},
        "comment": client.command,
        "check_run": {"app": {"id": 347564}},
    }
    event_file = tmp_path / "event.json"
    event_file.write_text(json.dumps(event), encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event_file))
    monkeypatch.setenv("GITHUB_REPOSITORY", REPOSITORY)
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-not-a-token")
    monkeypatch.setenv("GITHUB_EVENT_NAME", event_name)
    monkeypatch.setattr(
        review,
        "GitHub",
        lambda token: client.publisher if token == "synthetic-command-token" else client,
    )
    workflow = Path(__file__).resolve().parents[2] / ".github/workflows/review-orchestration.yaml"
    condition = re.search(r"    if: >-\n(.*?)    runs-on:", workflow.read_text(), re.DOTALL)[1]
    # Evaluate this fixed boolean subset with GitHub's case-insensitive string contains semantics.
    expression = " ".join(condition.split()).replace("&&", "and").replace("||", "or")
    context = json.loads(
        json.dumps(
            {
                "ref": "refs/heads/main",
                "repository": REPOSITORY,
                "event_name": event_name,
                "event": event,
            }
        ),
        object_hook=lambda fields: SimpleNamespace(**fields),
    )
    admitted = bool(
        eval(
            expression,
            {"__builtins__": {}},
            {
                "github": context,
                "contains": lambda body, command: command.casefold() in body.casefold(),
            },
        )
    )
    assert admitted is routed
    expected_commands = ["@coderabbitai rate limit"] if requested else []
    if admitted:
        assert review.main() == (1 if permission == "read" else 0)
        assert client.provider_commands() == expected_commands
        assert review.main() == (1 if permission == "read" else 0)
    assert client.provider_commands() == expected_commands
    monkeypatch.setenv("GITHUB_REF", "refs/heads/contributor")
    assert review.main() == 1
    assert client.provider_commands() == expected_commands


def test_manual_preflight_also_rejects_a_controller_authored_same_head_review():
    """The direct recovery route cannot duplicate a review already dispatched by the bot."""
    client = GitHubEvidence()
    client.comment(f"@coderabbitai review\n<!-- oep-coderabbit-head:{HEAD} -->")
    with pytest.raises(VerificationError, match="already exists"):
        review.preflight(REPOSITORY, 12, HEAD, BASE, client)


def test_automatic_disabled_kody_metadata_does_not_block_an_explicit_review():
    """The genuine automatic-disabled Kody skip on a Draft is not existing review work."""
    client = GitHubEvidence()
    client.kody_result("skipped", "Code Review Skipped")
    client.checks[-1]["output"]["summary"] = (
        "Automated Review is disabled — Enable 'Automated Code Review' in General Settings"
    )
    client.run(explicit=True)
    assert client.provider_commands() == ["@coderabbitai rate limit"]


def _request_review_and_list_original_commands(client, provider):
    """Start a genuine synthetic explicit review on the requested provider."""
    client.run(explicit=True)
    client.reply(LIMITED if provider == "kody" else AVAILABLE)
    client.run()
    if provider == "kody":
        client.greptile_timeout()
    commands = [
        "@coderabbitai rate limit",
        *(["@greptileai review this draft"] if provider == "kody" else []),
        "@kody start-review" if provider == "kody" else "@coderabbitai review",
    ]
    return commands


def _publish_later_feedback_metadata(client, provider, summary):
    """Record provider metadata that cannot count as completed review feedback."""
    client.checks.append(
        {
            "id": 20,
            "name": "Kody Code Review" if provider == "kody" else "CodeRabbit",
            "head_sha": HEAD,
            "app": {"id": 413034 if provider == "kody" else 347564},
            "status": "completed",
            "conclusion": "skipped",
            "output": {"title": "Code Review Skipped", "summary": summary},
        }
    )


def _publish_expected_substantive_completion(client, provider):
    """Complete the requested provider using its original authenticated check."""
    if provider == "kody":
        client.kody_result()
    else:
        client.checks.append(
            {
                "id": 21,
                "name": "CodeRabbit",
                "head_sha": HEAD,
                "app": {"id": 347564},
                "status": "completed",
                "conclusion": "success",
                "output": {
                    "title": "Finished",
                    "summary": (
                        "Result: Success - Review completed\n\n"
                        "| Prepare review scope | Completed | 1s |\n"
                        "| Prepare repository workspace | Completed | 1s |\n"
                        "| Run analysis checks | Completed | 1s |\n"
                        "| Generate review feedback | Completed | 1s |\n"
                        "| Publish review results | Completed | 1s |\n"
                    ),
                },
            }
        )


@pytest.mark.parametrize(
    "provider,summary",
    [
        (
            "kody",
            "Automated Review is disabled — Enable 'Automated Code Review' in General Settings",
        ),
        ("kody", "No New Commits (No changes detected since last review)"),
        ("kody", "No changed files in this pull request."),
        ("coderabbit", "Automatic review disabled"),
    ],
)
@pytest.mark.parametrize("finish", ["completion", "timeout"])
def test_later_provider_metadata_waits_for_substantive_completion(provider, summary, finish):
    """Later metadata cannot end or resend an explicit review, and its original deadline remains binding."""
    client = GitHubEvidence()
    commands = _request_review_and_list_original_commands(client, provider)
    _publish_later_feedback_metadata(client, provider, summary)
    client.run(minutes=1)
    assert client.state()["phase"] == provider
    client.run(minutes=2)
    assert client.state()["phase"] == provider
    assert client.provider_commands() == commands
    if finish == "timeout":
        client.run(minutes=121)
        assert client.state()["phase"] == "blocked"
    else:
        _publish_expected_substantive_completion(client, provider)
        client.run(minutes=3)
        assert client.state()["phase"] == "complete"
    assert client.provider_commands() == commands


@pytest.mark.parametrize(
    "mutation,phase",
    [
        ("pending", "kody"),
        ("failure", "blocked"),
        ("warnings", "blocked"),
        ("unknown-skip", "blocked"),
        ("foreign-app", "kody"),
        ("foreign-name", "blocked"),
    ],
)
def test_nonmetadata_provider_results_keep_existing_failure_boundaries(mutation, phase):
    """Pending or unrelated checks never complete review, while unknown genuine results fail closed."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(LIMITED)
    client.run()
    client.greptile_timeout()
    client.kody_result("skipped", "Code Review Skipped")
    check = client.checks[-1]
    check["output"]["summary"] = "Unrecognized provider result"
    if mutation == "pending":
        check["status"] = "in_progress"
        check["conclusion"] = None
    elif mutation == "failure":
        check["conclusion"] = "failure"
        check["output"]["title"] = "Code Review Complete"
    elif mutation == "warnings":
        check["conclusion"] = "neutral"
    elif mutation == "foreign-app":
        check["app"]["id"] = 999999
    elif mutation == "foreign-name":
        check["name"] = "Unexpected provider check"
    client.run()
    assert client.state()["phase"] == phase
    assert client.provider_commands() == [
        "@coderabbitai rate limit",
        "@greptileai review this draft",
        "@kody start-review",
    ]


@pytest.mark.parametrize("availability", [AVAILABLE, LIMITED])
def test_merge_only_skip_allows_quota_then_one_appropriate_review(availability):
    """Merge-only metadata prefers available CodeRabbit or permits one forced Kody fallback."""
    client = GitHubEvidence()
    client.kody_result("skipped", "Code Review Skipped")
    client.checks[-1]["output"]["summary"] = (
        "Only Merge Commits (All new commits identified as merge commits)"
    )
    client.run(explicit=True)
    assert client.provider_commands() == ["@coderabbitai rate limit"]
    client.reply(availability)
    client.run()
    if availability == LIMITED:
        client.greptile_timeout()
    expected = "@coderabbitai review" if availability == AVAILABLE else "@kody review --force"
    assert client.provider_commands() == [
        "@coderabbitai rate limit",
        *(["@greptileai review this draft"] if availability == LIMITED else []),
        expected,
    ]
    client.run(explicit=True)
    client.run()
    assert client.provider_commands() == [
        "@coderabbitai rate limit",
        *(["@greptileai review this draft"] if availability == LIMITED else []),
        expected,
    ]
    if availability == LIMITED:
        client.kody_result()
        client.run()
        assert client.state()["phase"] == "complete"


@pytest.mark.parametrize(
    "mutation", ["unknown", "pending", "failed", "wrong-head", "wrong-app", "wrong-name"]
)
def test_merge_only_force_requires_concrete_current_provider_evidence(mutation):
    """Similar text from incomplete, failed or unrelated checks cannot justify forced review."""
    client = GitHubEvidence()
    client.kody_result("skipped", "Code Review Skipped")
    check = client.checks[-1]
    check["output"]["summary"] = "Only Merge Commits (All new commits identified as merge commits)"
    if mutation == "unknown":
        check["output"]["summary"] += " unknown"
    elif mutation == "pending":
        check["status"] = "in_progress"
    elif mutation == "failed":
        check["conclusion"] = "failure"
    elif mutation == "wrong-head":
        check["head_sha"] = "3" * 40
    elif mutation == "wrong-app":
        check["app"]["id"] = 999
    else:
        check["name"] = "Unrelated check"
    if mutation == "wrong-app":
        client.run(explicit=True)
        client.reply(LIMITED)
        client.run()
        client.greptile_timeout()
        assert client.provider_commands() == [
            "@coderabbitai rate limit",
            "@greptileai review this draft",
            "@kody start-review",
        ]
    else:
        with pytest.raises(VerificationError):
            client.run(explicit=True)
        assert client.provider_commands() == []


@pytest.mark.parametrize(
    "change", ["before-quota-reply", "before-publication", "before-publication-valid-command"]
)
def test_merge_only_force_rechecks_provider_evidence_before_sending(monkeypatch, change):
    """Changed Kody evidence, including a different valid command, blocks stale force publication."""
    client = GitHubEvidence()
    client.kody_result("skipped", "Code Review Skipped")
    client.checks[-1]["output"]["summary"] = (
        "Only Merge Commits (All new commits identified as merge commits)"
    )
    client.run(explicit=True)
    client.reply(LIMITED)
    if change == "before-quota-reply":
        client.checks[-1]["output"]["summary"] = "Unknown provider state"
        client.run()
        client.greptile_timeout()
        assert client.state()["phase"] == "blocked"
    else:
        original_post = client.post

        def change_after_intent(path, payload):
            """Remove force evidence after persisting the one-shot publication intent."""
            result = original_post(path, payload)
            if client.state()["phase"] == "sending" and client.state()["target"] == "kody":
                client.checks[-1]["output"]["summary"] = (
                    "Automated Review is disabled — Enable 'Automated Code Review' in General Settings"
                    if change == "before-publication-valid-command"
                    else "Unknown provider state"
                )
            return result

        monkeypatch.setattr(client, "post", change_after_intent)
        with pytest.raises(VerificationError):
            client.run()
            client.greptile_timeout()
        assert client.state()["phase"] == "sending"
        client.run()
        assert client.state()["phase"] == "blocked"
    assert client.provider_commands() == [
        "@coderabbitai rate limit",
        "@greptileai review this draft",
    ]


def test_external_force_command_prevents_a_second_fallback():
    """A participant's forced Kody request is ambiguous existing work rather than fallback capacity."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(LIMITED)
    client.comment("@kody review --force", "developer", "User")
    client.run()
    assert client.state()["phase"] == "blocked"
    assert client.provider_commands() == ["@coderabbitai rate limit", "@kody review --force"]


def test_manual_kody_request_blocks_before_its_check_is_created():
    """A genuine same-head Kody command is existing work even before a provider check appears."""
    client = GitHubEvidence()
    client.comment(f"@kody start-review\n<!-- oep-kody-head:{HEAD} -->", "developer", "User")
    with pytest.raises(VerificationError, match="already exists"):
        client.run(explicit=True)
    assert client.provider_commands() == ["@kody start-review"]


@pytest.mark.parametrize("site", ["preflight", "advance"])
def test_imported_failure_values_never_enter_public_status(monkeypatch, site):
    """Neither failure boundary may publish arbitrary exception text in its public PR comment."""
    client = GitHubEvidence()
    if site == "advance":
        client.run(explicit=True)

    def private_failure(*args, **kwargs):
        """Inject a private sentinel where an imported verification dependency can fail."""
        raise VerificationError("PRIVATE-REVIEW-SENTINEL-2030")

    monkeypatch.setattr(review, site, private_failure)
    if site == "preflight":
        with pytest.raises(VerificationError, match="PRIVATE-REVIEW-SENTINEL-2030"):
            client.run(explicit=True)
        assert not client.provider_commands()
    else:
        assert client.run() is False
        assert client.provider_commands() == ["@coderabbitai rate limit"]
    assert client.state()["phase"] == "blocked"
    assert "PRIVATE-REVIEW-SENTINEL-2030" not in json.dumps(client.comments)
    assert "Inspect" in client.state()["message"]


@pytest.mark.parametrize(
    ("failure", "message", "phase"),
    [
        pytest.param(
            "command-response",
            "PRIVATE-REVIEW-PUBLICATION-SENTINEL",
            "sending",
            id="command-response",
        ),
        pytest.param(
            "confirmation-before-write",
            "PRIVATE-REVIEW-PUBLICATION-SENTINEL",
            "sending",
            id="confirmation-before-write",
        ),
        pytest.param(
            "confirmation-response",
            "PRIVATE-REVIEW-PUBLICATION-SENTINEL",
            "coderabbit",
            id="confirmation-response",
        ),
        pytest.param(
            "command-null-data",
            "Review command publication was not confirmed",
            "sending",
            id="command-null-data",
        ),
        pytest.param(
            "confirmation-null-data",
            "Review status update was not confirmed",
            "coderabbit",
            id="confirmation-null-data",
        ),
    ],
)
def test_advance_publication_failure_recovers_without_blocking_or_resending(
    monkeypatch, failure, message, phase
):
    """A resumed send preserves its outbox when the command or confirmation response is lost."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(AVAILABLE)
    original_post = client.post

    def interrupted_post(path, payload):
        """Fail at a specific real mutation boundary before or after its durable write."""
        body = payload["variables"].get("body", "")
        confirming = "updateIssueComment" in payload["query"] and '"phase": "coderabbit"' in body
        boundary, _, outcome = failure.partition("-")
        applies = {"confirmation": confirming, "command": body.startswith("@coderabbitai review")}[
            boundary
        ]
        if applies and outcome == "before-write":
            raise VerificationError("PRIVATE-REVIEW-PUBLICATION-SENTINEL")
        response = original_post(path, payload)
        if applies and outcome == "null-data":
            return {"data": None, "errors": [{"message": "PRIVATE-NULL-GRAPHQL-SENTINEL"}]}
        if applies and outcome == "response":
            raise VerificationError("PRIVATE-REVIEW-PUBLICATION-SENTINEL")
        return response

    monkeypatch.setattr(client, "post", interrupted_post)
    with pytest.raises(VerificationError, match=message):
        client.run()
    assert client.state()["phase"] == phase
    monkeypatch.setattr(client, "post", original_post)
    client.run()
    recovered = client.state()
    assert recovered["phase"] == "coderabbit"
    assert recovered["queries"] == recovered["reviews"] == 1
    assert recovered["sequence"] == 2
    assert client.provider_commands() == ["@coderabbitai rate limit", "@coderabbitai review"]
    public_comments = json.dumps(client.comments)
    assert "PRIVATE-REVIEW-PUBLICATION-SENTINEL" not in public_comments
    assert "PRIVATE-NULL-GRAPHQL-SENTINEL" not in public_comments


@pytest.mark.parametrize("bad_evidence", ["malformed", "overlimit", "unavailable"])
def test_sweep_records_failure_but_still_processes_the_next_pr(
    tmp_path, monkeypatch, capsys, bad_evidence
):
    """One invalid PR cannot starve a different eligible request or turn the overall sweep green."""
    client = GitHubEvidence()
    original_get_list = client.get_list

    def multiple_prs(path):
        """Place a broken PR before the valid independent request in the real sweep inventory."""
        if "/pulls?state=open" in path:
            return [{"number": 11}, deepcopy(client.current)]
        if "/issues/11/comments?" in path:
            if bad_evidence == "unavailable":
                raise VerificationError("PRIVATE-SWEEP-SENTINEL")
            if bad_evidence == "overlimit":
                page = int(path.rsplit("=", 1)[1])
                return [
                    {"id": page * 100 + index, "body": "Ordinary comment"} for index in range(100)
                ]
            return [
                {
                    "id": 99,
                    "node_id": "bad",
                    "body": "<!-- oep-review-state:not-json -->\n",
                    "user": {"login": "github-actions[bot]", "type": "Bot", "id": 41898282},
                }
            ]
        return original_get_list(path)

    monkeypatch.setattr(client, "get_list", multiple_prs)
    event_file = tmp_path / "sweep.json"
    event_file.write_text(
        json.dumps({"repository": {"full_name": REPOSITORY, "default_branch": "main"}}),
        encoding="utf-8",
    )
    for key, value in {
        "GITHUB_EVENT_PATH": str(event_file),
        "GITHUB_REPOSITORY": REPOSITORY,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_TOKEN": "synthetic-not-a-token",
        "GITHUB_EVENT_NAME": "schedule",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(
        review,
        "GitHub",
        lambda token: client.publisher if token == "synthetic-command-token" else client,
    )
    assert review.main() == 1
    diagnostic = capsys.readouterr().out
    assert diagnostic.count("Other PRs will still be checked.") == 1
    assert "PRIVATE-SWEEP-SENTINEL" not in diagnostic
    assert client.provider_commands() == ["@coderabbitai rate limit"]


def test_consumed_duplicate_cannot_start_a_review_after_a_later_push():
    """A duplicate command acknowledged on one revision is not a fresh request for a later revision."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.command = client.comment("/oep-reviewer review", "developer", "User")
    client.run(explicit=True)
    changed_head = "3" * 40
    client.current["head"]["sha"] = changed_head
    for check in client.checks:
        check["head_sha"] = changed_head
    client.run()
    assert client.provider_commands() == ["@coderabbitai rate limit"]
    assert client.state()["phase"] == "superseded"
    client.command = client.comment("/oep-reviewer review", "developer", "User")
    client.run()
    assert client.provider_commands() == ["@coderabbitai rate limit", "@coderabbitai rate limit"]
    assert client.state()["head"] == changed_head


def test_final_fallback_does_not_need_an_invented_coderabbit_retry_time():
    """The bounded provider chain needs no invented CodeRabbit retry deadline."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(LIMITED.replace(" Your next review will be available in 30 minutes.", ""))
    client.run()
    client.greptile_timeout()
    client.kody_result("failure", "Code Review Failed")
    client.run(minutes=5)
    client.run(minutes=60)
    assert client.state()["phase"] == "codex"
    assert client.provider_commands() == [
        "@coderabbitai rate limit",
        "@greptileai review this draft",
        "@kody start-review",
        "@codex review",
    ]


@pytest.mark.parametrize("failure", ["unavailable", "oversized"])
def test_global_inventory_failure_still_fails_closed(tmp_path, monkeypatch, capsys, failure):
    """Isolating per-PR errors does not hide a failed global inventory or process an invalid page."""
    client = GitHubEvidence()
    original_get_list = client.get_list

    def invalid_inventory(path):
        """Return an invalid global page or fail its API request with a private sentinel."""
        if "/pulls?state=open" in path:
            if failure == "unavailable":
                raise VerificationError("PRIVATE-INVENTORY-SENTINEL")
            return [deepcopy(client.current) for _ in range(101)]
        return original_get_list(path)

    monkeypatch.setattr(client, "get_list", invalid_inventory)
    event_file = tmp_path / "inventory.json"
    event_file.write_text(
        json.dumps({"repository": {"full_name": REPOSITORY, "default_branch": "main"}}),
        encoding="utf-8",
    )
    for key, value in {
        "GITHUB_EVENT_PATH": str(event_file),
        "GITHUB_REPOSITORY": REPOSITORY,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_TOKEN": "synthetic-not-a-token",
        "GITHUB_EVENT_NAME": "schedule",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(
        review,
        "GitHub",
        lambda token: client.publisher if token == "synthetic-command-token" else client,
    )
    assert review.main() == 1
    assert client.provider_commands() == []
    assert "PRIVATE-INVENTORY-SENTINEL" not in capsys.readouterr().out


def test_duplicate_command_consumption_requires_current_authority():
    """Revoked write access cannot acknowledge a command into the durable inbox watermark."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.command = client.comment("/oep-reviewer review", "developer", "User")
    client.permission = "read"
    with pytest.raises(VerificationError, match="permission"):
        client.run(explicit=True)
    assert client.state()["consumed"] < client.command["id"]
    assert client.provider_commands() == ["@coderabbitai rate limit"]


@pytest.mark.parametrize("answer", [AVAILABLE, LIMITED])
def test_delayed_quota_reply_requests_fresh_capacity_before_any_review(answer):
    """A delayed scheduler rechecks old genuine quota instead of blocking or spending stale capacity."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(answer)
    client.run(minutes=20)
    assert client.state()["phase"] == "quota"
    assert client.provider_commands() == ["@coderabbitai rate limit", "@coderabbitai rate limit"]
    client.reply(AVAILABLE)
    client.run(minutes=20)
    assert client.provider_commands()[-1] == "@coderabbitai review"


def test_repeated_stale_quota_rechecks_keep_the_original_query_budget():
    """Repeated scheduler delays cannot create an unlimited sequence of availability requests."""
    client = GitHubEvidence()
    client.run(explicit=True)
    for attempt in range(1, 9):
        client.reply(AVAILABLE)
        client.run(minutes=attempt * 20)
    assert client.provider_commands() == ["@coderabbitai rate limit"] * 8
    assert client.state()["phase"] == "blocked"


@pytest.mark.parametrize("answer", [AVAILABLE, LIMITED])
def test_stale_quota_does_not_requery_while_a_provider_is_active(answer):
    """Delayed evidence cannot start another command while a genuine provider check remains active."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(answer)
    client.checks.append(
        {
            "id": 20,
            "name": "CodeRabbit",
            "head_sha": HEAD,
            "app": {"id": 347564},
            "status": "in_progress",
            "conclusion": None,
        }
    )
    client.run(minutes=20)
    assert client.state()["phase"] == "quota"
    assert client.state()["resume"] is None
    assert client.provider_commands() == ["@coderabbitai rate limit"]


@pytest.mark.parametrize("with_actual_limit", [False, True])
def test_review_acknowledgement_is_not_quota_or_silent_feedback_disposition(with_actual_limit):
    """An acknowledgement keeps an active review pending and cannot be silently discarded by a quota reply."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(AVAILABLE)
    client.run()
    client.reply(
        "<!-- This is an auto-generated reply by CodeRabbit -->\nReview triggered. Actions performed: Incremental review."
    )
    if with_actual_limit:
        client.reply(LIMITED)
        client.run()
        assert client.state()["phase"] == "blocked"
        assert client.provider_commands() == ["@coderabbitai rate limit", "@coderabbitai review"]
    else:
        client.checks.append(
            {
                "id": 20,
                "name": "CodeRabbit",
                "head_sha": HEAD,
                "app": {"id": 347564},
                "status": "in_progress",
                "conclusion": None,
            }
        )
        client.run(minutes=20)
        assert client.state()["phase"] == "coderabbit"
        assert client.provider_commands() == ["@coderabbitai rate limit", "@coderabbitai review"]


@pytest.mark.parametrize(
    "mutation,path",
    [
        ("add", ("data",)),
        ("add", ("data", "addComment")),
        ("add", ("data", "addComment", "commentEdge")),
        ("add", ("data", "addComment", "commentEdge", "node")),
        ("update", ("data",)),
        ("update", ("data", "updateIssueComment")),
        ("update", ("data", "updateIssueComment", "issueComment")),
    ],
)
@pytest.mark.parametrize("with_errors", [True, False])
def test_nullable_mutation_payload_uses_canonical_verification_failure(
    monkeypatch, mutation, path, with_errors
):
    """Every nullable GraphQL mutation level fails through VerificationError rather than AttributeError."""
    client = GitHubEvidence()
    client.run(explicit=True)
    payload = {"errors": [{"message": "PRIVATE-NULL-GRAPHQL-SENTINEL"}]} if with_errors else {}
    parent = payload
    for field in path[:-1]:
        parent[field] = {}
        parent = parent[field]
    parent[path[-1]] = None
    monkeypatch.setattr(client, "post", lambda *args, **kwargs: payload)
    with pytest.raises(VerificationError) as captured:
        if mutation == "add":
            review.add_comment("PR_12", "Synthetic command", "synthetic-key", client)
        else:
            review.save_state(client.state(), "PR_12", client)
    assert "PRIVATE-NULL-GRAPHQL-SENTINEL" not in str(captured.value)


@pytest.mark.parametrize(
    "pending_user",
    ["revoked", "developer"],
    ids=["unrelated-denied-user", "original-requester-revoked"],
)
def test_denied_duplicate_and_original_requester_revocation_have_distinct_effects(
    monkeypatch, pending_user
):
    """Denied duplicates stay unconsumed, and an original writer's revoked authority blocks new sends."""
    client = GitHubEvidence()
    client.run(explicit=True)
    original_consumed = client.state()["consumed"]
    client.reply(AVAILABLE)
    client.comment("/oep-reviewer review", pending_user, "User")
    original_get = client.get

    def revoked_permission(path):
        """Simulate permission revoked after an earlier request or from a different participant."""
        if path.endswith(f"/collaborators/{pending_user}/permission"):
            return {"permission": "read"}
        return original_get(path)

    monkeypatch.setattr(client, "get", revoked_permission)
    client.run()
    assert client.state()["consumed"] == original_consumed
    if pending_user == "developer":
        assert client.state()["phase"] == "blocked"
        assert client.provider_commands() == ["@coderabbitai rate limit"]
    else:
        assert client.state()["phase"] == "coderabbit"
        assert client.provider_commands() == ["@coderabbitai rate limit", "@coderabbitai review"]


@pytest.mark.parametrize("own_author", [False, True])
def test_repeated_denied_requests_have_bounded_scan_cost(monkeypatch, own_author):
    """Denied duplicates cost one lookup per scan while eligible active work still advances."""
    observed_counts = []
    for duplicate_count in (1, 100):
        client = GitHubEvidence()
        if own_author:
            client.current["user"] = deepcopy(client.command["user"])
            client.permission = "read"
        client.run(explicit=True)
        original_consumed = client.state()["consumed"]
        client.reply(AVAILABLE)
        for _ in range(duplicate_count):
            denied = client.comment("/oep-reviewer review", "denied", "User")
            denied["user"]["id"] = 2002
        original_get = client.get

        def denied_permission(path, original_get=original_get):
            """Record real API work while denying the unrelated repeated participant."""
            result = original_get(path)
            return {"permission": "read"} if "/denied/permission" in path else result

        monkeypatch.setattr(client, "get", denied_permission)
        client.calls.clear()
        client.run()
        denied_path = f"repos/{REPOSITORY}/collaborators/denied/permission"
        pull_path = f"repos/{REPOSITORY}/pulls/12"
        assert client.calls.count(("GET", denied_path)) == 1
        observed_counts.append(client.calls.count(("GET", pull_path)))
        assert client.state()["consumed"] == original_consumed
        assert client.state()["phase"] == "coderabbit"
        assert client.provider_commands() == ["@coderabbitai rate limit", "@coderabbitai review"]

        client.calls.clear()
        client.run()
        assert client.calls.count(("GET", denied_path)) == 1
    assert observed_counts[0] == observed_counts[1]


def test_next_inbox_scan_reads_changed_permissions():
    """A denial from the previous scan cannot hide newly granted write authority."""
    client = GitHubEvidence()
    client.permission = "read"
    for _ in range(100):
        client.comment("/oep-reviewer review", "developer", "User")
    client.calls.clear()
    client.run()
    assert client.state() is None
    assert client.calls.count(("GET", f"repos/{REPOSITORY}/pulls/12")) == 1
    assert (
        client.calls.count(("GET", f"repos/{REPOSITORY}/collaborators/developer/permission")) == 1
    )
    client.permission = "write"
    client.run()
    assert client.state()["request"] == client.command["id"] + 100
    assert client.provider_commands() == ["@coderabbitai rate limit"]


def test_discovery_permission_does_not_authorize_later_publication(monkeypatch):
    """Revocation after inbox discovery blocks the live publication authorization check."""
    client = GitHubEvidence()
    original_get = client.get
    permission_reads = 0

    def revoked_after_discovery(path):
        """Allow discovery once and deny every later requester authorization."""
        nonlocal permission_reads
        result = original_get(path)
        if "/developer/permission" in path:
            permission_reads += 1
            return {"permission": "write" if permission_reads == 1 else "read"}
        return result

    monkeypatch.setattr(client, "get", revoked_after_discovery)
    with pytest.raises(VerificationError):
        client.run()
    assert permission_reads == 2
    assert client.provider_commands() == []


def test_unauthorized_newest_command_does_not_hide_an_older_authorized_request(monkeypatch):
    """The pending inbox selects the newest authorized command instead of starving older valid work."""
    client = GitHubEvidence()
    original_request = client.command["id"]
    client.comment("/oep-reviewer review", "revoked", "User")
    original_get = client.get

    def revoked_permission(path):
        """Deny only the newer unauthorized participant while preserving the original writer."""
        if path.endswith("/collaborators/revoked/permission"):
            return {"permission": "read"}
        return original_get(path)

    monkeypatch.setattr(client, "get", revoked_permission)
    client.run()
    assert client.state()["request"] == client.state()["consumed"] == original_request
    assert client.provider_commands() == ["@coderabbitai rate limit"]


def test_pending_permission_api_failure_does_not_advance_or_consume(monkeypatch):
    """Permission transport failure is not treated as a known authorization denial."""
    client = GitHubEvidence()
    client.run(explicit=True)
    original_consumed = client.state()["consumed"]
    client.reply(AVAILABLE)
    client.comment("/oep-reviewer review", "revoked", "User")
    original_get = client.get

    def unavailable_permission(path):
        """Fail the live permission lookup without granting or denying repository authority."""
        if path.endswith("/collaborators/revoked/permission"):
            raise VerificationError("PRIVATE-PERMISSION-TRANSPORT-SENTINEL")
        return original_get(path)

    monkeypatch.setattr(client, "get", unavailable_permission)
    with pytest.raises(VerificationError):
        client.run()
    assert client.state()["consumed"] == original_consumed
    assert client.provider_commands() == ["@coderabbitai rate limit"]


def _targets_first_sweep_review(variables):
    """Match the independent first PR by number, subject or exact stored head."""
    return (
        variables.get("number") == 11
        or variables.get("subject") == "PR_11"
        or '"head": "' + "4" * 40 + '"' in variables.get("body", "")
    )


@pytest.mark.parametrize("mutation", ["add", "update", "null-author-recovery"])
def test_one_pr_metadata_failure_or_recovery_does_not_starve_the_next_pr(
    tmp_path, monkeypatch, capsys, mutation
):
    """A failed mutation or recovered null-author outbox cannot prevent the next PR from proceeding."""
    bad = GitHubEvidence()
    bad.current.update(number=11, node_id="PR_11")
    bad.current["head"]["sha"] = "4" * 40
    for check in bad.checks:
        check["head_sha"] = "4" * 40
    good = GitHubEvidence()
    if mutation == "null-author-recovery":
        bad.lose_response = True
        with pytest.raises(VerificationError):
            review.process_pr(
                review.ProcessRequest(REPOSITORY, 11, bad, NOW, bad.command["id"], bad.publisher)
            )
        bad.lose_response = False
        bad.comment("A deleted account's ordinary comment")["user"] = None

    class RoutedEvidence:
        """Route actual controller metadata and mutations to two independent synthetic PRs."""

        def get(self, path):
            """Read the selected PR while sharing repository permission and main metadata."""
            selected = bad if "/pulls/11" in path or "4" * 40 in path else good
            return selected.get(path)

        def get_list(self, path):
            """Keep the broken PR first in the live inventory and preserve each comment history."""
            if "/pulls?state=open" in path:
                return [deepcopy(bad.current), deepcopy(good.current)]
            return (bad if "/pulls/11/" in path or "/issues/11/" in path else good).get_list(path)

        def post(self, path, payload):
            """Return nullable data after the selected first-PR mutation has actually been stored."""
            variables = payload["variables"]
            selected = bad if _targets_first_sweep_review(variables) else good
            response = selected.post(path, payload)
            affected_operation = {"add": "addComment", "update": "updateIssueComment"}.get(mutation)
            if selected is bad and affected_operation and affected_operation in payload["query"]:
                return {"data": None, "errors": [{"message": "PRIVATE-NULL-SWEEP-SENTINEL"}]}
            return response

    event_file = tmp_path / "null-sweep.json"
    event_file.write_text(
        json.dumps({"repository": {"full_name": REPOSITORY, "default_branch": "main"}}),
        encoding="utf-8",
    )
    for key, value in {
        "GITHUB_EVENT_PATH": str(event_file),
        "GITHUB_REPOSITORY": REPOSITORY,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_TOKEN": "synthetic-not-a-token",
        "GITHUB_EVENT_NAME": "schedule",
    }.items():
        monkeypatch.setenv(key, value)

    class RoutedPublisher:
        """Publish each command with the same user while retaining independent PR storage."""

        def get(self, path):
            """Read the shared user credential identity."""
            return good.publisher.get(path)

        def post(self, path, payload):
            """Dispatch provider commands to their fixed subject without permitting status writes."""
            selected = bad if payload["variables"]["subject"] == "PR_11" else good
            return selected.publisher.post(path, payload)

    monkeypatch.setattr(
        review,
        "GitHub",
        lambda token: RoutedPublisher() if token == "synthetic-command-token" else RoutedEvidence(),
    )
    if mutation == "null-author-recovery":
        assert review.main() == 0
        assert bad.provider_commands() == ["@coderabbitai rate limit"]
        assert bad.state()["phase"] == "quota"
    else:
        assert review.main() == 1
        assert bad.provider_commands() == []
    assert good.provider_commands() == ["@coderabbitai rate limit"]
    assert "PRIVATE-NULL-SWEEP-SENTINEL" not in capsys.readouterr().out


@pytest.mark.parametrize("quota", ["stale", "fresh-limit", "none"])
@pytest.mark.parametrize("minutes", [119, 120, 121])
def test_active_review_always_respects_original_completion_deadline(quota, minutes):
    """Quota early returns cannot extend an unfinished review beyond its two-hour completion budget."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(AVAILABLE)
    client.run()
    client.checks.append(
        {
            "id": 20,
            "name": "CodeRabbit",
            "head_sha": HEAD,
            "app": {"id": 347564},
            "status": "in_progress",
            "conclusion": None,
        }
    )
    if quota == "stale":
        client.reply(LIMITED)
    elif quota == "fresh-limit":
        client.now = NOW + timedelta(minutes=minutes)
        client.reply(LIMITED)
    client.run(minutes=minutes)
    assert client.state()["phase"] == ("blocked" if minutes > 120 else "coderabbit")
    assert client.provider_commands() == ["@coderabbitai rate limit", "@coderabbitai review"]
    assert client.checks[-1]["status"] == "in_progress"
    if minutes > 120:
        assert "Inspect" in client.state()["message"]


@pytest.mark.parametrize("quota", ["stale", "fresh-limit", "none"])
def test_substantive_completion_has_priority_over_expired_review_budget(quota):
    """A genuinely completed current-head review remains accepted before deadline failure handling."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(AVAILABLE)
    client.run()
    if quota == "stale":
        client.reply(LIMITED)
    elif quota == "fresh-limit":
        client.now = NOW + timedelta(minutes=121)
        client.reply(LIMITED)
    client.checks.append(
        {
            "id": 20,
            "name": "CodeRabbit",
            "head_sha": HEAD,
            "app": {"id": 347564},
            "status": "completed",
            "conclusion": "success",
            "output": {
                "title": "Finished",
                "summary": (
                    "Result: Success - Review completed\n\n"
                    "| Prepare review scope | Completed | 1s |\n"
                    "| Prepare repository workspace | Completed | 1s |\n"
                    "| Run analysis checks | Completed | 1s |\n"
                    "| Generate review feedback | Completed | 1s |\n"
                    "| Publish review results | Completed | 1s |\n"
                ),
            },
        }
    )
    client.run(minutes=121)
    assert client.state()["phase"] == "complete"
    assert client.provider_commands() == ["@coderabbitai rate limit", "@coderabbitai review"]


def test_reviewer_slash_command_starts_only_the_explicit_request():
    """The application slash command starts quota selection without mentioning a GitHub user."""
    client = GitHubEvidence()
    client.command["body"] = "/oep-reviewer review"
    client.run(explicit=True)
    assert client.provider_commands() == ["@coderabbitai rate limit"]


@pytest.mark.parametrize("body", ["@oep review", "/oep review", "@oep-reviewer review"])
def test_legacy_and_mention_commands_never_start_from_history(body):
    """Historical mentions and superseded names cannot create a request during a later sweep."""
    client = GitHubEvidence()
    client.command["body"] = body
    client.run()
    assert client.provider_commands() == []
    assert client.state() is None


def test_blocked_historical_request_stays_inert_after_command_rename():
    """Renaming the trigger never revives a blocked request or rewrites its original comment."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.run(minutes=16)
    assert client.state()["phase"] == "blocked"
    client.command["body"] = "@oep review"
    original_comments = deepcopy(client.comments)
    client.run(minutes=17)
    assert client.comments == original_comments
    assert client.state()["phase"] == "blocked"
    assert client.provider_commands() == ["@coderabbitai rate limit"]


def test_status_comment_identifies_oep_with_its_existing_logo():
    """The durable status presents the OEP logo and readable ownership without raw provider text."""
    client = GitHubEvidence()
    client.run(explicit=True)
    statuses = [row for row in client.comments if row["body"].startswith("<!-- oep-review-state:")]
    assert len(statuses) == 1
    heading = statuses[0]["body"].splitlines()[1]
    assert heading == (
        '## <img src="https://raw.githubusercontent.com/patrickvorgers/open-energy-planner/'
        "39f6ee5f559df8a5b493884fd3b5a4ce93394188/"
        'custom_components/open_energy_planner/brand/icon.png" '
        'alt="OEP logo" width="24" height="24"> OEP review'
    )
    assert "Status: Quota" in statuses[0]["body"]
    assert client.state()["phase"] == "quota"


def test_provider_commands_use_the_user_while_status_remains_bot_owned():
    """Separate credentials publish provider commands and durable controller status under distinct authors."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(AVAILABLE)
    client.run()
    commands = [row for row in client.comments if row["body"].startswith("@coderabbitai")]
    statuses = [row for row in client.comments if row["body"].startswith("<!-- oep-review-state:")]
    assert [row["body"].splitlines()[0] for row in commands] == [
        "@coderabbitai rate limit",
        "@coderabbitai review",
    ]
    assert all(row["user"]["type"] == "User" and row["user"]["id"] == 4242 for row in commands)
    assert all(row["user"]["type"] == "Bot" and row["user"]["id"] == 41898282 for row in statuses)
    assert client.state()["publisher_id"] == 4242


@pytest.mark.parametrize(
    "user",
    [
        {"type": "Bot", "login": "github-actions", "id": 41898282},
        {"type": "User", "login": "review-publisher", "id": True},
        {"type": "User", "login": "review-publisher", "id": 0},
        {"type": "User", "login": "invalid/name", "id": 4242},
    ],
)
def test_invalid_command_account_never_falls_back_to_the_workflow_bot(user):
    """A bot or malformed account blocks the request before any provider command is published."""
    client = GitHubEvidence()
    client.publisher.user = user
    with pytest.raises(review.CommandAccountError):
        client.run(explicit=True)
    assert client.provider_commands() == []
    assert client.state()["phase"] == "blocked"
    assert "OEP_REVIEW_COMMAND_TOKEN" in client.state()["message"]


@pytest.mark.parametrize("publisher", [None, "metadata"])
def test_missing_or_reused_metadata_credential_cannot_send_provider_commands(publisher):
    """An absent command credential never causes a fallback to the metadata credential."""
    client = GitHubEvidence()
    client.publisher = client if publisher == "metadata" else None
    with pytest.raises(review.CommandAccountError):
        client.run(explicit=True)
    assert client.provider_commands() == []
    assert client.state()["phase"] == "blocked"


def test_command_account_must_retain_live_repository_write_access():
    """A publisher without repository write authority cannot use an otherwise authorized request."""
    client = GitHubEvidence()
    original_get = client.get

    def permissions(path):
        """Retain requester authority while denying the separate publisher's repository access."""
        if path.endswith("/collaborators/review-publisher/permission"):
            return {"permission": "read"}
        return original_get(path)

    client.get = permissions
    with pytest.raises(review.CommandAccountError):
        client.run(explicit=True)
    assert client.provider_commands() == []


def test_rotating_to_another_user_cannot_continue_an_existing_request():
    """Changing the configured account blocks rather than switching sender during a durable request."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(AVAILABLE)
    client.publisher.user = {"type": "User", "login": "another-writer", "id": 5252}
    client.run()
    assert client.provider_commands() == ["@coderabbitai rate limit"]
    assert client.state()["phase"] == "blocked"
    assert "OEP_REVIEW_COMMAND_TOKEN" in client.state()["message"]


def test_failed_user_identity_read_hides_private_details_and_publishes_no_command():
    """Credential lookup failure produces owned recovery advice without copying private error values."""
    client = GitHubEvidence()

    def unavailable(path):
        """Simulate a failed credential lookup without allowing a publication attempt."""
        raise VerificationError("PRIVATE-PUBLISHER-SENTINEL")

    client.publisher.get = unavailable
    with pytest.raises(review.CommandAccountError) as error:
        client.run(explicit=True)
    assert "PRIVATE-PUBLISHER-SENTINEL" not in str(error.value)
    assert "PRIVATE-PUBLISHER-SENTINEL" not in json.dumps(client.comments)
    assert client.provider_commands() == []


def test_outbox_recovery_rejects_a_marker_from_another_user():
    """Only the authenticated command account can supply a lost-response publication receipt."""
    client = GitHubEvidence()
    client.lose_response = True
    with pytest.raises(VerificationError):
        client.run(explicit=True)
    command = next(row for row in client.comments if row["body"].startswith("@coderabbitai"))
    command["user"] = {"type": "User", "login": "another-writer", "id": 5252}
    client.lose_response = False
    client.run()
    assert client.provider_commands() == ["@coderabbitai rate limit"]
    assert client.state()["phase"] == "blocked"


def test_outbox_recovery_blocks_two_receipts_from_the_same_publisher():
    """Two authentic receipts for one outbox marker cannot establish a unique publication."""
    client = GitHubEvidence()
    client.lose_response = True
    with pytest.raises(VerificationError):
        client.run(explicit=True)
    command = next(row for row in client.comments if row["body"].startswith("@coderabbitai"))
    duplicate = client.comment(command["body"], login=command["user"]["login"], kind="User")
    duplicate["user"] = deepcopy(command["user"])
    before = client.provider_commands()

    client.lose_response = False
    assert (
        review.process_pr(
            review.ProcessRequest(REPOSITORY, 12, client, NOW, publisher=client.publisher)
        )
        is False
    )
    assert client.state()["phase"] == "blocked"
    assert before == ["@coderabbitai rate limit", "@coderabbitai rate limit"]
    assert client.provider_commands() == before


def test_missing_secret_at_real_entrypoint_records_blocked_without_using_bot_token(
    tmp_path, monkeypatch
):
    """The actual workflow entrypoint exposes missing command setup and never publishes as its bot."""
    client = GitHubEvidence()
    event_file = tmp_path / "missing-secret.json"
    event_file.write_text(
        json.dumps(
            {
                "repository": {"full_name": REPOSITORY, "default_branch": "main"},
                "action": "created",
                "issue": {"number": 12, "pull_request": {"url": "synthetic"}},
                "comment": client.command,
            }
        ),
        encoding="utf-8",
    )
    for key, value in {
        "GITHUB_EVENT_PATH": str(event_file),
        "GITHUB_REPOSITORY": REPOSITORY,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_TOKEN": "synthetic-metadata-token",
        "GITHUB_EVENT_NAME": "issue_comment",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("OEP_REVIEW_COMMAND_TOKEN")
    monkeypatch.setattr(review, "GitHub", lambda token: client)
    assert review.main() == 1
    assert client.state()["phase"] == "blocked"
    assert "OEP_REVIEW_COMMAND_TOKEN" in client.state()["message"]
    assert client.provider_commands() == []


def test_legacy_bot_request_cannot_automatically_adopt_the_user_credential():
    """An active old bot-owned publication cannot change its account when new credentials appear."""
    client = GitHubEvidence()
    client.run(explicit=True)
    state = client.state()
    del state["publisher_id"]
    review.save_state(state, "PR_12", client)
    command = next(row for row in client.comments if row["body"].startswith("@coderabbitai"))
    command["user"] = {"type": "Bot", "login": "github-actions[bot]", "id": 41898282}
    client.reply(AVAILABLE)
    client.run()
    assert client.state()["phase"] == "blocked"
    assert client.provider_commands() == ["@coderabbitai rate limit"]


def test_upstream_pr_author_without_write_can_request_review_of_own_fork_contribution():
    """A real PR author may request review of a fork contribution submitted to the upstream repo."""
    client = GitHubEvidence()
    client.current["user"] = {"type": "User", "login": "developer", "id": 99}
    client.current["head"]["repo"]["full_name"] = "contributor/oep-fork"
    client.command["author_association"] = "NONE"
    client.permission = "read"
    assert review.requester_authorized(REPOSITORY, 12, client.command, client)


@pytest.mark.parametrize("explicit", [True, False])
def test_fork_author_can_start_and_resume_an_upstream_review_without_write(explicit):
    """The PR author is found in both direct events and the durable inbox without association privileges."""
    client = GitHubEvidence()
    client.current["user"] = {"type": "User", "login": "developer", "id": 99}
    client.current["head"]["repo"]["full_name"] = "contributor/oep-fork"
    client.command["author_association"] = "FIRST_TIMER"
    client.permission = "read"
    client.run(explicit=explicit)
    client.reply(AVAILABLE)
    client.run()
    assert client.provider_commands() == ["@coderabbitai rate limit", "@coderabbitai review"]
    assert client.state()["publisher_id"] == 4242


@pytest.mark.parametrize("evidence", ["missing", "actions-job", "other-head", "pending"])
def test_fork_review_requires_successful_code_scanning_on_its_head(evidence):
    """Only a completed, same-head check from the GitHub code scanning app admits a fork review."""
    client = GitHubEvidence()
    client.current["user"] = {"type": "User", "login": "developer", "id": 99}
    client.current["head"]["repo"]["full_name"] = "contributor/oep-fork"
    client.command["author_association"] = "FIRST_TIMER"
    client.permission = "read"
    codeql = next(row for row in client.checks if row["name"] == "CodeQL")
    if evidence == "missing":
        client.checks.remove(codeql)
    elif evidence == "actions-job":
        codeql["app"] = {"id": 15368}
    elif evidence == "other-head":
        codeql["head_sha"] = "c" * 40
    else:
        codeql.update(status="in_progress", conclusion=None)

    with pytest.raises(VerificationError):
        client.run(explicit=True)
    assert client.state()["phase"] == "blocked"
    assert client.provider_commands() == []


@pytest.mark.parametrize("permission", ["admin", "maintain", "write"])
def test_upstream_writers_can_request_review_for_another_author(permission):
    """Each documented upstream writer role may review a PR belonging to another GitHub user."""
    client = GitHubEvidence()
    client.permission = permission
    client.command["author_association"] = "NONE"
    assert client.current["user"]["id"] != client.command["user"]["id"]
    client.run(explicit=True)
    assert client.provider_commands() == ["@coderabbitai rate limit"]


@pytest.mark.parametrize("association", ["OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR"])
def test_forged_association_does_not_authorize_another_users_pr(association):
    """Repository-looking comment associations cannot replace live authorship or write authority."""
    client = GitHubEvidence()
    client.permission = "read"
    client.command["author_association"] = association
    client.run()
    assert client.provider_commands() == []
    assert client.state() is None


@pytest.mark.parametrize(
    "user",
    [
        {"type": "Bot", "login": "developer", "id": 1001},
        {"type": "User", "login": "developer", "id": True},
        {"type": "User", "login": "developer", "id": 0},
        {"type": "User", "login": "developer", "id": -1},
        {"type": "User", "login": "developer"},
        {"type": "User", "login": "bad/name", "id": 1001},
        None,
    ],
)
def test_malformed_or_bot_requester_cannot_claim_the_author_identity(user):
    """Only a positive numeric GitHub User ID can exercise the own-PR authorization path."""
    client = GitHubEvidence()
    client.command["user"] = user
    assert not review.requester_authorized(REPOSITORY, 12, client.command, client)
    assert client.provider_commands() == []


@pytest.mark.parametrize(
    "base",
    [
        {"repo": {"full_name": "contributor/oep-fork"}, "ref": "main"},
        {"repo": {"full_name": "other/upstream"}, "ref": "main"},
        {"repo": {"full_name": "patrickvorgers/open-energy-planner"}, "ref": "feature"},
        {"repo": None, "ref": "main"},
        None,
    ],
)
def test_even_a_writer_cannot_authorize_a_fork_hosted_or_wrong_target_pr(base):
    """The target repository and branch guard applies before either author or writer privileges."""
    client = GitHubEvidence()
    client.current["base"] = base
    assert not review.requester_authorized(REPOSITORY, 12, client.command, client)
    assert client.provider_commands() == []


def test_fork_repository_context_cannot_authorize_even_the_matching_pr_author():
    """A PR hosted inside a fork cannot borrow the upstream authorization or publisher credential."""
    client = GitHubEvidence()
    client.current["user"] = deepcopy(client.command["user"])
    assert not review.requester_authorized("contributor/oep-fork", 12, client.command, client)
    assert client.calls == []


def test_own_pr_permission_never_relaxes_the_publisher_write_requirement():
    """Being the PR author cannot authorize a read-only publishing account."""
    client = GitHubEvidence()
    client.current["user"] = deepcopy(client.publisher.user)
    original_get = client.get

    def publisher_read_only(path):
        """Keep the requester authorized while denying write permission to the PR author publisher."""
        if path.endswith("/collaborators/review-publisher/permission"):
            return {"permission": "read"}
        return original_get(path)

    client.get = publisher_read_only
    with pytest.raises(review.CommandAccountError):
        client.run(explicit=True)
    assert client.provider_commands() == []


def test_lost_response_recovery_rechecks_original_writer_before_another_command():
    """Reconciling an existing publication cannot authorize a new review after requester revocation."""
    client = GitHubEvidence()
    client.lose_response = True
    with pytest.raises(VerificationError):
        client.run(explicit=True)
    client.lose_response = False
    client.permission = "read"
    client.reply(AVAILABLE)
    client.run()
    assert client.state()["phase"] == "blocked"
    assert client.provider_commands() == ["@coderabbitai rate limit"]


def test_deleted_original_request_cannot_authorize_another_provider_command():
    """A removed request is unavailable authority even when its old quota publication remains."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(AVAILABLE)
    client.comments.remove(client.command)
    client.run()
    assert client.state()["phase"] == "blocked"
    assert client.provider_commands() == ["@coderabbitai rate limit"]


def test_matching_author_name_with_a_different_numeric_id_is_not_ownership():
    """A matching display login does not replace the live PR author's numeric GitHub identity."""
    client = GitHubEvidence()
    client.current["user"] = {"type": "User", "login": "developer", "id": 1001}
    client.permission = "read"
    assert not review.requester_authorized(REPOSITORY, 12, client.command, client)


def test_entrypoint_refuses_a_fork_hosted_workflow_before_accessing_credentials(
    tmp_path, monkeypatch
):
    """A cloned main workflow cannot acquire the upstream credential path in another repository."""
    event_file = tmp_path / "fork-context.json"
    event_file.write_text(
        json.dumps({"repository": {"full_name": "contributor/oep-fork", "default_branch": "main"}}),
        encoding="utf-8",
    )
    for key, value in {
        "GITHUB_EVENT_PATH": str(event_file),
        "GITHUB_REPOSITORY": "contributor/oep-fork",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_EVENT_NAME": "schedule",
    }.items():
        monkeypatch.setenv(key, value)
    credentials = []

    def forbidden_credential(token):
        """Record any attempt to create an API client in the rejected repository context."""
        credentials.append(token)
        raise AssertionError("A fork workflow must not initialize credentials")

    monkeypatch.setattr(review, "GitHub", forbidden_credential)
    assert review.main() == 1
    assert credentials == []


@pytest.mark.parametrize("user", [None, {}, {"type": "User", "login": "deleted-user", "id": None}])
def test_unavailable_comment_author_cannot_break_pending_inbox_discovery(user):
    """Deleted or malformed comment authors are ignored without authorizing or crashing a sweep."""
    client = GitHubEvidence()
    client.command["user"] = user
    client.run()
    assert client.provider_commands() == []
    assert client.state() is None


@pytest.mark.parametrize(
    "published", [True, False], ids=["recover-user-receipt", "block-missing-receipt"]
)
def test_null_author_outbox_recovery_preserves_identity_and_never_duplicates(published):
    """A deleted unrelated author cannot crash reconciliation or authorize a duplicate publication."""
    client = GitHubEvidence()
    client.lose_response = published
    client.fail_before_send = not published
    with pytest.raises(VerificationError):
        client.run(explicit=True)
    client.lose_response = False
    client.fail_before_send = False
    client.comment("Ordinary comment from an unavailable account")["user"] = None
    client.run()
    assert client.state()["publisher_id"] == 4242
    assert client.state()["phase"] == ("quota" if published else "blocked")
    assert client.provider_commands() == (["@coderabbitai rate limit"] if published else [])
    client.run()
    assert client.provider_commands() == (["@coderabbitai rate limit"] if published else [])


@pytest.mark.parametrize("failure", ["revoked", "deleted", "unavailable"])
def test_original_requester_failure_explains_the_public_status_without_private_data(failure):
    """A lost request or requester authority points users to authorization rather than provider quota."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(AVAILABLE)
    if failure == "revoked":
        client.permission = "read"
    elif failure == "deleted":
        client.comments.remove(client.command)
    else:
        original_get = client.get

        def unavailable_permission(path):
            """Simulate a failed requester permission read with a private provider error."""
            if path.endswith("/collaborators/developer/permission"):
                raise VerificationError("PRIVATE-REQUESTER-SENTINEL")
            return original_get(path)

        client.get = unavailable_permission
    client.run()
    assert client.state()["phase"] == "blocked"
    statuses = [
        row["body"] for row in client.comments if row["body"].startswith("<!-- oep-review-state:")
    ]
    assert "Check the request comment" in statuses[-1]
    assert "requester" in statuses[-1]
    assert "CodeRabbit availability could not be verified" not in statuses[-1]
    assert "PRIVATE-REQUESTER-SENTINEL" not in json.dumps(client.comments)
    assert client.provider_commands() == ["@coderabbitai rate limit"]


@pytest.mark.parametrize("failure", ["revoked", "deleted"])
def test_requester_failure_during_start_uses_authority_recovery_advice(failure):
    """A request withdrawn after its first status is created gets authorization-specific advice."""
    client = GitHubEvidence()
    original_post = client.post

    def withdraw_after_initial_status(path, payload):
        """Change the original request once its initial durable status has actually been written."""
        result = original_post(path, payload)
        if payload["query"] == review.ADD_COMMENT and payload["variables"]["body"].startswith(
            "<!-- oep-review-state:"
        ):
            if failure == "revoked":
                client.permission = "read"
            else:
                client.comments.remove(client.command)
        return result

    client.post = withdraw_after_initial_status
    with pytest.raises(review.RequesterAuthorityError):
        client.run(explicit=True)
    assert client.state()["phase"] == "blocked"
    statuses = [
        row["body"] for row in client.comments if row["body"].startswith("<!-- oep-review-state:")
    ]
    assert "Check the request comment" in statuses[-1]
    assert "PR authorship or repository write access" in statuses[-1]
    assert "CodeRabbit availability could not be verified" not in statuses[-1]
    assert client.provider_commands() == []


@pytest.mark.parametrize("provider", ["greptile", "codex"])
def test_published_exact_head_review_stops_the_chain_even_with_findings(provider):
    """Provider completion stops dispatch while unresolved findings keep candidate admission separate."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(LIMITED)
    client.run()
    if provider == "codex":
        client.greptile_timeout()
        client.kody_result("failure", "Code Review Failed")
        client.run()
    comment = client.published_result(provider)
    if provider == "codex":
        comment["body"] = (
            comment["body"]
            .replace('"has_any_findings":false', '"has_any_findings":true')
            .replace('"has_unresolved_findings":false', '"has_unresolved_findings":true')
        )
    client.unresolved = True
    commands = client.provider_commands()
    client.run()
    client.run(minutes=180)
    assert client.state()["phase"] == "complete"
    assert client.provider_commands() == commands
    assert client.current["draft"] is True
    assert client.unresolved


def test_greptile_check_waits_for_exact_head_summary_publication():
    """A success check that arrives before its summary cannot complete or prematurely block the request."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(LIMITED)
    client.run()
    comment = client.published_result("greptile")
    client.comments.remove(comment)
    client.run(minutes=1)
    assert client.state()["phase"] == "greptile"
    client.comments.append(comment)
    client.run(minutes=2)
    assert client.state()["phase"] == "complete"


def greptile_requested(client):
    """Reach the actual Greptile command through a confirmed CodeRabbit quota limit."""
    client.run(explicit=True)
    client.reply(LIMITED)
    client.run()


@pytest.mark.parametrize("lose_response", [False, True])
def test_greptile_credit_refusal_prefers_kody_and_recovers_its_receipt(lose_response):
    """Keep the one-shot Kody fallback across publication recovery and later technical failure."""
    client = GitHubEvidence()
    greptile_requested(client)
    client.greptile_credit_denial()
    if lose_response:
        client.lose_response = True
        with pytest.raises(VerificationError, match="response loss"):
            client.run()
        client.lose_response = False
    client.run()
    assert client.state()["phase"] == "kody"
    assert client.provider_commands() == [
        "@coderabbitai rate limit",
        "@greptileai review this draft",
        "@kody start-review",
    ]
    client.kody_result("failure", "Code Review Failed")
    client.run()
    assert client.state()["phase"] == "codex"
    assert "greptile_credit" not in client.state()
    assert client.provider_commands()[-1] == "@codex review"


def test_greptile_timeout_skips_paused_kody(monkeypatch):
    """Kody's pause leaves the initial Greptile request eligible."""
    monkeypatch.setenv("OEP_KODY_PAUSED", "true")
    client = GitHubEvidence()
    greptile_requested(client)
    client.greptile_timeout()
    assert client.state()["phase"] == "codex"
    assert client.provider_commands() == [
        "@coderabbitai rate limit",
        "@greptileai review this draft",
        "@codex review",
    ]


@pytest.mark.parametrize("pause", [None, "false", "true"])
@pytest.mark.parametrize("outcome", ["quota", "timeout"])
@pytest.mark.parametrize("kody_paused", [False, True])
def test_greptile_pause_routes_only_recognized_coderabbit_results(
    monkeypatch, pause, outcome, kody_paused
):
    """Only the enabled repository pause changes the target of an eligible fallback."""
    if pause is not None:
        monkeypatch.setenv("OEP_GREPTILE_PAUSED", pause)
    if kody_paused:
        monkeypatch.setenv("OEP_KODY_PAUSED", "true")
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(LIMITED if outcome == "quota" else AVAILABLE)
    if outcome == "timeout":
        client.run()
        client.checks.append(
            {
                "id": 18,
                "name": "CodeRabbit",
                "head_sha": HEAD,
                "app": {"id": 347564},
                "status": "completed",
                "conclusion": "timed_out",
            }
        )
    client.run(minutes=1)
    client.run(minutes=2)
    expected = "@greptileai review this draft"
    if pause == "true":
        expected = "@codex review" if kody_paused else "@kody start-review"
    assert client.provider_commands() == [
        "@coderabbitai rate limit",
        *(["@coderabbitai review"] if outcome == "timeout" else []),
        expected,
    ]


@pytest.mark.parametrize(
    "evidence", ["active-check", "greptile-marker", "findings", "unknown", "silence"]
)
def test_greptile_pause_does_not_override_existing_work(monkeypatch, evidence):
    """A repository pause does not authorize a review through an unresolved request."""
    client = GitHubEvidence()
    if evidence == "silence":
        greptile_requested(client)
        monkeypatch.setenv("OEP_KODY_PAUSED", "true")
        monkeypatch.setenv("OEP_GREPTILE_PAUSED", "true")
        client.run(minutes=1)
        client.run(minutes=121)
        assert client.state()["phase"] == "blocked"
        assert client.provider_commands() == [
            "@coderabbitai rate limit",
            "@greptileai review this draft",
        ]
        return
    monkeypatch.setenv("OEP_KODY_PAUSED", "true")
    monkeypatch.setenv("OEP_GREPTILE_PAUSED", "true")
    client.run(explicit=True)
    if evidence == "unknown":
        client.reply("<!-- This is an auto-generated reply by CodeRabbit -->\nUnknown quota")
    else:
        client.reply(LIMITED)
    if evidence == "greptile-marker":
        client.comment(f"<!-- oep-greptile-head:{HEAD} -->", "developer", "User")
    if evidence == "findings":
        client.unresolved = True
    if evidence == "active-check":
        client.checks.append(
            {
                "id": 18,
                "name": "Greptile Review",
                "head_sha": HEAD,
                "app": {"id": 867647},
                "status": "in_progress",
                "conclusion": None,
            }
        )
    client.run(minutes=1)
    assert client.provider_commands() == ["@coderabbitai rate limit"]


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ("timeout", "evidence changed before fallback"),
        ("check_identity", "evidence changed before fallback"),
        ("competing_command", "Another provider command"),
        ("publisher_permission", "Provider command account could not be verified"),
    ],
)
def test_greptile_pause_rechecks_evidence_before_publishing(monkeypatch, change, error):
    """Changed evidence after a durable intent prevents the pending publication."""
    monkeypatch.setenv("OEP_KODY_PAUSED", "true")
    monkeypatch.setenv("OEP_GREPTILE_PAUSED", "true")
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(AVAILABLE)
    client.run()
    check = {
        "id": 18,
        "name": "CodeRabbit",
        "head_sha": HEAD,
        "app": {"id": 347564},
        "status": "completed",
        "conclusion": "timed_out",
    }
    client.checks.append(check)
    post = client.post
    changed = False

    def change_evidence_after_intent(path, payload):
        nonlocal changed
        result = post(path, payload)
        state = client.state()
        if changed or state["phase"] != "sending" or state["target"] != "codex":
            return result
        changed = True
        if change == "timeout":
            check["conclusion"] = "cancelled"
        elif change == "check_identity":
            check["app"]["id"] = 123
        elif change == "competing_command":
            client.comment("@greptileai review this draft", "developer", "User")
        return result

    get = client.get

    def get_with_publisher_permission(path):
        if (
            change == "publisher_permission"
            and path.endswith("/collaborators/review-publisher/permission")
            and client.state()["phase"] == "sending"
        ):
            return {"permission": "read"}
        return get(path)

    monkeypatch.setattr(client, "post", change_evidence_after_intent)
    monkeypatch.setattr(client, "get", get_with_publisher_permission)
    with pytest.raises(VerificationError, match=error):
        client.run(minutes=1)
    commands = ["@coderabbitai rate limit", "@coderabbitai review"]
    if change == "competing_command":
        commands.append("@greptileai review this draft")
    assert client.provider_commands() == commands


def _simulate_codex_evidence_after_response_loss(client, recovery):
    """Publish the original in-progress, findings or contradictory provider evidence."""
    publication = client.published_result("codex")
    completed = publication["body"]
    running = recovery in {"codex-running", "running-findings", "invalid-finding-value"}
    publication["body"] = completed.replace(
        '"status":"completed"',
        '"status":"running"' if running else '"status":"in_progress"',
    )
    if running:
        publication["body"] = (
            publication["body"]
            .replace('"has_any_findings":false', '"has_any_findings":null', 1)
            .replace('"has_unresolved_findings":false', '"has_unresolved_findings":null', 1)
        )
    if recovery == "extra-feedback":
        client.comment("Partial review findings", "greptile-apps[bot]")
    if recovery == "findings":
        publication["body"] = publication["body"].replace(
            '"has_any_findings":false', '"has_any_findings":true'
        )
    if recovery in {"running-findings", "invalid-finding-value"}:
        value = "true" if recovery == "running-findings" else "0"
        publication["body"] = publication["body"].replace(
            '"has_any_findings":null', f'"has_any_findings":{value}', 1
        )
    return publication, completed


def _recover_uncertain_codex_review(client, recovery, denial):
    """Resume after durable delivery without posting the command a second time."""
    client.lose_response = True
    with pytest.raises(VerificationError, match="response loss"):
        client.run(minutes=1)
    assert client.state()["phase"] == "sending"
    client.lose_response = False
    if recovery == "changed-refusal":
        denial["performed_via_github_app"]["id"] = 123
    if recovery in {
        "codex-progress",
        "extra-feedback",
        "findings",
        "codex-running",
        "running-findings",
        "invalid-finding-value",
    }:
        return _simulate_codex_evidence_after_response_loss(client, recovery)
    return None, None


@pytest.mark.parametrize(
    "recovery",
    [
        "normal",
        "lost-response",
        "changed-refusal",
        "codex-progress",
        "codex-running",
        "extra-feedback",
        "findings",
        "running-findings",
        "invalid-finding-value",
    ],
)
def test_greptile_credit_denial_requests_codex_once(monkeypatch, recovery):
    """Recover a published Codex command without ever issuing a second command."""
    monkeypatch.setenv("OEP_KODY_PAUSED", "true")
    client = GitHubEvidence()
    greptile_requested(client)
    denial = client.greptile_credit_denial()
    if recovery == "normal":
        client.run(minutes=1)
    else:
        publication, completed = _recover_uncertain_codex_review(client, recovery, denial)
    client.run(minutes=2)
    client.run(minutes=3)
    assert client.state()["phase"] == (
        "blocked"
        if recovery
        in {
            "changed-refusal",
            "extra-feedback",
            "findings",
            "running-findings",
            "invalid-finding-value",
        }
        else "codex"
    )
    if recovery in {"codex-progress", "codex-running"}:
        publication["body"] = completed
        client.run(minutes=4)
        assert client.state()["phase"] == "complete"
    assert client.provider_commands() == [
        "@coderabbitai rate limit",
        "@greptileai review this draft",
        "@codex review",
    ]


def _change_greptile_refusal_identity(denial, evidence):
    """Attach only the documented stale or unauthenticated refusal variation."""
    if evidence in {"old-time", "future-time"}:
        timestamp = NOW + timedelta(minutes=-1 if evidence == "old-time" else 2)
        denial.update(created_at=timestamp.isoformat(), updated_at=timestamp.isoformat())
    if evidence == "wrong-bot":
        denial["user"]["id"] = 999
    if evidence == "wrong-app":
        denial["performed_via_github_app"]["id"] = 999
    if evidence == "edited":
        denial["updated_at"] = (NOW + timedelta(seconds=1)).isoformat()
    if evidence == "quote":
        denial["body"] = "> " + GREPTILE_NO_CREDITS


def _publish_competing_greptile_evidence(client, denial, evidence):
    """Keep competing review output distinct from a standalone credit refusal."""
    if evidence == "duplicate":
        client.greptile_credit_denial()
    if evidence == "feedback":
        client.comment("Partial review findings", "greptile-apps[bot]")
    if evidence == "formal-review":
        client.reviews.append(
            {
                "id": 42,
                "user": denial["user"],
                "commit_id": HEAD,
                "submitted_at": NOW.isoformat(),
                "state": "COMMENTED",
            }
        )
    if evidence in {"running", "published"}:
        summary = client.published_result("greptile")
        client.comments.remove(summary)
        if evidence == "running":
            client.checks[-1].update(status="in_progress", conclusion=None)


@pytest.mark.parametrize(
    "evidence",
    [
        "old-id",
        "old-time",
        "future-time",
        "wrong-bot",
        "wrong-app",
        "edited",
        "quote",
        "duplicate",
        "feedback",
        "formal-review",
        "running",
        "published",
    ],
)
def test_unsafe_greptile_credit_evidence_cannot_start_codex(monkeypatch, evidence):
    """Require a fresh authenticated refusal with no competing review evidence."""
    monkeypatch.setenv("OEP_KODY_PAUSED", "true")
    client = GitHubEvidence()
    if evidence == "old-id":
        client.greptile_credit_denial()
    greptile_requested(client)
    if evidence != "old-id":
        denial = client.greptile_credit_denial()
        _change_greptile_refusal_identity(denial, evidence)
        _publish_competing_greptile_evidence(client, denial, evidence)
    client.run(minutes=1)
    assert client.provider_commands() == [
        "@coderabbitai rate limit",
        "@greptileai review this draft",
    ]


@pytest.mark.parametrize("change", ["replace-marker", "another-command", "review-published"])
def test_greptile_credit_fallback_rechecks_before_outbox_publication(monkeypatch, change):
    """Stop when the refusal or competing evidence changes after recording intent."""
    monkeypatch.setenv("OEP_KODY_PAUSED", "true")
    client = GitHubEvidence()
    greptile_requested(client)
    denial = client.greptile_credit_denial()
    post = client.post

    def publish_after_intent(path, payload):
        result = post(path, payload)
        if client.state()["phase"] == "sending" and client.state()["target"] == "codex":
            if change == "replace-marker":
                denial["body"] = denial["body"].replace("000000000001", "000000000002")
            elif change == "another-command":
                client.comment("@kody start-review", "developer", "User")
            else:
                client.reviews.append(
                    {
                        "id": 42,
                        "user": denial["user"],
                        "commit_id": HEAD,
                        "submitted_at": NOW.isoformat(),
                        "state": "COMMENTED",
                    }
                )
        return result

    monkeypatch.setattr(client, "post", publish_after_intent)
    with pytest.raises(VerificationError):
        client.run(minutes=1)
    assert "@codex review" not in client.provider_commands()


@pytest.mark.parametrize(
    "result",
    [
        "missing",
        "running",
        "quota-message",
        "failure",
        "skipped",
        "foreign-timeout",
        "wrong-name-timeout",
    ],
)
def test_uncertain_greptile_result_never_starts_an_overlapping_fallback(result):
    """Elapsed local time and unknown provider messages do not prove a terminal technical failure."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(LIMITED)
    client.run()
    if result == "quota-message":
        client.comment("Review quota exhausted", "greptile-apps[bot]")
    elif result != "missing":
        client.checks.append(
            {
                "id": 15,
                "head_sha": HEAD,
                "app": {"id": 867647},
                "name": "Greptile Review",
                "status": "completed",
                "conclusion": result,
            }
        )
        if result == "running":
            client.checks[-1].update(status="in_progress", conclusion=None)
        if result in {"foreign-timeout", "wrong-name-timeout"}:
            client.checks[-1]["conclusion"] = "timed_out"
            if result == "foreign-timeout":
                client.checks[-1]["app"]["id"] = 999999
            else:
                client.checks[-1]["name"] = "Unrelated check"
    client.run(minutes=1)
    client.run(minutes=121)
    assert client.state()["phase"] == "blocked"
    assert client.provider_commands() == [
        "@coderabbitai rate limit",
        "@greptileai review this draft",
    ]


def test_greptile_terminal_timeout_cannot_bypass_unresolved_findings():
    """Even an authenticated terminal timeout cannot authorize fallback through unresolved threads."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(LIMITED)
    client.run()
    client.unresolved = True
    client.greptile_timeout()
    assert client.state()["phase"] == "blocked"
    assert client.provider_commands() == [
        "@coderabbitai rate limit",
        "@greptileai review this draft",
    ]


@pytest.mark.parametrize("provider", ["greptile", "codex"])
def test_new_provider_uncertain_publication_recovers_without_sending_twice(provider):
    """An acknowledged durable command survives a lost response without consuming another review."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(LIMITED)
    if provider == "codex":
        client.run()
        client.greptile_timeout()
        client.kody_result("failure", "Code Review Failed")
    client.lose_response = True
    with pytest.raises(VerificationError, match="response loss"):
        client.run()
    assert client.state()["phase"] == "sending"
    client.lose_response = False
    commands = client.provider_commands()
    client.run()
    assert client.state()["phase"] == provider
    assert client.provider_commands() == commands


@pytest.mark.parametrize("provider", ["greptile", "codex"])
def test_provider_callback_without_an_explicit_request_never_starts_a_review(provider):
    """Authentic provider publications are resume signals and cannot create an explicit request."""
    client = GitHubEvidence()
    client.comments.clear()
    client.published_result(provider)
    client.run()
    assert client.provider_commands() == []
    assert client.state() is None


def test_existing_durable_request_without_new_flags_remains_readable():
    """Pre-upgrade state retains its current target rather than restarting or duplicating its command."""
    client = GitHubEvidence()
    client.run(explicit=True)
    state = client.state()
    state.pop("greptile_used")
    state.pop("codex_used")
    review.save_state(state, "PR_12", client)
    client.run()
    assert client.state()["phase"] == "quota"
    assert client.provider_commands() == ["@coderabbitai rate limit"]


@pytest.mark.parametrize(
    "status,conclusion,expected_phase",
    [
        ("completed", "timed_out", "greptile"),
        ("completed", "failure", "blocked"),
        ("completed", "cancelled", "blocked"),
        ("in_progress", None, "coderabbit"),
    ],
)
def test_only_provider_terminal_timeout_advances_coderabbit(status, conclusion, expected_phase):
    """An actual provider timeout differs from an unknown failure or the controller's local deadline."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(AVAILABLE)
    client.run()
    client.checks.append(
        {
            "id": 15,
            "head_sha": HEAD,
            "app": {"id": 347564},
            "name": "CodeRabbit",
            "status": status,
            "conclusion": conclusion,
        }
    )
    client.run(minutes=1)
    assert client.state()["phase"] == expected_phase
    assert client.provider_commands() == [
        "@coderabbitai rate limit",
        "@coderabbitai review",
        *(["@greptileai review this draft"] if expected_phase == "greptile" else []),
    ]


@pytest.mark.parametrize("provider", ["greptile", "codex"])
@pytest.mark.parametrize("action", ["created", "edited"])
def test_published_summary_events_resume_existing_requests(tmp_path, monkeypatch, provider, action):
    """Created and edited summary callbacks use trusted main and resume the same durable request."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(LIMITED)
    client.run()
    if provider == "codex":
        client.greptile_timeout()
        client.kody_result("failure", "Code Review Failed")
        client.run()
    comment = client.published_result(provider)
    event_file = tmp_path / "event.json"
    event_file.write_text(
        json.dumps(
            {
                "repository": {"full_name": REPOSITORY, "default_branch": "main"},
                "action": action,
                "issue": {"number": 12, "pull_request": {"url": "synthetic"}},
                "comment": comment,
            }
        ),
        encoding="utf-8",
    )
    for name, value in {
        "GITHUB_EVENT_PATH": str(event_file),
        "GITHUB_REPOSITORY": REPOSITORY,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_TOKEN": "metadata-token",
        "GITHUB_EVENT_NAME": "issue_comment",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(
        review,
        "GitHub",
        lambda token: client.publisher if token == "synthetic-command-token" else client,
    )
    commands = client.provider_commands()
    assert review.main() == 0
    assert client.state()["phase"] == "complete"
    assert client.provider_commands() == commands


@pytest.mark.parametrize("channel", ["comment", "submitted-review", "pending-review"])
@pytest.mark.parametrize("provider", ["greptile", "kody"])
def test_technical_failure_cannot_bypass_partial_or_outside_diff_feedback(channel, provider):
    """A terminal failure cannot switch away from newly published feedback in any review channel."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(LIMITED)
    client.run()
    if provider == "kody":
        client.greptile_timeout()
    login = "greptile-apps[bot]" if provider == "greptile" else "kody-ai[bot]"
    if channel == "comment":
        client.comment("A partially published outside-diff finding", login)
    else:
        client.reviews.append(
            {
                "id": 17,
                "commit_id": HEAD,
                "user": {"login": login, "type": "Bot"},
                "submitted_at": client.now.isoformat() if channel == "submitted-review" else None,
                "state": "COMMENTED" if channel == "submitted-review" else "PENDING",
            }
        )
    commands = client.provider_commands()
    if provider == "greptile":
        client.greptile_timeout()
    else:
        client.kody_result("failure", "Code Review Failed")
        client.run()
    assert client.state()["phase"] == "blocked"
    assert client.provider_commands() == commands


def historical_provider_summary(client, provider):
    """Seed a genuine old-head summary before the request, retaining its original comment identity."""
    fixtures = json.loads(
        (Path(__file__).parent / "fixtures/review_providers.json")
        .read_text(encoding="utf-8")
        .replace("@HEAD@", "3" * 40)
        .replace("@REPOSITORY@", REPOSITORY)
    )
    wire = fixtures[f"{provider}_comment"]
    client.now = NOW - timedelta(days=1)
    comment = client.comment(wire["body"], wire["user"]["login"])
    comment["user"] = wire["user"]
    comment["performed_via_github_app"] = wire["performed_via_github_app"]
    client.now = NOW
    return comment


@pytest.mark.parametrize("provider", ["greptile", "kody"])
@pytest.mark.parametrize("summary_provider", ["greptile", "codex"])
def test_edited_historical_summary_blocks_terminal_fallback(provider, summary_provider):
    """Partial findings edited into an old comment cannot bypass the no-feedback fallback guard."""
    client = GitHubEvidence()
    comment = historical_provider_summary(client, summary_provider)
    identity = (comment["id"], comment["created_at"])
    client.run(explicit=True)
    client.reply(LIMITED)
    client.run()
    if provider == "kody":
        client.greptile_timeout()
    comment["body"] += "\nA new partially published finding requires evaluation."
    comment["updated_at"] = (NOW + timedelta(minutes=1)).isoformat()
    commands = client.provider_commands()
    if provider == "greptile":
        client.greptile_timeout()
    else:
        client.kody_result("failure", "Code Review Failed")
        client.run()
    assert (comment["id"], comment["created_at"]) == identity
    assert client.state()["phase"] == "blocked"
    assert client.provider_commands() == commands


@pytest.mark.parametrize("summary_provider", ["greptile", "codex"])
def test_unchanged_historical_summary_does_not_block_terminal_fallback(summary_provider):
    """An unchanged old-head publication remains historical evidence rather than new partial feedback."""
    client = GitHubEvidence()
    historical_provider_summary(client, summary_provider)
    client.run(explicit=True)
    client.reply(LIMITED)
    client.run()
    client.greptile_timeout()
    assert client.state()["phase"] == "kody"
    assert client.provider_commands() == [
        "@coderabbitai rate limit",
        "@greptileai review this draft",
        "@kody start-review",
    ]


def test_comment_only_codex_pending_between_intent_and_publication_blocks_overlap(monkeypatch):
    """A pending Codex summary appearing after the initial read prevents publishing another review."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(LIMITED)
    original_post = client.post
    injected = []

    def inject_pending_after_intent(path, payload):
        """Publish authentic comment-only pending work immediately after the durable intent is saved."""
        result = original_post(path, payload)
        if (
            not injected
            and client.state()["phase"] == "sending"
            and client.state()["target"] == "greptile"
        ):
            comment = client.published_result("codex")
            comment["body"] = comment["body"].replace(
                '"status":"completed"', '"status":"in_progress"'
            )
            injected.append(comment)
        return result

    monkeypatch.setattr(client, "post", inject_pending_after_intent)
    commands = client.provider_commands()
    with pytest.raises(VerificationError, match="Codex started before command publication"):
        client.run()
    assert injected
    assert client.provider_commands() == commands
    client.run()
    assert client.state()["phase"] == "blocked"
    assert client.provider_commands() == commands


@pytest.mark.parametrize(
    "change",
    [
        "same-timestamp-body-edit",
        "timestamp-only",
        "missing-update",
        "invalid-update",
        "deleted-summary",
        "legacy-no-digest",
    ],
)
def test_ambiguous_or_changed_publication_evidence_blocks_fallback(change):
    """Missing, edited or removed publication evidence cannot be treated as unchanged history."""
    client = GitHubEvidence()
    comment = historical_provider_summary(client, "greptile")
    client.run(explicit=True)
    client.reply(LIMITED)
    client.run()
    commands = client.provider_commands()
    if change == "same-timestamp-body-edit":
        comment["body"] += "\nNew partial feedback within the timestamp resolution."
    elif change == "timestamp-only":
        comment["updated_at"] = (NOW + timedelta(minutes=1)).isoformat()
    elif change == "missing-update":
        del comment["updated_at"]
    elif change == "invalid-update":
        comment["updated_at"] = "not-a-timestamp"
    elif change == "deleted-summary":
        client.comments.remove(comment)
    else:
        state = client.state()
        del state["feedback_digest"]
        review.save_state(state, "PR_12", client)
    client.greptile_timeout()
    assert client.state()["phase"] == "blocked"
    assert client.provider_commands() == commands


def test_historical_summary_edit_during_command_intent_prevents_publication(monkeypatch):
    """The final comment read detects an old-ID edit that arrives after the initial no-feedback check."""
    client = GitHubEvidence()
    comment = historical_provider_summary(client, "greptile")
    client.run(explicit=True)
    client.reply(LIMITED)
    original_post = client.post

    def edit_after_intent(path, payload):
        """Change an old provider summary just after persisting the next command intent."""
        result = original_post(path, payload)
        if client.state()["phase"] == "sending" and client.state()["target"] == "greptile":
            comment["body"] += "\nPartial feedback published during intent persistence."
            comment["updated_at"] = (NOW + timedelta(seconds=1)).isoformat()
        return result

    monkeypatch.setattr(client, "post", edit_after_intent)
    commands = client.provider_commands()
    with pytest.raises(VerificationError, match="feedback changed"):
        client.run()
    assert client.provider_commands() == commands
    client.run()
    assert client.state()["phase"] == "blocked"


@pytest.mark.parametrize("provider", ["greptile", "kody"])
@pytest.mark.parametrize("change", ["new-comment", "old-id-edit", "unchanged"])
def test_fallback_read_cannot_absorb_feedback_after_advance_guard(monkeypatch, provider, change):
    """Feedback arriving after advance checks its snapshot cannot become a silently accepted baseline."""
    client = GitHubEvidence()
    historical = historical_provider_summary(client, "greptile")
    original_identity = (historical["id"], historical["created_at"])
    client.run(explicit=True)
    client.reply(LIMITED)
    client.run()
    if provider == "kody":
        client.greptile_timeout()
    original_guard = review.require_no_unclassified_feedback
    passed_guard = []

    def publish_between_guard_and_fresh_read(check, comments):
        """Inject feedback only after the real advance snapshot guard has successfully returned."""
        original_guard(check, comments)
        passed_guard.append(True)
        if change == "new-comment":
            client.comment(
                "Partial findings published after the advance guard.", "greptile-apps[bot]"
            )
        elif change == "old-id-edit":
            historical["body"] += "\nPartial findings edited after the advance guard."
            historical["updated_at"] = (NOW + timedelta(seconds=1)).isoformat()

    monkeypatch.setattr(
        review, "require_no_unclassified_feedback", publish_between_guard_and_fresh_read
    )
    commands = client.provider_commands()
    if provider == "greptile":
        client.greptile_timeout()
    else:
        client.kody_result("failure", "Code Review Failed")
        client.run()
    assert passed_guard
    if change != "unchanged":
        assert passed_guard == [True]
    assert (historical["id"], historical["created_at"]) == original_identity
    if change == "unchanged":
        assert client.state()["phase"] == ("kody" if provider == "greptile" else "codex")
        assert len(client.provider_commands()) == len(commands) + 1
    else:
        assert client.state()["phase"] == "blocked"
        assert client.provider_commands() == commands


@pytest.mark.parametrize("answer", [AVAILABLE, LIMITED])
@pytest.mark.parametrize("change", ["new-comment", "old-id-edit", "quota-only"])
def test_known_quota_reply_cannot_absorb_other_partial_feedback(answer, change):
    """Only the recognized capacity reply may be acknowledged when advancing the primary quota phase."""
    client = GitHubEvidence()
    historical = historical_provider_summary(client, "greptile")
    client.run(explicit=True)
    client.reply(answer)
    if change == "new-comment":
        client.comment(
            "Partial provider findings alongside a quota response.", "greptile-apps[bot]"
        )
    elif change == "old-id-edit":
        historical["body"] += "\nPartial findings published alongside a quota response."
        historical["updated_at"] = (NOW + timedelta(seconds=1)).isoformat()
    commands = client.provider_commands()
    client.run()
    if change == "quota-only":
        expected = (
            "@coderabbitai review" if answer == AVAILABLE else "@greptileai review this draft"
        )
        assert client.provider_commands() == [*commands, expected]
    else:
        assert client.state()["phase"] == "blocked"
        assert client.provider_commands() == commands


@pytest.mark.parametrize(
    "answer",
    [
        AVAILABLE,
        LIMITED,
        NEW_PLAN_QUOTA.format(minutes=5),
        acknowledged_plan_quota("More reviews will be available in 5 minutes."),
    ],
)
@pytest.mark.parametrize("change", ["edit-reply", "delete-reply", "late-partial"])
def test_quota_reply_must_remain_exact_between_validation_and_send(monkeypatch, answer, change):
    """A validated capacity reply authorizes no modified reply or concurrent partial publication."""
    client = GitHubEvidence()
    client.run(explicit=True)
    reply = client.reply(answer)
    original_send = review.send_command
    invoked = []

    def change_before_fresh_sender_read(*arguments, **keywords):
        """Mutate live comments after advance selected the quota reply but before send rereads them."""
        invoked.append(True)
        if change == "edit-reply":
            reply["body"] += "\nChanged after validation."
            reply["updated_at"] = (NOW + timedelta(seconds=1)).isoformat()
        elif change == "delete-reply":
            client.comments.remove(reply)
        else:
            client.comment(
                "Partial findings arriving just before the sender read.", "greptile-apps[bot]"
            )
        return original_send(*arguments, **keywords)

    monkeypatch.setattr(review, "send_command", change_before_fresh_sender_read)
    commands = client.provider_commands()
    client.run()
    assert invoked == [True]
    assert client.state()["phase"] == "blocked"
    assert client.provider_commands() == commands


@pytest.mark.parametrize(
    ("answer", "minutes"),
    [
        (NEW_PLAN_QUOTA.format(minutes=5), 5),
        (NEW_PLAN_QUOTA.format(minutes=30), 30),
        (acknowledged_plan_quota("More reviews will be available in 19 minutes."), 19),
        (
            acknowledged_plan_quota(
                "More reviews will be available in 8 minutes.",
                acknowledgement=CURRENT_QUOTA_ACKNOWLEDGEMENT,
            ),
            8,
        ),
        (
            acknowledged_plan_quota("More reviews will be available in 34 minutes.").replace(
                "review quota.", "review limit."
            ),
            34,
        ),
        (
            acknowledged_plan_quota(
                "More reviews will be available in 16 minutes.", learning_note=QUOTA_LEARNING_NOTE
            ),
            16,
        ),
        (
            acknowledged_plan_quota(
                "More reviews will be available in 45 minutes.",
                acknowledgement=RATE_LIMIT_ACKNOWLEDGEMENT,
            ),
            45,
        ),
        (
            acknowledged_plan_quota(
                "More reviews will be available in 40 minutes.",
                acknowledgement=RATE_LIMIT_ACKNOWLEDGEMENT,
                learning_note=RATE_LIMIT_LEARNING_NOTE,
            ),
            40,
        ),
    ],
)
@pytest.mark.parametrize(
    ("target", "command"),
    [
        ("greptile", "@greptileai review this draft"),
        ("kody", "@kody start-review"),
        ("codex", "@codex review"),
    ],
)
def test_exact_coderabbit_plan_limit_uses_existing_fallback_and_persists_retry(
    monkeypatch, answer, minutes, target, command
):
    """Use only the configured fallback, once, and retain the reply-relative deadline."""
    if target != "greptile":
        monkeypatch.setenv("OEP_GREPTILE_PAUSED", "true")
    if target == "codex":
        monkeypatch.setenv("OEP_KODY_PAUSED", "true")
    client = GitHubEvidence()
    client.run(explicit=True)
    reply_time = NOW + timedelta(minutes=2)
    client.now = reply_time
    client.reply(answer)
    client.run(minutes=4)
    state = client.state()
    assert state["resume"] == (reply_time + timedelta(minutes=minutes)).isoformat()
    assert state["phase"] == target
    expected = ["@coderabbitai rate limit", command]
    assert client.provider_commands() == expected
    client.run(explicit=True, minutes=4)
    client.run(minutes=5)
    assert client.provider_commands() == expected
    assert client.state()["resume"] == state["resume"]


def test_coderabbit_plain_notice_filter_rejects_tilde_fences():
    """A tilde code fence cannot make a status sentence look like a plain notice."""
    answer = acknowledged_plan_quota("Reviews are available now.").replace(
        "\nYour [plan]",
        "\n~~~\nYour [plan]",
    )
    assert review.quota_reply(answer, NOW) == ("unknown", None)


@pytest.mark.parametrize(
    ("sentence", "status", "minutes"),
    [
        ("More reviews will be available in 18 minutes.", "limited", 18),
        ("Reviews are available now.", "available", None),
    ],
)
@pytest.mark.parametrize(
    "notice",
    [
        (
            "For public repositories, Jira and Linear integrations are disabled when "
            "set to `Auto`. To use an integration, set it to `Enabled`."
        ),
        (
            "For public repositories, Jira and Linear integrations are disabled when "
            "set to `Auto`. Set each integration to `Enabled` to use it."
        ),
        "A future CodeRabbit notice with different wording.",
    ],
)
def test_coderabbit_quota_status_allows_plain_notices(sentence, status, minutes, notice):
    """Plain notice lines before the final status sentence do not hide quota evidence."""
    answer = acknowledged_plan_quota(
        sentence,
        acknowledgement=CURRENT_QUOTA_ACKNOWLEDGEMENT,
    ).replace(
        "\nYour [plan]",
        f"\n{notice}\n\nYour [plan]",
    )
    deadline = NOW + timedelta(minutes=minutes) if minutes is not None else None
    assert review.quota_reply(answer, NOW) == (status, deadline)
    changed_url = answer.replace("docs.coderabbit.ai", "example.invalid")
    assert review.quota_reply(changed_url, NOW) == (status, deadline)


@pytest.mark.parametrize(
    "acknowledgement",
    [
        QUOTA_ACKNOWLEDGEMENT,
        QUOTA_ACKNOWLEDGEMENT.replace("review quota.", "review limit."),
        RATE_LIMIT_ACKNOWLEDGEMENT,
        CURRENT_QUOTA_ACKNOWLEDGEMENT,
        "@review-publisher I’ll verify how many reviews your account can request.",
    ],
)
def test_acknowledged_coderabbit_plan_availability_starts_one_review(acknowledgement):
    """A genuine v1 acknowledgement with available capacity selects one CodeRabbit review."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(
        acknowledged_plan_quota("Reviews are available now.", acknowledgement=acknowledgement)
    )
    client.run()
    client.run()
    assert client.state()["phase"] == "coderabbit"
    assert client.provider_commands() == ["@coderabbitai rate limit", "@coderabbitai review"]


@pytest.mark.parametrize("with_acknowledgement", [True, False])
def test_coderabbit_quota_accepts_a_standalone_final_status(with_acknowledgement):
    """Use a standalone final sentence within the authenticated reply envelope."""
    client = GitHubEvidence()
    client.run(explicit=True)
    acknowledgement = f"{CURRENT_QUOTA_ACKNOWLEDGEMENT}\n\n" if with_acknowledgement else ""
    client.reply(
        "<!-- coderabbit-ai-generated:v1 -->\n\n"
        "<!-- This is an auto-generated reply by CodeRabbit -->\n"
        + acknowledgement
        + "Reviews are available now."
    )
    client.run()
    client.run()
    assert client.provider_commands() == ["@coderabbitai rate limit", "@coderabbitai review"]


@pytest.mark.parametrize(
    "answer",
    [
        acknowledged_plan_quota("Reviews are available now.").replace(
            QUOTA_ACKNOWLEDGEMENT, "@review-publisher I’ll start the review and check your quota."
        ),
        acknowledged_plan_quota(
            "Reviews are available now.", learning_note="\n\n> Partial findings"
        ),
        acknowledged_plan_quota("Reviews are available now.") + "\n\nReview findings follow.",
        acknowledged_plan_quota("Reviews are available now.").replace(
            "\nYour [plan]", "\n> Your [plan]"
        ),
        "> " + acknowledged_plan_quota("Reviews are available now."),
        acknowledged_plan_quota("Reviews are available now.").split("\n\nYour [plan]", 1)[0]
        + "\n\n> More reviews will be available in 8 minutes.\n\nRate limit exceeded",
        acknowledged_plan_quota("Reviews are available now.").replace(
            "\nYour [plan]", "\nReviews are available now.\n\nYour [plan]"
        ),
        acknowledged_plan_quota(
            "Reviews are available now.",
            acknowledgement="@review-publisher I’ll verify More reviews will be available in 8 minutes.",
        ),
        acknowledged_plan_quota("Reviews are available now.").split("\n\nYour [plan]", 1)[0]
        + "\n\nNot the current status: Reviews are available now.",
        acknowledged_plan_quota("More reviews will be available in 18 minutes.").replace(
            "\nYour [plan]",
            "\nPartial review finding: [P1] The changed handler deletes user data before "
            "validation.\n\nYour [plan]",
        ),
        acknowledged_plan_quota("Reviews are available now.").replace(
            "\nYour [plan]",
            "\nRate limit exceeded\n\nYour [plan]",
        ),
        acknowledged_plan_quota("Reviews are available now.").replace(
            "\nYour [plan]",
            "\n<DETAILS>\n\nYour [plan]",
        ),
        acknowledged_plan_quota("More reviews will be available in 0 minutes."),
        acknowledged_plan_quota("Reviews are available now.")
        .split("\n\nYour [plan]", 1)[0]
        .replace("review quota.", "review limit.")
        + "\n\nRate limit exceeded",
        acknowledged_plan_quota(
            "Reviews are available now.", acknowledgement=RATE_LIMIT_ACKNOWLEDGEMENT
        ).split("\n\nYour [plan]", 1)[0]
        + "\n\nRate limit exceeded",
    ],
)
def test_unrecognized_coderabbit_plan_acknowledgement_cannot_select_review(answer):
    """A v1 quota reply with changed framing or invalid evidence cannot authorize a provider."""
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(answer)
    client.run()
    assert client.state()["phase"] == "blocked"
    assert client.provider_commands() == ["@coderabbitai rate limit"]


@pytest.mark.parametrize(
    "change",
    [
        "wrong-bot",
        "wrong-actor-type",
        "quote",
        "before-request",
        "old-id",
        "duplicate",
        "generic",
        "zero",
        "signed",
        "leading-zero",
        "non-ascii",
        "too-long",
        "over-budget",
        "range",
        "wrong-unit",
        "trailing-text",
        "indented-code",
        "html-quote",
    ],
)
def test_coderabbit_plan_limit_requires_exact_fresh_unambiguous_metadata(change):
    """Decline unrelated text, invalid intervals and replies outside one authenticated request."""
    client = GitHubEvidence()
    exact = NEW_PLAN_QUOTA.format(minutes=5)
    if change == "old-id":
        client.reply(exact)
    client.run(explicit=True)
    variants = {
        "wrong-actor-type": exact,
        "quote": "> " + exact,
        "generic": "<!-- This is an auto-generated reply by CodeRabbit -->\n"
        "More reviews will be available in 5 minutes.",
        "zero": NEW_PLAN_QUOTA.format(minutes="0"),
        "signed": NEW_PLAN_QUOTA.format(minutes="+5"),
        "leading-zero": NEW_PLAN_QUOTA.format(minutes="05"),
        "non-ascii": NEW_PLAN_QUOTA.format(minutes="٥"),
        "too-long": NEW_PLAN_QUOTA.format(minutes="999999"),
        "over-budget": NEW_PLAN_QUOTA.format(minutes="10081"),
        "range": NEW_PLAN_QUOTA.format(minutes="5/30"),
        "wrong-unit": exact.replace("minutes", "hours"),
        "trailing-text": exact + " Review findings follow.",
        "indented-code": exact.replace("\nYour [plan]", "\n    Your [plan]"),
        "html-quote": exact.replace("\nYour [plan]", "\n<blockquote>Your [plan]") + "</blockquote>",
    }
    if change == "wrong-bot":
        client.comment(exact, "unrelated-provider[bot]")
    elif change == "wrong-actor-type":
        client.comment(exact, "coderabbitai[bot]", "User")
    elif change == "before-request":
        client.now = NOW - timedelta(seconds=1)
        client.reply(exact)
    elif change == "duplicate":
        client.reply(exact)
        client.reply(NEW_PLAN_QUOTA.format(minutes=30))
    elif change != "old-id":
        client.reply(variants[change])
    client.run()
    client.run(minutes=16)
    assert client.provider_commands() == ["@coderabbitai rate limit"]
    assert client.state()["phase"] == "blocked"


@pytest.mark.parametrize("answer", [AVAILABLE, LIMITED, NEW_PLAN_QUOTA.format(minutes=5)])
def test_coderabbit_plan_limit_remains_compatible_with_old_quota_formats(answer):
    """Preserve old available and rate-limited decisions alongside the exact new reply."""
    status, deadline = review.quota_reply(answer, NOW)
    if answer == AVAILABLE:
        assert (status, deadline) == ("available", None)
    else:
        minutes = 30 if answer == LIMITED else 5
        assert (status, deadline) == ("limited", NOW + timedelta(minutes=minutes))


def learnings_quota_reply(sentence, learning):
    """Wrap synthetic learnings in the observed CodeRabbit shape before its own status."""
    note = (
        "\n\n\n\n---\n\n"
        + f"""<details>
<summary>Learnings added</summary>
<dl>
<dd>
<blockquote>

```
{learning}
```

</blockquote>
</dd>
</dl>
</details>"""
    )
    return acknowledged_plan_quota(
        sentence, acknowledgement=RATE_LIMIT_ACKNOWLEDGEMENT, learning_note=note
    )


@pytest.mark.parametrize(
    ("fixture", "minutes"), [("quota-learning-blockquotes.md", 39), ("quota-open-learning.md", 21)]
)
def test_coderabbit_quota_with_analysis_and_multiple_learnings(fixture, minutes):
    """Use the outer status of either layout and ignore example intervals in its panels."""
    body = (Path(__file__).parent / "fixtures" / "coderabbit" / fixture).read_text(encoding="utf-8")
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(body)
    client.run()
    client.run()
    assert client.provider_commands() == [
        "@coderabbitai rate limit",
        "@greptileai review this draft",
    ]
    assert client.state()["resume"] == (NOW + timedelta(minutes=minutes)).isoformat()


@pytest.mark.parametrize("fixture", ["quota-learning-blockquotes.md", "quota-open-learning.md"])
def test_coderabbit_panel_examples_cannot_authorize_fallback(fixture):
    """With no outer status, review examples inside panels cannot select a provider."""
    body = (Path(__file__).parent / "fixtures" / "coderabbit" / fixture).read_text(encoding="utf-8")
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(body.rstrip().rsplit("\n", 1)[0])
    client.run(minutes=16)
    assert client.provider_commands() == ["@coderabbitai rate limit"]
    assert client.state()["phase"] == "blocked"


def test_coderabbit_quota_with_html_status():
    """Read the numeric status from an HTML paragraph with inline links and emphasis."""
    body = NEW_PLAN_QUOTA.split("Your [plan]", 1)[0] + (
        '<p dir="auto">Your <a href="https://example.invalid/plan" rel="nofollow">plan</a> '
        'includes PR reviews subject to <a href="https://example.invalid/limits">rate limits</a>. '
        "<strong>Reviews will be available in 21 minutes.</strong></p>"
    )
    assert review.quota_reply(body, NOW) == ("limited", NOW + timedelta(minutes=21))


def test_coderabbit_quota_ignores_changing_panel_names_and_notices():
    """Only the final visible numeric quota sentence determines the wait."""
    header = NEW_PLAN_QUOTA.split("Your [plan]", 1)[0]
    body = header + (
        "A different introduction.\n\n"
        '<details class="new-layout" open><summary>Updated panel name</summary>\n\n'
        "More reviews will be available in 3 minutes.\n\n"
        "</details>\n\n> More reviews will be available in 7 minutes.\n\n"
        "A different description. More reviews will be available in 21 minutes.\n"
    )
    assert review.quota_reply(body, NOW) == ("limited", NOW + timedelta(minutes=21))


@pytest.mark.parametrize(
    "body",
    [
        "> Example response:\nMore reviews will be available in 21 minutes.",
        "> Partial\n> findings are already posted.\n\nMore reviews will be available in 21 minutes.",
        "<blockquote>Partial findings</blockquote>\n\nMore reviews will be available in 21 minutes.",
        "    <!-- Example -->More reviews will be available in 21 minutes.",
        "```text\n    ```\nMore reviews will be available in 21 minutes.\n```",
        "More reviews will be available in 21 minutes.\n```\nIncomplete example",
    ],
)
def test_coderabbit_does_not_promote_examples_or_hide_review_warnings(body):
    """Quote continuations, indentation and incomplete fences never supply quota evidence."""
    header = NEW_PLAN_QUOTA.split("Your [plan]", 1)[0]
    assert review.quota_reply(header + body, NOW) == ("unknown", None)


def test_coderabbit_ignores_html_tags_in_inline_code():
    """A code span showing a panel tag cannot hide a real status below it."""
    header = NEW_PLAN_QUOTA.split("Your [plan]", 1)[0]
    body = header + "Example tag: `<details>`.\n\nMore reviews will be available in 21 minutes."
    assert review.quota_reply(body, NOW) == ("limited", NOW + timedelta(minutes=21))


@pytest.mark.parametrize(
    "phrase", ["Review limit reached", "You've used all free OSS reviews for now"]
)
@pytest.mark.parametrize("trailing", ["", "\n\nReviews are available now."])
def test_coderabbit_preserves_visible_legacy_exhaustion_in_marked_reply(phrase, trailing):
    """Honor a visible legacy exhaustion notice even when capacity text contradicts it."""
    header = NEW_PLAN_QUOTA.split("Your [plan]", 1)[0]
    assert review.quota_reply(f"{header}{phrase}. Please wait 5 minutes.{trailing}", NOW) == (
        "limited",
        NOW + timedelta(minutes=5),
    )


@pytest.mark.parametrize("line_breaks", ["\n", "\r\n"], ids=["LF", "CRLF"])
@pytest.mark.parametrize(
    ("status", "command"),
    [
        ("More reviews will be available in 24 minutes.", "@kody start-review"),
        ("Reviews are available now.", "@coderabbitai review"),
    ],
)
def test_coderabbit_learnings_uses_only_the_outer_plan_status(
    monkeypatch, line_breaks, status, command
):
    """Only the terminal, unquoted provider line selects the current review route."""
    monkeypatch.setenv("OEP_GREPTILE_PAUSED", "true")
    client = GitHubEvidence()
    client.run(explicit=True)
    fake_status = NEW_PLAN_QUOTA.format(minutes=9).splitlines()[-1]
    answer = learnings_quota_reply(status, f"Sample content\n</details>\n\n{fake_status}").replace(
        "\n", line_breaks
    )
    client.reply(answer)
    client.run()
    client.run()
    assert client.provider_commands() == ["@coderabbitai rate limit", command]
    if command == "@kody start-review":
        assert client.state()["resume"] == (NOW + timedelta(minutes=24)).isoformat()


@pytest.mark.parametrize("line_breaks", ["\n", "\r\n"], ids=["LF", "CRLF"])
@pytest.mark.parametrize(
    "mutation",
    [
        "no-outer-status",
        "unclosed-fence",
        "trailing-text",
        "duplicate-outside",
        "unclosed-panel",
        "missing-modern-header",
    ],
)
def test_coderabbit_learning_text_cannot_supply_or_obscure_quota_evidence(mutation, line_breaks):
    """Keep unknown, partial, duplicated and quoted provider statuses ineligible."""
    fake_status = NEW_PLAN_QUOTA.format(minutes=9).splitlines()[-1]
    answer = learnings_quota_reply("Reviews are available now.", fake_status)
    outer = answer.splitlines()[-1]
    if mutation == "no-outer-status":
        answer = answer.removesuffix("\n\n" + outer)
    elif mutation == "unclosed-fence":
        answer = answer.replace("\n```\n\n</blockquote>", "\n\n</blockquote>")
    elif mutation == "trailing-text":
        answer += "\n\nAdditional content"
    elif mutation == "duplicate-outside":
        answer += "\n\n" + outer
    elif mutation == "missing-modern-header":
        answer = answer.removeprefix("<!-- coderabbit-ai-generated:v1 -->\n\n")
    else:
        answer = answer.replace("\n</details>\n", "\n", 1)
    client = GitHubEvidence()
    client.run(explicit=True)
    client.reply(answer.replace("\n", line_breaks))
    client.run()
    assert client.state()["phase"] == "blocked"
    assert client.provider_commands() == ["@coderabbitai rate limit"]
