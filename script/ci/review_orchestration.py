"""Orchestrate explicit PR review requests using trusted metadata and durable PR comments.

Only an authorized ``/oep-reviewer review`` starts work. Provider callbacks and scheduled
checks resume existing requests. This controller never admits CI, resolves
findings, marks a PR Ready or executes contributor code.
"""

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from os import environ
from pathlib import Path

from script.ci.check_ci_candidate import (
    CODERABBIT_APP_ID,
    CODEX_APP_ID,
    CODEX_BOT_ID,
    GREPTILE_APP_ID,
    GREPTILE_BOT_ID,
    KODY_APP_ID,
    KODY_BOT_ID,
    ReviewTarget,
    changed_files,
    codex_review_state,
    current_checks,
    greptile_completed_check,
    kody_completed_check,
    latest_check,
    provider_comment,
    require_automated_review,
    require_included_base,
    require_prerequisites,
    review_comments,
)
from script.ci.check_commit_signatures import GitHub, VerificationError, sha
from script.ci.pr_readiness import (
    FormalReviewRequest,
    require_clear_formal_reviews,
    require_resolved_threads,
)
from script.ci.review_preflight import (
    GITHUB_ACTIONS_BOT_ID,
    GITHUB_ACTIONS_BOT_LOGIN,
    preflight,
)

REVIEW_COMMAND = "/oep-reviewer review"
UPSTREAM_REPOSITORY = "patrickvorgers/open-energy-planner"
MAX_PAGES = 10
STATE_PREFIX = "<!-- oep-review-state:"
MAX_QUOTA_QUERIES = 8
MAX_CODERABBIT_REQUESTS = 2
TERMINAL = {"complete", "blocked", "superseded"}
PHASES = TERMINAL | {"sending", "quota", "coderabbit", "greptile", "kody", "codex", "waiting"}
REPLY_TIMEOUT = timedelta(minutes=15)
REVIEW_TIMEOUT = timedelta(hours=2)
REQUEST_TIMEOUT = timedelta(days=7)
PUBLIC_FAILURE_MESSAGES = {
    "requester": "The original review request or its requester authority could not be verified. Check the request comment and the requester's current PR authorship or repository write access, then request review again.",
    "publisher": "The provider command account could not be verified. Ask a repository administrator to check the OEP_REVIEW_COMMAND_TOKEN secret and its repository access before requesting review again.",
    "blocked": "Review prerequisites could not be verified. Inspect the current checks and resolved findings before requesting review again.",
    "sending": "Command publication could not be confirmed. Inspect the PR request markers before any retry.",
    "quota": "CodeRabbit availability could not be verified. Inspect the quota reply and workflow before any retry.",
    "coderabbit": "CodeRabbit completion could not be verified. Inspect its check and findings before any retry.",
    "kody": "Kody completion could not be verified. Inspect its check and findings before any retry.",
    "greptile": "Greptile completion could not be verified. Inspect its check, published summary and findings before any retry.",
    "codex": "Codex completion could not be verified. Inspect its published code-review state and account allowance before any retry.",
    "waiting": "CodeRabbit retry evidence could not be verified. Inspect the reported retry time before any retry.",
    "retry": "CodeRabbit supplied no usable retry time. Inspect its quota reply before requesting another review.",
}
PROVIDER_BOT_LOGINS = (
    "coderabbitai[bot]",
    "greptile-apps[bot]",
    "kody-ai[bot]",
    "chatgpt-codex-connector[bot]",
)
KODY_WARNING_SUMMARY = (
    r'- Agent "generalist" could not verify [1-9][0-9]{0,5} finding\(s\) '
    r"— they were not posted and the review did not complete"
)
# Match the entire observed non-review publication, including its stock guide.
# Additional prose, links, or findings must go through the ordinary feedback guard.
KODY_WARNING_NOTICE = """# Kody Review Complete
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
KODY_WARNING_RECEIPT = (
    r"<!-- kody-codereview-completed-([0-9]{13})-[a-z0-9]{1,32} -->\n"
    r"<!-- kody-codereview -->\n&#8203;"
)
CODERABBIT_REPLY_MARKER = "<!-- This is an auto-generated reply by CodeRabbit -->"
CODERABBIT_QUOTA_HEADER = f"<!-- coderabbit-ai-generated:v1 -->\n\n{CODERABBIT_REPLY_MARKER}\n"
CODERABBIT_RATE_LIMIT_PHRASES = (
    "Review limit reached",
    "You've used all free OSS reviews for now",
)
CODERABBIT_RATE_LIMIT_RETRY = (
    r"(?:Next included review available in|available in|Please wait)\s+"
    r"([1-9][0-9]{0,4})\s+(seconds?|minutes?|hours?)"
)
CODERABBIT_QUOTA_SUBJECT = r"CodeRabbit review (?:quota|(?:rate )?limit)"
CODERABBIT_QUOTA_ACKNOWLEDGEMENT = (
    r"(?:@[a-zA-Z0-9][a-zA-Z0-9-]{0,38}|`@[a-zA-Z0-9][a-zA-Z0-9-]{0,38}`) "
    r"I[’']ll (?:check|verify|look up) "
    r"[a-zA-Z0-9][a-zA-Z0-9 ,’'-]{0,159}\."
)
CODERABBIT_LEARNING_HEADER = "<details>\n<summary>Learnings added</summary>\n"
CODERABBIT_PLAN_INTRO = (
    r"Your (?:plan|\[plan\]\([^)]+\)) includes PR reviews "
    r"subject to (?:rate limits|\[rate limits\]\([^)]+\))\. "
)
CODERABBIT_MODERN_STATUS_PHRASE = (
    r"Reviews are available now|(?:More )?reviews will be available in"
)
CODERABBIT_QUOTA_STATUS = (
    r"(?:^|(?<=\. ))(?:More reviews|Reviews) will be available in ([1-9][0-9]{0,4}) (minutes)\.$"
)
CODERABBIT_AVAILABLE_LINE = rf"(?:{CODERABBIT_PLAN_INTRO})?Reviews are available now\."
GREPTILE_CREDIT_DENIAL = (
    r"Your organization has run out of review credits\. "
    r"\[Add credits\]\(https://app\.greptile\.com/-/switch-tenant\?"
    r"tenant=[a-zA-Z0-9_-]+&next=%2Fsettings%2Fbilling\) to resume code reviews\.\n\n"
    r"<!-- greptile-credit-pause:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12} -->\n?"
)
PROVIDER_COMMAND = (
    r"(?m)^@(?:coderabbitai|kody|codex|greptileai|greptile)"
    r"(?:\s+(?:review(?: this draft| --force)?|start-review|rate limit))?\s*$"
)
ADD_COMMENT = """
mutation($subject: ID!, $body: String!, $key: String!) {
  addComment(input: {subjectId: $subject, body: $body, clientMutationId: $key}) {
    commentEdge { node { id databaseId body createdAt } }
  }
}
"""
UPDATE_COMMENT = """
mutation($id: ID!, $body: String!) {
  updateIssueComment(input: {id: $id, body: $body}) { issueComment { id body } }
}
"""


class CommandAccountError(VerificationError):
    """Reject an unavailable or unauthorized user credential without exposing its response."""


class RequesterAuthorityError(VerificationError):
    """Identify a missing or unverifiable original request without exposing API details."""


def require_command_account(repository, state, client, publisher):
    """Verify a separate user credential and keep one account across a durable request."""
    try:
        _require_separate_publisher(state, client, publisher)
        user = publisher.get("user")
        if not _positive_user_id(user) or not repository_writer(repository, user, client):
            raise VerificationError("The command account is not authorized")
        if state.get("publisher_id", user["id"]) != user["id"]:
            raise VerificationError("The command account is not authorized")
    except VerificationError:
        raise CommandAccountError("Provider command account could not be verified") from None
    return user["id"]


def _require_separate_publisher(state, client, publisher):
    """Require a dedicated credential and retain the established publisher for later steps."""
    if publisher is None or publisher is client:
        raise VerificationError("A separate command credential is required")
    if state["sequence"] > 0 and "publisher_id" not in state:
        raise VerificationError("A separate command credential is required")


def _positive_user_id(user):
    """Check the account type and numeric identity before any permission read."""
    return user.get("type") == "User" and type(user.get("id")) is int and user["id"] > 0


def is_bot(comment, login):
    """Trust provider identities from GitHub metadata rather than comment content."""
    user = comment.get("user", {})
    return isinstance(user, dict) and user.get("login") == login and user.get("type") == "Bot"


def comments_for(repository, number, client):
    """Read complete bounded comment history, rejecting duplicate or incomplete metadata."""
    return review_comments(repository, number, client)


def instant(value):
    """Parse a timezone-aware wire timestamp and normalize it to UTC."""
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise VerificationError("Review evidence requires aware timestamps")
    return parsed.astimezone(UTC)


def _require_durable_counters(state):
    """Validate the counters and fallback flags before using request or budget comparisons."""
    if any(
        type(state.get(field)) is not int or state[field] < 0
        for field in (
            "request",
            "consumed",
            "sequence",
            "command",
            "checks_after",
            "queries",
            "reviews",
        )
    ):
        raise VerificationError("Invalid durable review state")
    if type(state.get("kody_used")) is not bool or any(
        type(state.get(field, False)) is not bool for field in ("greptile_used", "codex_used")
    ):
        raise VerificationError("Invalid durable review state")
    if (
        state["queries"] > MAX_QUOTA_QUERIES
        or state["reviews"] > MAX_CODERABBIT_REQUESTS
        or state["consumed"] < state["request"]
    ):
        raise VerificationError("Invalid durable review state")


def _require_state_provenance(state):
    """Validate stored feedback and publication identity when the state contains them."""
    if "feedback_digest" in state and (
        not isinstance(state["feedback_digest"], str)
        or re.fullmatch(r"[0-9a-f]{64}", state["feedback_digest"]) is None
    ):
        raise VerificationError("Invalid durable review state")
    if "publisher_id" in state and (
        type(state["publisher_id"]) is not int or state["publisher_id"] <= 0
    ):
        raise VerificationError("Invalid durable review state")


def _require_state_credit(state):
    """Accept chronologically valid Greptile credit evidence for an eligible fallback."""
    if "greptile_credit" not in state:
        return
    evidence = state["greptile_credit"]
    if (
        state["target"] not in {"kody", "codex"}
        or not isinstance(evidence, list)
        or len(evidence) != 3
    ):
        raise VerificationError("Invalid durable Greptile credit evidence")
    refusal, command, received = evidence
    if not _credit_receipt_follows_command(refusal, command) or not isinstance(received, str):
        raise VerificationError("Invalid durable Greptile credit evidence")
    if instant(received) > instant(state["sent"]):
        raise VerificationError("Invalid durable Greptile credit evidence")


def _credit_receipt_follows_command(refusal, command):
    """Verify a refusal's numeric ID follows the matching provider command."""
    return type(refusal) is int and type(command) is int and refusal > command > 0


def parse_durable_state(body):
    """Decode an authenticated state envelope and retain the defaults for older receipts."""
    raw, separator, _ = body[len(STATE_PREFIX) :].partition(" -->\n")
    if not separator or len(raw) > 4000:
        raise VerificationError("Invalid review state envelope")
    state = json.loads(raw)
    if (
        not isinstance(state, dict)
        or state.get("phase") not in PHASES
        or state.get("target") not in {"quota", "coderabbit", "greptile", "kody", "codex"}
    ):
        raise VerificationError("Invalid durable review state")
    _require_durable_counters(state)
    _require_state_provenance(state)
    state.setdefault("greptile_used", False)
    state.setdefault("codex_used", False)
    _require_state_credit(state)
    sha(state["head"])
    sha(state["base"])
    for field in ("started", "sent"):
        instant(state[field])
    if state["resume"] is not None:
        instant(state["resume"])
    return state


def confirmed_comment(response, body):
    """Validate the acknowledged GraphQL comment without guessing its state or identity."""
    if response.get("errors"):
        raise VerificationError("Review command publication was not confirmed")
    try:
        result = response["data"]["addComment"]["commentEdge"]["node"]
    except (KeyError, TypeError):
        raise VerificationError("Review command publication was not confirmed") from None
    if not _published_identity_matches(result, body):
        raise VerificationError("Review command publication was not confirmed")
    try:
        instant(result["createdAt"])
    except (ValueError, TypeError):
        raise VerificationError("Review command publication was not confirmed") from None
    return result


def _published_identity_matches(result, body):
    """Require the acknowledged comment to carry both IDs and the exact submitted text."""
    if not isinstance(result, dict) or result.get("body") != body:
        return False
    return (
        isinstance(result.get("id"), str)
        and type(result.get("databaseId")) is int
        and isinstance(result.get("createdAt"), str)
    )


def read_state(comments):
    """Load the latest controller-owned state without trusting contributor-authored markers."""
    states = []
    for comment in comments:
        if not comment["body"].startswith(STATE_PREFIX):
            continue
        if (
            not is_bot(comment, GITHUB_ACTIONS_BOT_LOGIN)
            or comment["user"].get("id") != GITHUB_ACTIONS_BOT_ID
        ):
            continue
        state = parse_durable_state(comment["body"])
        state["node_id"] = comment["node_id"]
        states.append((comment["id"], state))
    return max(states, key=lambda item: item[0])[1] if states else None


def save_state(state, subject, client):
    """Persist an intent before sending and retain one readable status comment per request."""
    stored = {key: value for key, value in state.items() if key != "node_id"}
    body = (
        f"{STATE_PREFIX}{json.dumps(stored, sort_keys=True)} -->\n"
        '## <img src="https://raw.githubusercontent.com/patrickvorgers/open-energy-planner/'
        "39f6ee5f559df8a5b493884fd3b5a4ce93394188/"
        'custom_components/open_energy_planner/brand/icon.png" '
        'alt="OEP logo" width="24" height="24"> OEP review\n\n'
        f"Revision: `{state['head']}`\n\n"
        f"Status: {state['phase'].capitalize()}\n\n{state['message']}\n\n"
        "This request does not mark the PR Ready or start candidate CI. "
        "All review findings still require evaluation and disposition."
    )
    if state.get("node_id"):
        response = client.post(
            "graphql",
            {"query": UPDATE_COMMENT, "variables": {"id": state["node_id"], "body": body}},
        )
        if response.get("errors"):
            raise VerificationError("Review status update was not confirmed")
        try:
            result = response["data"]["updateIssueComment"]["issueComment"]
        except (KeyError, TypeError):
            raise VerificationError("Review status update was not confirmed") from None
        if (
            not isinstance(result, dict)
            or result.get("id") != state["node_id"]
            or result.get("body") != body
        ):
            raise VerificationError("Review status update was not confirmed")
    else:
        result = add_comment(subject, body, f"oep-review-state-{state['request']}", client)
        state["node_id"] = result["id"]


def block_request(state, subject, client, category=None):
    """Publish only an owned bounded failure category, never an exception's arbitrary value."""
    message = PUBLIC_FAILURE_MESSAGES.get(
        category or state["phase"], PUBLIC_FAILURE_MESSAGES["blocked"]
    )
    state.update(phase="blocked", message=message)
    save_state(state, subject, client)
    return False


def _record_publication(step, identifier, created):
    """Keep the in-memory outbox pending until its durable confirmation is acknowledged."""
    state = step.state
    confirmed = {
        **state,
        "phase": state["target"],
        "command": identifier,
        "sent": created,
        "message": f"Waiting for {state['target']}. Request comment: {identifier}.",
    }
    save_state(confirmed, step.subject, step.client)
    state.update(confirmed)


def add_comment(subject, body, key, client):
    """Create a fixed-purpose PR comment and verify the mutation without automatic retries."""
    response = client.post(
        "graphql",
        {"query": ADD_COMMENT, "variables": {"subject": subject, "body": body, "key": key}},
    )
    return confirmed_comment(response, body)


def _quota_retry_time(wait, created):
    """Convert the observed retry interval to the same bounded absolute time."""
    amount = int(wait[1])
    seconds = amount * {"second": 1, "minute": 60, "hour": 3600}[wait[2].rstrip("s")]
    if not 0 < seconds <= REQUEST_TIMEOUT.total_seconds():
        raise VerificationError("Invalid provider retry interval")
    return created + timedelta(seconds=seconds)


QUOTA_HIDDEN_HTML = (
    r"(?<!`)(`+)(?!`)([^\n]*?)(?<!`)\1(?!`)"
    r"|<!--.*?(?:-->|\Z)|<(/?)(details|blockquote|pre|code)\b[^<>]*>"
)
QUOTA_MARKDOWN_QUOTE = r"(?m)^ {0,3}>[^\n]*(?:\n(?![ \t]*(?:$|<))[^\n]+)*"
QUOTA_FINDINGS = r"\b(?:partial findings|review findings?)\b|\[p[0-9]+\]"
QUOTA_NOTICE_EXCLUSIONS = (
    rf"^[ \t]*(?:>|```|~~~|<|---)|{CODERABBIT_MODERN_STATUS_PHRASE}|rate limit exceeded|"
    r"you're currently rate limited|you've used all free oss reviews for now|review limit reached|"
    rf"{QUOTA_FINDINGS}"
)


def _next_learning_fence(marker, fence):
    """Track opening or closing of a fenced block, ignoring mismatched fences."""
    if fence is None:
        return marker[1]
    if marker[1].startswith(fence) and not marker[2].strip():
        return None
    return fence


def _quota_without_fences(message):
    """Remove Markdown code blocks, preserving their paragraph boundaries."""
    visible = []
    fence = None
    for line in message.splitlines():
        marker = re.fullmatch(r" {0,3}(`{3,}|~{3,})(.*)", line)
        if marker is not None:
            fence = _next_learning_fence(marker, fence)
        elif fence is None:
            visible.append("" if re.match(r" {0,3}\t| {4}", line) else line)
    return "\n".join(visible) if fence is None else None


def _quota_quote(match):
    """Pass complete Markdown quote paragraphs to the same filter as HTML quotes."""
    paragraph = re.sub(r"(?m)^ {0,3}>[ ]?", "", match[0])
    return "<blockquote>" + paragraph.replace("<", "&lt;") + "</blockquote>"


def _quota_visible_html(message):
    """Remove opaque HTML blocks and preserve standalone quoted review warnings."""
    visible = []
    blocks = []
    offset = 0
    for tag in re.finditer(QUOTA_HIDDEN_HTML, message, re.IGNORECASE | re.DOTALL):
        if not blocks:
            visible.append(message[offset : tag.start()])
        offset = tag.end()
        if not _quota_html_boundary(blocks, tag, visible, message):
            return None
    if blocks:
        return None
    visible.append(message[offset:])
    return "".join(visible)


def _quota_html_boundary(blocks, tag, visible, message):
    """Track quote and code nesting without treating inline code as HTML."""
    if tag[4] is None:
        if tag[2] is not None and not blocks:
            visible.append(tag[2] if re.fullmatch(r"@[\w-]+", tag[2]) else "…")
        return True
    if not tag[3]:
        blocks.append((tag[4].lower(), tag.end()))
        return True
    return _quota_close_html_block(blocks, tag, message, visible)


def _quota_close_html_block(blocks, tag, message, visible):
    """Preserve a findings warning only when it is a standalone quote."""
    name = tag[4].lower()
    if not blocks or blocks[-1][0] != name:
        return False
    _, start = blocks.pop()
    if name == "blockquote" and not blocks:
        quote = re.sub(r"<[^<>]*>", " ", message[start : tag.start()])
        if re.search(QUOTA_FINDINGS, " ".join(quote.split()), re.IGNORECASE):
            visible.append("\nPartial findings\n")
    return True


def _quota_plan_message(message):
    """Collect visible text without depending on the surrounding panel layout."""
    without_code = _quota_without_fences(message)
    if without_code is None:
        return None
    quotes = re.sub(QUOTA_MARKDOWN_QUOTE, _quota_quote, without_code)
    return _quota_visible_html(re.sub(r"(?m)^[ \t]*---[ \t]*$", "", quotes))


def _quota_plan_prefix(prefix):
    """Permit the acknowledgement, plain notices and its supported optional learning note."""
    if not prefix:
        return True
    acknowledgement, _, note = prefix.partition("\n")
    if re.fullmatch(CODERABBIT_QUOTA_ACKNOWLEDGEMENT, acknowledgement) is None or re.search(
        rf"{CODERABBIT_MODERN_STATUS_PHRASE}|rate limit exceeded|you're currently rate limited",
        acknowledgement,
        re.IGNORECASE,
    ):
        return False
    note = note.strip("\n")
    if not note:
        return True
    return re.search(QUOTA_NOTICE_EXCLUSIONS, note, re.IGNORECASE | re.MULTILINE) is None


def _unmarked_quota_reply(body, message, created):
    """Reject unmarked modern quota messages while preserving legacy formats."""
    if CODERABBIT_LEARNING_HEADER in message or "<!-- coderabbit-ai-generated:v1 -->" in message:
        return "unknown", None
    return _legacy_quota_reply(body, created)


def _quota_status_line(line):
    """Normalize the final visible paragraph without interpreting indented code as a status."""
    if re.match(r" {0,3}\t| {4}", line):
        return ""
    line = line.strip()
    paragraph = re.fullmatch(r'<p(?: dir="auto")?>(.*)</p>', line)
    if paragraph is not None:
        line = re.sub(r'</?(?:strong|em)>|</?a(?:\s+(?:href|rel)="[^"<>]*")*>', "", paragraph[1])
    return line


def _malformed_quota_message(message):
    """Recognize modern quota text so it cannot fall back to legacy matching."""
    return (
        "Your [plan]" in message
        or "<summary>Learnings added</summary>" in message
        or bool(re.search(CODERABBIT_QUOTA_SUBJECT, message))
        or bool(re.search(CODERABBIT_MODERN_STATUS_PHRASE, message, re.IGNORECASE))
    )


def _visible_quota_reply(visible, created):
    """Classify the last visible status or a previously supported exhaustion notice."""
    prefix, _, conclusion = visible.rstrip("\n").rpartition("\n")
    status_line = _quota_status_line(conclusion)
    wait = re.search(CODERABBIT_QUOTA_STATUS, status_line)
    if wait is not None and not re.search(
        QUOTA_NOTICE_EXCLUSIONS,
        prefix + "\n" + status_line[: wait.start()],
        re.IGNORECASE | re.MULTILINE,
    ):
        return "limited", _quota_retry_time(wait, created)
    if _is_coderabbit_rate_limit(visible) and not re.search(QUOTA_FINDINGS, visible, re.IGNORECASE):
        return _rate_limit_reply(visible, created)
    if re.fullmatch(CODERABBIT_AVAILABLE_LINE, status_line) and _quota_plan_prefix(
        prefix.strip("\n")
    ):
        return "available", None
    return None


def quota_reply(body, created):
    """Read the provider's final quota line outside the optional learning content."""
    body = body.replace("\r\n", "\n")
    message = body.removeprefix(CODERABBIT_QUOTA_HEADER)
    if message == body:
        if _is_coderabbit_rate_limit(body):
            return _rate_limit_reply(body, created)
        return _unmarked_quota_reply(body, message, created)
    visible = _quota_plan_message(message)
    if visible is None:
        return "unknown", None
    observed = _visible_quota_reply(visible, created)
    if observed is not None:
        return observed
    # A malformed plan reply must not acquire authority through legacy substring matching.
    if visible.rstrip("\n") != message.rstrip("\n") or _malformed_quota_message(message):
        return "unknown", None
    return _legacy_quota_reply(body, created)


def _is_coderabbit_rate_limit(body):
    """Recognize quota exhaustion from either observed CodeRabbit phrase."""
    return any(phrase in body for phrase in CODERABBIT_RATE_LIMIT_PHRASES)


def _rate_limit_reply(body, created):
    """Treat either observed CodeRabbit rate-limit phrase as confirmed quota exhaustion."""
    wait = re.search(CODERABBIT_RATE_LIMIT_RETRY, body)
    return "limited", _quota_retry_time(wait, created) if wait else None


def _legacy_quota_reply(body, created):
    """Classify the earlier CodeRabbit availability and rate-limit formats."""
    available = (
        "Reviews are available now." in body
        and "Your [plan](https://docs.coderabbit.ai/management/plans) includes PR reviews" in body
    )
    limited = "You're currently rate limited" in body or "Rate limit exceeded" in body
    wait = re.search(r"(?:available in|Please wait)\s+(\d+)\s+(seconds?|minutes?|hours?)", body)
    if available != limited:
        if available:
            return "available", None
        return "limited", _quota_retry_time(wait, created) if wait else None
    if available or re.search(
        r"\b(?:quota|rate.limit|allowance|availability)\b", body, re.IGNORECASE
    ):
        return "unknown", None
    return "unrelated", None


def provider_active(checks):
    """Recognize current-head in-flight provider work before any additional command."""
    return any(
        row.get("app", {}).get("id")
        in {CODERABBIT_APP_ID, GREPTILE_APP_ID, KODY_APP_ID, CODEX_APP_ID}
        and row.get("status") != "completed"
        for row in checks
    )


FALLBACK_PROVIDERS = ("greptile", "kody", "codex")


def fallback_target(phase):
    """Choose the next eligible provider without restarting an older review phase."""
    start = FALLBACK_PROVIDERS.index(phase) + 1 if phase in FALLBACK_PROVIDERS else 0
    return next(
        provider
        for provider in FALLBACK_PROVIDERS[start:]
        if provider == "codex" or environ.get(f"OEP_{provider.upper()}_PAUSED") != "true"
    )


def greptile_credit_reply(row, command, sent):
    """Recognize only the observed unedited refusal from the real Greptile app."""
    return (
        row["id"] > command
        and provider_comment(row, "greptile-apps[bot]", GREPTILE_BOT_ID, GREPTILE_APP_ID)
        and re.fullmatch(GREPTILE_CREDIT_DENIAL, row["body"]) is not None
        and isinstance(row.get("updated_at"), str)
        and instant(row["created_at"]) >= instant(sent)
        and instant(row["created_at"]) == instant(row.get("updated_at"))
    )


def require_credit_evidence(evidence, comments, *, published_id=None):
    """Revalidate the exact refusal recorded before sending or recovering a Codex command."""
    identifier, command, sent = evidence
    matches = [row for row in comments if greptile_credit_reply(row, command, sent)]
    if len(matches) != 1 or matches[0]["id"] != identifier:
        raise VerificationError("Greptile credit evidence changed before Codex confirmation")
    if any(
        row["id"] > command and row["id"] != published_id and provider_command_comment(row)
        for row in comments
    ):
        raise VerificationError("Another provider command makes this request ambiguous")


def provider_command_comment(row):
    """Detect a provider command outside this controller's current publication."""
    return not is_bot(row, GITHUB_ACTIONS_BOT_LOGIN) and re.search(PROVIDER_COMMAND, row["body"])


def _is_empty_codex_progress(codex):
    """Accept only in-progress states with no positive finding claim."""
    if not codex or codex.get("status") not in ("in_progress", "running"):
        return False
    return all(
        value is None or value is False
        for value in (codex.get("has_any_findings"), codex.get("has_unresolved_findings"))
    )


def _codex_progress_after_receipt(state, comments, published):
    """Identify an authenticated same-head progress publication with no reported findings."""
    codex = codex_review_state(comments, state["head"])
    if not _is_empty_codex_progress(codex):
        return None
    progress = [
        row
        for row in comments
        if row["id"] > published["id"]
        and provider_comment(row, "chatgpt-codex-connector[bot]", CODEX_BOT_ID, CODEX_APP_ID)
        and row["body"].startswith("<!-- codex-pull-request-review-summary -->\n")
        and instant(row["created_at"]) >= instant(published["created_at"])
    ]
    return progress[0] if len(progress) == 1 else None


def require_recovery_feedback(state, comments, published):
    """Accept unchanged evidence or one authenticated progress update after publication."""
    if feedback_digest(comments) == state["feedback_digest"]:
        return
    progress = (
        _codex_progress_after_receipt(state, comments, published)
        if state["target"] == "codex"
        else None
    )
    if progress is not None:
        previous_comments = [row for row in comments if row["id"] != progress["id"]]
        if feedback_digest(previous_comments) == state["feedback_digest"]:
            return
    raise VerificationError("Provider feedback changed during command recovery")


def feedback_digest(comments):
    """Fingerprint bounded provider publications without storing their bodies in durable state.

    Include edit metadata and content so an older comment edited in place cannot
    bypass the guard, even within GitHub's timestamp resolution. Missing or
    inconsistent publication timestamps require inspection rather than fallback.
    """
    digest = sha256()
    for comment in sorted(comments, key=lambda row: row["id"]):
        if not any(is_bot(comment, login) for login in PROVIDER_BOT_LOGINS):
            continue
        try:
            created = instant(comment["created_at"])
            updated = instant(comment["updated_at"])
        except (KeyError, TypeError, ValueError):
            raise VerificationError("Provider comment edit evidence is unavailable") from None
        if updated < created:
            raise VerificationError("Provider comment edit evidence is inconsistent")
        digest.update(
            json.dumps(
                [comment["id"], comment["body"], created.isoformat(), updated.isoformat()]
            ).encode("utf-8")
        )
    return digest.hexdigest()


def _require_no_provider_review(row, state):
    """Reject fresh, uncertain or unclassified review evidence before fallback."""
    if row.get("commit_id") == state["head"] and any(
        is_bot(row, login) for login in PROVIDER_BOT_LOGINS
    ):
        try:
            submitted = instant(row["submitted_at"])
        except (KeyError, ValueError, TypeError):
            raise VerificationError("Provider review publication is uncertain") from None
        if submitted >= instant(state["sent"]):
            raise VerificationError("Published provider review needs evaluation before fallback")


def _record_review_row(row, seen):
    """Reject duplicate or incomplete metadata before admitting an outside-diff review."""
    if not isinstance(row, dict) or type(row.get("id")) is not int:
        raise VerificationError("Incomplete or duplicate provider review history")
    if row["id"] in seen:
        raise VerificationError("Incomplete or duplicate provider review history")
    seen.add(row["id"])


@dataclass(frozen=True)
class FeedbackCheck:
    """Repository, PR and client context for provider feedback validation."""

    repository: str
    number: int
    state: dict
    client: object


def require_no_unclassified_feedback(check, comments):
    """Stop technical fallback when new provider feedback needs operator evaluation.

    A terminal check is not proof that no partial review or outside-diff finding
    was published. Do not infer disposition from comment text or resolved flags.
    """
    if check.state.get("feedback_digest") != feedback_digest(comments):
        raise VerificationError("Provider feedback needs evaluation before any fallback")
    seen = set()
    for page in range(1, MAX_PAGES + 1):
        rows = check.client.get_list(
            f"repos/{check.repository}/pulls/{check.number}/reviews?per_page=100&page={page}"
        )
        if not isinstance(rows, list) or len(rows) > 100:
            raise VerificationError("Invalid provider review history")
        for row in rows:
            _record_review_row(row, seen)
            _require_no_provider_review(row, check.state)
        if len(rows) < 100:
            return
    raise VerificationError("Provider review history exceeds the page limit")


def kody_request_command(checks):
    """Select a Kody command from validated current-head provider checks.

    Returns:
        The default ``@kody start-review`` command when Kody has no evidence or
        only automatic-disabled skips. Exact merge-only skips select
        ``@kody review --force``.

    Raises:
        VerificationError: Kody has active, completed review or unrecognized
            skip evidence that requires inspection before another request.
    """
    command = "@kody start-review"
    for check in checks:
        if check.get("app", {}).get("id") != KODY_APP_ID:
            continue
        if _kody_requires_force(check):
            command = "@kody review --force"
    return command


def _kody_requires_force(check):
    """Classify the two exact completed skip responses accepted for a Kody request."""
    message = "Kody already has evidence for this revision. Inspect it first"
    output = check.get("output") or {}
    identity = check.get("name"), check.get("status"), check.get("conclusion")
    if identity != ("Kody Code Review", "completed", "skipped"):
        raise VerificationError(message)
    if output.get("title") != "Code Review Skipped":
        raise VerificationError(message)
    summary = output.get("summary")
    if summary == "Only Merge Commits (All new commits identified as merge commits)":
        return True
    if (
        summary
        == "Automated Review is disabled — Enable 'Automated Code Review' in General Settings"
    ):
        return False
    raise VerificationError(message)


def require_revision(repository, number, state, client):
    """Recheck the live Draft, current main, ancestry and cheap gates before each provider command."""
    current = client.get(f"repos/{repository}/pulls/{number}")
    if not _unchanged_draft(current, state):
        raise VerificationError("Frozen Draft or main revision changed")
    if not _upstream_main_target(current.get("base"), repository):
        raise VerificationError("Frozen Draft or main revision changed")
    if current.get("user", {}).get("login") == "dependabot[bot]":
        raise VerificationError("Frozen Draft or main revision changed")
    if not _main_matches(repository, state["base"], client):
        raise VerificationError("Frozen Draft or main revision changed")
    require_included_base(repository, state["head"], state["base"], client)
    changed_files(repository, number, current, client)
    checks = current_checks(repository, state["head"], client)
    require_prerequisites(checks)
    return current, checks


def _upstream_main_target(base, repository):
    """Recognize the expected repository and main ref without assuming nested shapes."""
    if not isinstance(base, dict) or not isinstance(base.get("repo"), dict):
        return False
    return base["repo"].get("full_name") == repository and base.get("ref") == "main"


def _main_matches(repository, base, client):
    """Re-read live main instead of relying on the PR's reported base."""
    return client.get(f"repos/{repository}/git/ref/heads/main").get("object", {}).get("sha") == base


def command_marker(state):
    """Identify one durable provider action across worker restarts and uncertain HTTP responses."""
    return f"<!-- oep-review-command:{state['request']}:{state['sequence']} -->"


def _is_coderabbit_availability_comment(body):
    """Recognize the authenticated reply marker and either rate-limit phrase."""
    return CODERABBIT_REPLY_MARKER in body or _is_coderabbit_rate_limit(body)


def _recognized_availability_reply(state, comments, reply):
    """Match one attributable reply to the immediately preceding CodeRabbit command."""
    if state["phase"] not in {"quota", "coderabbit"} or not is_bot(reply, "coderabbitai[bot]"):
        raise VerificationError("Validated CodeRabbit availability reply changed")
    if reply not in comments or reply["id"] <= state["command"]:
        raise VerificationError("Validated CodeRabbit availability reply changed")
    created = instant(reply["created_at"])
    if created < instant(state["sent"]):
        raise VerificationError("Validated CodeRabbit availability reply changed")
    if not _is_coderabbit_availability_comment(reply["body"]):
        raise VerificationError("Validated CodeRabbit availability reply changed")
    return quota_reply(reply["body"], created)[0]


def _availability_authorizes(phase, target, availability):
    """Tie an availability reply to the authorized next command."""
    if availability not in {"available", "limited"}:
        return False
    expected = {
        "quota": availability,
        "coderabbit": "available",
        fallback_target(phase): "limited",
    }
    return expected.get(target) == availability


def require_previous_feedback(state, comments, target, availability_reply):
    """Validate the preceding command's evidence before acknowledging one known quota reply.

    Only that exact, newly published reply may differ from the previous digest.
    Never absorb concurrent partial feedback into the next command's baseline.
    """
    previous_comments = comments
    if availability_reply is not None:
        availability = _recognized_availability_reply(state, comments, availability_reply)
        if not _availability_authorizes(state["phase"], target, availability):
            raise VerificationError("CodeRabbit availability does not authorize this command")
        previous_comments = [row for row in comments if row["id"] != availability_reply["id"]]
    if state["sequence"] > 0 and state.get("feedback_digest") != feedback_digest(previous_comments):
        raise VerificationError("Provider feedback changed since the preceding command")


def _reserve_provider_command(state, target, checks, comments):
    """Consume the authorized provider allowance and prepare its exact command.

    Returns the command and its provider-specific Kody text when applicable.
    Mutates the counter or usage flag in the pending outbox state.
    """
    kody_command = None
    if target == "quota":
        if state["queries"] >= MAX_QUOTA_QUERIES:
            raise VerificationError("Quota checks reached the bounded request limit")
        state["queries"] += 1
        command = "@coderabbitai rate limit"
    elif target == "coderabbit":
        if state["reviews"] >= MAX_CODERABBIT_REQUESTS:
            raise VerificationError("CodeRabbit attempts reached the bounded request limit")
        state["reviews"] += 1
        command = f"@coderabbitai review\n<!-- oep-coderabbit-head:{state['head']} -->"
    elif target == "kody":
        if state["kody_used"]:
            raise VerificationError("Kody was already requested for this revision")
        kody_command = kody_request_command(checks)
        state["kody_used"] = True
        command = f"{kody_command}\n<!-- oep-kody-head:{state['head']} -->"
    elif target in {"greptile", "codex"}:
        if state[f"{target}_used"]:
            raise VerificationError("This provider was already requested for this revision")
        if any(
            f"<!-- oep-{target}-head:{state['head']} -->" in row["body"].splitlines()
            for row in comments
        ):
            raise VerificationError("This provider already has a same-head request")
        state[f"{target}_used"] = True
        provider_command = (
            "@greptileai review this draft" if target == "greptile" else "@codex review"
        )
        command = f"{provider_command}\n<!-- oep-{target}-head:{state['head']} -->"
    else:
        raise VerificationError("Unknown review provider")
    return command, kody_command


class _ProviderEvidence:
    """Hold the exact provider checks and comments observed in one read."""

    def __init__(self, checks, comments):
        """Retain the evidence views captured together."""
        self.checks = checks
        self.comments = comments


class _ProposedCommand:
    """Keep the request's old publication boundary when the durable state advances."""

    def __init__(self, state, target, availability_reply, credit_reply):
        """Capture the previous durable evidence before advancing state."""
        self.target = target
        self.availability_reply = availability_reply
        self.credit_reply = credit_reply
        self.previous_sent = state["sent"]
        self.previous_command = state["command"]
        self.previous_checks = state["checks_after"]
        self.previous_phase = state["phase"]
        self.head = state["head"]
        self.warning_check = None
        self.fallback = target in FALLBACK_PROVIDERS
        self.reassessment_before = (
            instant(state["started"])
            if target == "greptile" and state["phase"] == "quota" and availability_reply is not None
            else None
        )


def _credit_fallback_evidence(step, evidence, request):
    """Authorize a verified Greptile credit refusal against the current provider state."""
    state = step.state
    if state["phase"] != "greptile" or request.target != fallback_target("greptile"):
        raise VerificationError("Greptile credit evidence does not authorize this command")
    credit_evidence = [request.credit_reply["id"], state["command"], state["sent"]]
    require_credit_evidence(credit_evidence, evidence.comments)
    prior_comments = [row for row in evidence.comments if row != request.credit_reply]
    require_no_unclassified_feedback(
        FeedbackCheck(step.repository, step.number, state, step.client), prior_comments
    )
    require_clear_formal_reviews(
        FormalReviewRequest(step.repository, step.number, state["head"], state["base"], step.client)
    )
    if greptile_completed_check(evidence.checks):
        raise VerificationError("Greptile review publication is still possible")
    return credit_evidence


def _require_command_feedback(step, evidence, request, prior_comments):
    """Keep credit refusal and the ordinary previous-provider evidence distinct."""
    state = step.state
    if request.credit_reply is not None:
        return _credit_fallback_evidence(step, evidence, request)
    require_previous_feedback(state, prior_comments, request.target, request.availability_reply)
    if request.fallback:
        prior_comments = [row for row in prior_comments if row != request.availability_reply]
        require_no_unclassified_feedback(
            FeedbackCheck(step.repository, step.number, state, step.client), prior_comments
        )
        require_clear_formal_reviews(
            FormalReviewRequest(
                step.repository,
                step.number,
                state["head"],
                state["base"],
                step.client,
                reassessment_before=request.reassessment_before,
            )
        )
    return None


def _publication_snapshot(step):
    """Reconfirm the current revision and evidence after persisting an outbox intent."""
    state = step.state
    _, final_checks = require_revision(step.repository, step.number, state, step.client)
    require_resolved_threads(step.repository, step.number, step.client)
    if provider_active(final_checks):
        raise VerificationError("A provider started before command publication")
    final_comments = comments_for(step.repository, step.number, step.client)
    final_codex = codex_review_state(final_comments, state["head"])
    if final_codex and final_codex.get("status") != "completed":
        raise VerificationError("Codex started before command publication")
    if feedback_digest(final_comments) != state["feedback_digest"]:
        raise VerificationError("Provider feedback changed before command publication")
    return _ProviderEvidence(final_checks, final_comments)


def _require_fallback_publication(step, evidence, request, credit_evidence):
    """Revalidate fallback evidence against the snapshot taken after saving the intent."""
    state = step.state
    if not request.fallback:
        return
    if credit_evidence is not None:
        require_credit_evidence(credit_evidence, evidence.comments)
        if greptile_completed_check(evidence.checks):
            raise VerificationError("Greptile review publication is still possible")
    terminal = _require_fallback_route(evidence, request)
    if request.warning_check is not None:
        if terminal != request.warning_check:
            raise VerificationError("Kody warning evidence changed before fallback")
        _require_kody_warning_notice(
            {**state, "command": request.previous_command, "sent": request.previous_sent},
            evidence.comments,
            terminal,
        )
    if any(
        row["id"] > request.previous_command and provider_command_comment(row)
        for row in evidence.comments
    ):
        raise VerificationError("Another provider command makes this request ambiguous")
    require_no_unclassified_feedback(
        FeedbackCheck(
            step.repository,
            step.number,
            {**state, "sent": request.previous_sent},
            step.client,
        ),
        evidence.comments,
    )
    require_clear_formal_reviews(
        FormalReviewRequest(
            step.repository,
            step.number,
            state["head"],
            state["base"],
            step.client,
            reassessment_before=request.reassessment_before,
        )
    )


def _initial_command_evidence(step):
    """Recheck frozen revision, threads, and active work before proposing a provider command."""
    _, checks = require_revision(step.repository, step.number, step.state, step.client)
    require_resolved_threads(step.repository, step.number, step.client)
    if provider_active(checks):
        raise VerificationError("A provider is still working on this revision")
    return _ProviderEvidence(checks, comments_for(step.repository, step.number, step.client))


def _require_fallback_route(evidence, request):
    """Verify the prior result and preserve evidence for every provider bypassed by a pause."""
    if not request.fallback:
        return
    terminal = _require_terminal_fallback_check(evidence.checks, request)
    _require_no_overlapping_provider(evidence, request)
    return terminal


def _require_terminal_fallback_check(checks, request):
    """Revalidate an authenticated terminal check when no reply authorized the transition."""
    if request.credit_reply is not None or request.availability_reply is not None:
        return
    phase = request.previous_phase
    name, check = _terminal_provider_check(checks, phase, request.previous_checks)
    if check is None or _terminal_fallback_target(phase, name, check) != request.target:
        raise VerificationError(f"{name} timeout or failure evidence changed before fallback")
    return check


def _require_no_overlapping_provider(evidence, request):
    """Account for existing provider evidence even when a pause skips new requests."""
    phase = request.previous_phase
    if phase in {"quota", "coderabbit"}:
        if any(row.get("app", {}).get("id") == GREPTILE_APP_ID for row in evidence.checks):
            raise VerificationError("Greptile already has check evidence for this revision")
        _require_no_provider_marker(evidence.comments, "greptile", request.head)
    if request.target == "codex" and phase != "kody":
        kody_request_command(evidence.checks)
    if request.target in {"kody", "codex"} and phase != "kody":
        _require_no_provider_marker(evidence.comments, "kody", request.head)


def _require_no_provider_marker(comments, provider, head):
    """Keep earlier same-revision command evidence authoritative even without a check."""
    marker = f"<!-- oep-{provider}-head:{head} -->"
    if any(marker in row["body"].splitlines() for row in comments):
        raise VerificationError(f"Existing {provider} work makes this request ambiguous")


def _reserve_publication(step, evidence, request, credit_evidence):
    """Record the outbox intent using the authorized requester and stable publisher account."""
    state = step.state
    codex = codex_review_state(evidence.comments, state["head"])
    if codex and codex.get("status") != "completed":
        raise VerificationError("Codex already has uncompleted work for this revision")
    require_original_requester(step.repository, step.number, state, step.client)
    publisher_id = require_command_account(step.repository, state, step.client, step.publisher)
    command, kody_command = _reserve_provider_command(
        state, request.target, evidence.checks, evidence.comments
    )
    state.update(
        phase="sending",
        publisher_id=publisher_id,
        target=request.target,
        sequence=state["sequence"] + 1,
        checks_after=max((row["id"] for row in evidence.checks), default=0),
        command=0,
        sent=step.now.isoformat(),
        message=f"Publishing the {request.target} request.",
        feedback_digest=feedback_digest(evidence.comments),
    )
    state.pop("greptile_credit", None)
    if credit_evidence is not None:
        state["greptile_credit"] = credit_evidence
    step.save()
    return command, kody_command


def send_command(step, target, *, availability_reply=None, credit_reply=None):
    """Record an outbox intent, recheck identities and publish at most one command for that intent."""
    state = step.state
    evidence = _initial_command_evidence(step)
    request = _ProposedCommand(state, target, availability_reply, credit_reply)
    terminal = _require_fallback_route(evidence, request)
    if (
        request.previous_phase == "kody"
        and terminal is not None
        and _incomplete_kody_warning(terminal)
    ):
        request.warning_check = terminal
    prior_comments = _without_kody_warning(state, evidence.comments, request.warning_check)
    credit_evidence = _require_command_feedback(step, evidence, request, prior_comments)
    command, kody_command = _reserve_publication(step, evidence, request, credit_evidence)
    final = _publication_snapshot(step)
    _require_fallback_publication(step, final, request, credit_evidence)
    if target == "kody" and kody_request_command(final.checks) != kody_command:
        raise VerificationError("Kody request evidence changed before publication")
    require_original_requester(step.repository, step.number, state, step.client)
    require_command_account(step.repository, state, step.client, step.publisher)
    marker = command_marker(state)
    result = add_comment(step.subject, command + "\n" + marker, marker, step.publisher)
    _record_publication(step, result["databaseId"], result["createdAt"])


def github_user(user):
    """Admit a concrete GitHub user identity without trusting comment association labels."""
    return (
        isinstance(user, dict)
        and user.get("type") == "User"
        and type(user.get("id")) is int
        and user["id"] > 0
        and isinstance(user.get("login"), str)
        and re.fullmatch(r"[A-Za-z0-9-]+", user["login"]) is not None
    )


def repository_writer(repository, user, client):
    """Require live upstream write authority independently of PR authorship."""
    if repository != UPSTREAM_REPOSITORY or not github_user(user):
        return False
    permission = client.get(f"repos/{repository}/collaborators/{user['login']}/permission")
    if permission.get("permission") in {"admin", "maintain", "write"}:
        return True
    if permission.get("permission") in {"read", "triage", "none"}:
        return False
    raise VerificationError("Repository permission could not be verified")


def _valid_pr_number(number):
    """Only positive concrete PR numbers may enter the trusted API paths."""
    return type(number) is int and number > 0


def requester_authorized(repository, number, command, client):
    """Allow a user to review their own upstream PR or exercise live upstream write authority."""
    user = command.get("user")
    if repository != UPSTREAM_REPOSITORY or not _valid_pr_number(number):
        return False
    if not github_user(user):
        return False
    current = client.get(f"repos/{repository}/pulls/{number}")
    return requester_authorized_on_pr(repository, command, current, client)


def requester_authorized_on_pr(repository, command, current, client):
    """Check a concrete requester against one PR snapshot and live repository permissions."""
    user = command.get("user")
    if repository != UPSTREAM_REPOSITORY or not github_user(user):
        return False
    if not _upstream_main_target(current.get("base"), UPSTREAM_REPOSITORY):
        return False
    author = current.get("user")
    return (github_user(author) and author["id"] == user["id"]) or repository_writer(
        repository, user, client
    )


def require_requester(repository, number, command, client):
    """Require authorship of this upstream PR or current repository write authority."""
    if not requester_authorized(repository, number, command, client):
        raise VerificationError(
            "Review request requires this upstream PR's author or repository write permission"
        )


def require_original_requester(repository, number, state, client):
    """Recheck the original explicit request before another credential publishes on its behalf."""
    try:
        commands = [
            row
            for row in comments_for(repository, number, client)
            if row["id"] == state["request"] and row["body"].strip() == REVIEW_COMMAND
        ]
        if len(commands) != 1:
            raise VerificationError("The original explicit review request is unavailable")
        require_requester(repository, number, commands[0], client)
    except VerificationError:
        raise RequesterAuthorityError(
            "Original requester authority could not be verified"
        ) from None


def _start_request(runtime, number, command):
    """Authorize a fresh exact command and reuse the existing frozen-review preflight."""
    require_requester(runtime.repository, number, command, runtime.client)
    current = runtime.pull(number)
    head, base = sha(current["head"]["sha"]), sha(current["base"]["sha"])
    state = {
        "request": command["id"],
        "consumed": command["id"],
        "head": head,
        "base": base,
        "phase": "blocked",
        "target": "quota",
        "sequence": 0,
        "command": 0,
        "checks_after": 0,
        "queries": 0,
        "reviews": 0,
        "kody_used": False,
        "greptile_used": False,
        "codex_used": False,
        "started": runtime.now.isoformat(),
        "sent": runtime.now.isoformat(),
        "resume": None,
        "message": "Checking the explicit request prerequisites.",
    }
    step = _ReviewStep(runtime, number, state, current["node_id"])
    step.save()
    try:
        preflight(runtime.repository, number, head, base, runtime.client)
        checks = current_checks(runtime.repository, head, runtime.client)
        kody_request_command(checks)
        step.request("quota")
    except VerificationError as error:
        if state["phase"] != "sending":
            step.block(_failure_category(error))
        raise
    return state


def _is_receipt_publisher(row, state):
    """Match the original command account or the explicitly supported legacy owner."""
    if "publisher_id" in state:
        return github_user(row.get("user")) and row["user"].get("id") == state["publisher_id"]
    return is_bot(row, GITHUB_ACTIONS_BOT_LOGIN) and row["user"].get("id") == GITHUB_ACTIONS_BOT_ID


def _recover_command_receipt(state, comments):
    """Accept one authenticated publication receipt and revalidate special fallback evidence."""
    matches = [
        row
        for row in comments
        if _is_receipt_publisher(row, state) and command_marker(state) in row["body"].splitlines()
    ]
    if len(matches) != 1:
        return None
    published = matches[0]
    if "greptile_credit" not in state:
        return published
    try:
        require_credit_evidence(state["greptile_credit"], comments, published_id=published["id"])
        if not _matches_credit_publication(state, published):
            raise VerificationError("Outbox publication changed after Greptile credit refusal")
        require_recovery_feedback(state, comments, published)
    except VerificationError:
        return None
    return published


def _matches_credit_publication(state, published):
    """Verify the exact form and chronology of a recovered fallback command."""
    commands = {
        "codex": ("@codex review",),
        "kody": ("@kody start-review", "@kody review --force"),
    }
    target = state["target"]
    suffix = f"\n<!-- oep-{target}-head:{state['head']} -->\n{command_marker(state)}"
    return published["id"] > state["greptile_credit"][0] and published["body"] in {
        command + suffix for command in commands[target]
    }


def _coderabbit_availability_reply(fresh):
    """Select at most one recognized availability reply from the current request."""
    replies = []
    for row in fresh:
        if is_bot(row, "coderabbitai[bot]") and _is_coderabbit_availability_comment(row["body"]):
            availability, resume = quota_reply(row["body"], instant(row["created_at"]))
            if availability != "unrelated":
                replies.append((row, availability, resume))
    if len(replies) > 1:
        raise VerificationError("Ambiguous CodeRabbit availability replies")
    return replies[0] if replies else None


class _ReviewStep:
    """Bind one controller transition to its frozen state and separate GitHub clients."""

    def __init__(self, runtime, number, state, subject):
        """Associate this transition with its request and authenticated clients."""
        self.repository = runtime.repository
        self.number = number
        self.state = state
        self.subject = subject
        self.client = runtime.client
        self.now = runtime.now
        self.publisher = runtime.publisher

    def request(self, target, **evidence):
        """Use the same guarded publication path for each provider transition."""
        return send_command(self, target, **evidence)

    def save(self):
        """Acknowledge this transition via the durable controller-owned comment."""
        return save_state(self.state, self.subject, self.client)

    def block(self, category):
        """Record the existing bounded public failure reason for this transition."""
        return block_request(self.state, self.subject, self.client, category=category)

    def age(self, field):
        """Measure time against the clock of this specific transition."""
        return self.now - instant(self.state[field])


def _advance_coderabbit(step, checks, fresh):
    """Handle availability replies or let an active review reach its completion check."""
    parsed = _coderabbit_availability_reply(fresh)
    if parsed is None:
        return _await_coderabbit_availability(step)
    reply, availability, _ = parsed
    if availability == "unknown":
        raise VerificationError("Unknown CodeRabbit availability. No provider was selected")
    expired = step.now - instant(reply["created_at"]) > REPLY_TIMEOUT
    if expired or availability == "limited":
        _advance_coderabbit_retry(step, checks, parsed, expired=expired)
        return True
    if step.state["phase"] != "quota":
        return False
    if availability != "available":
        raise VerificationError("Unknown CodeRabbit availability. No provider was selected")
    step.request("coderabbit", availability_reply=reply)
    return True


def _await_coderabbit_availability(step):
    """Wait only while an explicit quota request can still receive a timely reply."""
    if step.state["phase"] != "quota":
        return False
    if step.age("sent") > REPLY_TIMEOUT:
        raise VerificationError("CodeRabbit availability reply timed out. No fallback was inferred")
    return True


def _advance_coderabbit_retry(step, checks, parsed, *, expired):
    """Retain active work, requery expired quota or use the permitted fallback."""
    reply, _, resume = parsed
    if provider_active(checks):
        return
    if expired:
        step.request("quota", availability_reply=reply)
        return
    state = step.state
    state["resume"] = resume.isoformat() if resume is not None else None
    if not any(state[f"{provider}_used"] for provider in FALLBACK_PROVIDERS):
        step.request(fallback_target(state["phase"]), availability_reply=reply)
        return
    if resume is None:
        raise VerificationError("CodeRabbit supplied no usable retry interval")
    state.update(
        phase="waiting",
        message=f"CodeRabbit quota is exhausted. Recheck at {state['resume']}.",
    )
    step.save()


def _terminal_provider_check(checks, phase, checks_after):
    """Find a newly completed check for the current review provider."""
    provider_name, provider_app_id = {
        "kody": ("Kody Code Review", KODY_APP_ID),
        "greptile": ("Greptile Review", GREPTILE_APP_ID),
        "coderabbit": ("CodeRabbit", CODERABBIT_APP_ID),
    }[phase]
    provider = latest_check(checks, provider_name, provider_app_id)
    if provider is None:
        # Matching-name metadata was already excluded by latest_check.
        provider = max(
            (
                row
                for row in checks
                if row.get("app", {}).get("id") == provider_app_id
                and row.get("name") != provider_name
            ),
            key=lambda row: row["id"],
            default=None,
        )
    if provider and provider["id"] > checks_after and provider.get("status") == "completed":
        return provider_name, provider
    return provider_name, None


def _terminal_fallback_target(phase, provider_name, provider):
    """Classify recognized technical failures without granting permission to dispatch."""
    if provider.get("name") != provider_name:
        return None
    conclusion = provider.get("conclusion")
    if conclusion == "timed_out" and phase != "codex":
        return fallback_target(phase)
    if phase == "kody" and _known_kody_failure(provider):
        return fallback_target(phase)
    return None


def _incomplete_kody_warning(check):
    """Match the terminal Kody warning for unverified and unpublished findings."""
    output = check.get("output")
    if check.get("conclusion") != "neutral" or not isinstance(output, dict):
        return False
    summary = output.get("summary")
    return (
        output.get("title") == "Code Review Completed with Warnings"
        and output.get("annotations_count") == 0
        and output.get("text") is None
        and isinstance(summary, str)
        and re.fullmatch(KODY_WARNING_SUMMARY, summary) is not None
    )


def _known_kody_failure(check):
    """Recognize the two supported Kody technical outcomes."""
    output = check.get("output")
    if check.get("conclusion") == "failure" and isinstance(output, dict):
        return output.get("title") == "Code Review Failed"
    return _incomplete_kody_warning(check)


def _warning_notice_in_run(row, state, check):
    """Bind the stock warning and its machine receipt to the requested check run."""
    if row["id"] <= state["command"] or not provider_comment(
        row, "kody-ai[bot]", KODY_BOT_ID, KODY_APP_ID
    ):
        return False
    prefix, separator, receipt = row["body"].partition("<!-- kody-codereview-completed-")
    if not separator or prefix != KODY_WARNING_NOTICE:
        return False
    marker = re.fullmatch(KODY_WARNING_RECEIPT, separator + receipt)
    if marker is None:
        return False
    try:
        started = instant(check["started_at"])
        completed = instant(check["completed_at"])
        created = instant(row["created_at"])
        updated = instant(row["updated_at"])
    except (KeyError, TypeError, ValueError):
        return False
    return (
        instant(state["sent"]) <= started <= created <= updated <= completed
        and int(started.timestamp()) * 1000
        <= int(marker[1])
        < (int(completed.timestamp()) + 1) * 1000
    )


def _without_kody_warning(state, comments, warning):
    """Remove at most the authenticated technical notice from the prior feedback comparison."""
    if warning is None:
        return comments
    notice = _require_kody_warning_notice(state, comments, warning)
    return [row for row in comments if row["id"] != notice["id"]]


def _require_kody_warning_notice(state, comments, warning):
    """Require one matching publication on this PR before a warning can authorize fallback."""
    notices = [row for row in comments if _warning_notice_in_run(row, state, warning)]
    if len(notices) != 1:
        raise VerificationError("Kody warning has no unique authenticated PR notice")
    return notices[0]


def _complete_substantive_review(step, checks):
    """Publish completion separately from formal clearance for the current revision."""
    state = step.state
    try:
        require_automated_review(
            checks, ReviewTarget(step.repository, step.number, state["head"], client=step.client)
        )
    except VerificationError:
        return False
    message = "A substantive current-head review completed. Evaluate all findings before Ready for review."
    try:
        require_clear_formal_reviews(
            FormalReviewRequest(
                step.repository, step.number, state["head"], state["base"], step.client
            )
        )
    except VerificationError:
        message = (
            "A substantive current-head review completed, but formal review clearance "
            "is blocked or unavailable. Keep Draft. Inspect formal change requests and "
            "follow the individual operator recovery procedure before Ready. "
            "Provider completion does not dismiss any review or dispose of findings."
        )
    state.update(
        phase="complete",
        message=message,
    )
    step.save()
    return True


def _advance_greptile_credit(step, checks, fresh):
    """Handle bounded credit refusal evidence before interpreting terminal provider checks."""
    state = step.state
    if state["phase"] != "greptile" or step.age("sent") > REVIEW_TIMEOUT:
        return False
    refusals = [
        row
        for row in fresh
        if greptile_credit_reply(row, state["command"], state["sent"])
        and instant(row["created_at"]) <= step.now
    ]
    if not refusals:
        return False
    if len(refusals) != 1:
        raise VerificationError("Ambiguous Greptile credit replies")
    if not provider_active(checks):
        step.request(fallback_target("greptile"), credit_reply=refusals[0])
    return True


def _advance_terminal_provider(step, checks, comments):
    """Distinguish an eligible fallback from a result that requires operator review."""
    state = step.state
    provider_name, provider = _terminal_provider_check(
        checks, state["phase"], state["checks_after"]
    )
    if provider is None:
        if step.age("sent") > REVIEW_TIMEOUT:
            raise VerificationError(
                "Review completion is uncertain. No overlapping fallback was requested"
            )
        return
    target = _terminal_fallback_target(state["phase"], provider_name, provider)
    if target is not None:
        warning = (
            provider if state["phase"] == "kody" and _incomplete_kody_warning(provider) else None
        )
        _advance_documented_fallback(step, target, _without_kody_warning(state, comments, warning))
        return
    if _waiting_for_provider_publication(step, checks):
        return
    raise VerificationError(
        "Provider ended without substantive completion. Inspect its result and findings"
    )


def _waiting_for_provider_publication(step, checks):
    """Let successful checks receive their authentic publication within the review deadline."""
    if step.age("sent") > REVIEW_TIMEOUT:
        return False
    phase = step.state["phase"]
    if phase == "greptile":
        return greptile_completed_check(checks) is not None
    return phase == "kody" and kody_completed_check(checks) is not None


def _advance_documented_fallback(step, target, comments):
    """Require clean review evidence before a technically eligible fallback."""
    state = step.state
    require_no_unclassified_feedback(
        FeedbackCheck(step.repository, step.number, state, step.client), comments
    )
    require_clear_formal_reviews(
        FormalReviewRequest(step.repository, step.number, state["head"], state["base"], step.client)
    )
    step.request(target)


def _unchanged_draft(current, state):
    """Match the original Draft metadata before any live base lookup."""
    return (
        current.get("state") == "open"
        and current.get("draft") is True
        and current.get("head", {}).get("sha") == state["head"]
        and current.get("base", {}).get("sha") == state["base"]
    )


def _matches_frozen_draft(repository, current, state, client):
    """Confirm the draft and live base still match the original request."""
    return _unchanged_draft(current, state) and _main_matches(repository, state["base"], client)


def _fresh_provider_feedback(state, comments):
    """Keep subsequent replies scoped to one request and reject competing commands."""
    fresh = [
        row
        for row in comments
        if row["id"] > state["command"] and instant(row["created_at"]) >= instant(state["sent"])
    ]
    if any(provider_command_comment(row) for row in fresh):
        raise VerificationError(
            "Another provider command makes this request ambiguous. Inspect the PR"
        )
    return fresh


def _confirm_pending_publication(step, comments):
    """Recover a unique publication receipt or leave an actionable blocked state."""
    state = step.state
    if state["phase"] != "sending":
        return True
    published = _recover_command_receipt(state, comments)
    if published is None:
        return step.block("sending")
    _record_publication(step, published["id"], published["created_at"])
    return True


def _advance_waiting(step):
    """Resume an explicitly timed CodeRabbit request without crossing the retry boundary."""
    resume = step.state["resume"]
    if resume is None:
        return step.block("retry")
    if step.now >= instant(resume):
        step.request("quota")


def _advance_active_phase(step, checks, comments):
    """Dispatch only the next phase allowed by the previously recorded provider state."""
    phase = step.state["phase"]
    fresh = _fresh_provider_feedback(step.state, comments)
    if phase == "waiting":
        return _advance_waiting(step)
    if phase in {"quota", "coderabbit"} and _advance_coderabbit(step, checks, fresh):
        return None
    if phase == "codex":
        if step.age("sent") > REVIEW_TIMEOUT:
            raise VerificationError(
                "Codex completion is uncertain. Inspect its published review state"
            )
        return None
    if not _advance_greptile_credit(step, checks, fresh):
        _advance_terminal_provider(step, checks, comments)
    return None


def advance(runtime, number, state, comments):
    """Resume one request using fresh provider metadata, without interpreting findings as failures."""
    if state["phase"] in TERMINAL:
        return None
    current = runtime.pull(number)
    step = _ReviewStep(runtime, number, state, current["node_id"])
    if not _matches_frozen_draft(runtime.repository, current, state, runtime.client):
        state.update(
            phase="superseded",
            message="The frozen Draft or main changed. Request review of the updated revision explicitly.",
        )
        step.save()
        return None
    if step.age("started") > REQUEST_TIMEOUT:
        raise VerificationError(
            "Review request expired. Inspect provider state before requesting again"
        )
    checks = current_checks(runtime.repository, state["head"], runtime.client)
    if _complete_substantive_review(step, checks):
        return None
    if not _confirm_pending_publication(step, comments):
        return False
    if state["phase"] == "coderabbit" and step.age("sent") > REVIEW_TIMEOUT:
        return step.block("coderabbit")
    return _advance_active_phase(step, checks, comments)


class _ReviewRuntime:
    """Carry one workflow's repository, clock and distinct reader/publisher pair."""

    def __init__(self, repository, client, now, publisher):
        """Keep repository and clock fixed for the workflow event."""
        self.repository = repository
        self.client = client
        self.now = now
        self.publisher = publisher

    def pull(self, number):
        """Read one PR from the already authenticated repository boundary."""
        return self.client.get(f"repos/{self.repository}/pulls/{number}")

    def process(self, number, command_id=None):
        """Send an event or sweep row through the same review inbox."""
        return process_pr(
            ProcessRequest(
                self.repository, number, self.client, self.now, command_id, self.publisher
            )
        )


def _pending_commands(state, comments):
    """Select unconsumed syntactically valid explicit commands newest first."""
    consumed = state["consumed"] if state else 0
    pending = [
        row
        for row in comments
        if row["body"].strip() == REVIEW_COMMAND
        and github_user(row.get("user"))
        and row["id"] > consumed
    ]
    return pending


def _pending_command(runtime, number, state, comments):
    """Find the latest still-authorized command from the durable PR inbox."""
    pending = _pending_commands(state, comments)
    if not pending:
        return None
    current = runtime.pull(number)
    permissions = {}
    for candidate in sorted(pending, key=lambda row: row["id"], reverse=True):
        user = candidate["user"]
        identity = (user["id"], user["login"])
        if identity not in permissions:
            permissions[identity] = requester_authorized_on_pr(
                runtime.repository, candidate, current, runtime.client
            )
        if permissions[identity]:
            return candidate["id"]
    return None


def _explicit_command(comments, command_id):
    commands = [
        row for row in comments if row["id"] == command_id and row["body"].strip() == REVIEW_COMMAND
    ]
    if len(commands) != 1:
        raise VerificationError("The original explicit review command is unavailable")
    return commands[0]


def _failure_category(error):
    """Publish only an owned failure category, independent of the exception text."""
    if isinstance(error, CommandAccountError):
        return "publisher"
    if isinstance(error, RequesterAuthorityError):
        return "requester"
    return None


def _advance_saved_request(runtime, number, state, comments):
    """Persist an actionable failure except while publication is still uncertain."""
    try:
        return advance(runtime, number, state, comments) is not False
    except VerificationError as error:
        if state["phase"] == "sending":
            raise
        subject = runtime.pull(number)["node_id"]
        return block_request(state, subject, runtime.client, category=_failure_category(error))


def _consume_same_head_command(runtime, number, state, command):
    """Consume only a verified command for the active revision without requesting new work."""
    current = runtime.pull(number)
    if not state or state["head"] != current.get("head", {}).get("sha"):
        return False
    if state["phase"] in {"blocked", "superseded"}:
        return False
    require_requester(runtime.repository, number, command, runtime.client)
    state["consumed"] = command["id"]
    save_state(state, current["node_id"], runtime.client)
    return True


def _handle_explicit_command(runtime, number, state, command):
    """Tell the inbox when the command has already been consumed or creates a new request."""
    if state and command["id"] <= state["consumed"]:
        return True
    if _consume_same_head_command(runtime, number, state, command):
        return False
    _start_request(runtime, number, command)
    return True


@dataclass(frozen=True)
class ProcessRequest:
    """Repository, PR and runtime context for one review request pass."""

    repository: str
    number: int
    client: object
    now: object
    command_id: object = None
    publisher: object = None


def process_pr(request):
    """Serialize explicit requests and advance the current durable request."""
    repository, number, client = request.repository, request.number, request.client
    if not _valid_pr_number(number):
        raise VerificationError("Invalid review PR number")
    runtime = _ReviewRuntime(repository, client, request.now, request.publisher)
    comments = comments_for(repository, number, client)
    state = read_state(comments)
    command_id = request.command_id
    if command_id is None:
        # A queued Actions event can be replaced without losing the comment.
        command_id = _pending_command(runtime, number, state, comments)
    if command_id is not None:
        command = _explicit_command(comments, command_id)
        if _handle_explicit_command(runtime, number, state, command):
            return True
    if state:
        return _advance_saved_request(runtime, number, state, comments)
    return True


def _trusted_repository(event):
    repository = environ["GITHUB_REPOSITORY"]
    event_repository = event.get("repository", {})
    context = (
        environ.get("GITHUB_REF"),
        event_repository.get("default_branch"),
        event_repository.get("full_name"),
    )
    if context != ("refs/heads/main", "main", repository) or repository != UPSTREAM_REPOSITORY:
        raise VerificationError("Review orchestration requires trusted main")
    return repository


def _process_issue_comment(event, runtime):
    if event.get("action") not in {"created", "edited"} or not event.get("issue", {}).get(
        "pull_request"
    ):
        return True
    comment = event["comment"]
    number = event["issue"]["number"]
    explicit = event["action"] == "created" and comment.get("body", "").strip() == REVIEW_COMMAND
    if explicit or any(is_bot(comment, login) for login in PROVIDER_BOT_LOGINS):
        return runtime.process(number, comment["id"] if explicit else None)
    return True


def _sweep_open_requests(runtime):
    """Visit the complete bounded inventory, even when one PR cannot advance."""
    failed = False
    for page in range(1, MAX_PAGES + 1):
        pulls = runtime.client.get_list(
            f"repos/{runtime.repository}/pulls?state=open&per_page=100&page={page}"
        )
        if len(pulls) > 100:
            raise VerificationError("Invalid open PR inventory")
        for pull in pulls:
            try:
                if runtime.process(pull["number"]) is False:
                    failed = True
            except (VerificationError, KeyError, TypeError, ValueError, OSError):
                failed = True
                print(
                    "A PR review could not be processed. Inspect its request and workflow. Other PRs will still be checked."
                )
        if len(pulls) < 100:
            return not failed
    raise VerificationError("Open PR inventory exceeds the page limit")


def _run_event(event_name, event, runtime):
    if event_name == "issue_comment":
        return _process_issue_comment(event, runtime)
    if event_name not in {"schedule", "workflow_dispatch", "check_run"}:
        raise VerificationError("Unsupported review orchestration event")
    if event_name == "check_run" and event.get("check_run", {}).get("app", {}).get("id") not in {
        CODERABBIT_APP_ID,
        GREPTILE_APP_ID,
        KODY_APP_ID,
        CODEX_APP_ID,
    }:
        return True
    return _sweep_open_requests(runtime)


def main():
    """Run trusted default-branch metadata only, starting exclusively from explicit PR commands."""
    try:
        event = json.loads(Path(environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        repository = _trusted_repository(event)
        client = GitHub(environ["GITHUB_TOKEN"])
        command_token = environ.get("OEP_REVIEW_COMMAND_TOKEN")
        publisher = GitHub(command_token) if command_token else None
        runtime = _ReviewRuntime(repository, client, datetime.now(UTC), publisher)
        if _run_event(environ["GITHUB_EVENT_NAME"], event, runtime) is False:
            return 1
    except (VerificationError, KeyError, TypeError, ValueError, OSError):
        print("Review orchestration stopped. Inspect the workflow and PR status before any retry.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
