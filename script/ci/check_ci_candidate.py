"""Require current-head review and cheap checks before Ready or a manual candidate retry."""

import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from os import environ
from pathlib import Path

from script.ci.check_commit_signatures import GitHub, VerificationError, identity, sha
from script.ci.pr_readiness import (
    FormalReviewRequest,
    require_clear_formal_reviews,
    require_resolved_threads,
)

REQUEST_CI_LABEL = "ci: run"
OWNER_REVIEW_REPOSITORY = "patrickvorgers/open-energy-planner"
OWNER_REVIEW_REPOSITORY_ID = 1444075572
OWNER_REVIEW_ACCOUNT_ID = 10108665
OWNER_REVIEW_WORKFLOW = ".github/workflows/review-state.yaml"
CHECKS_PER_PAGE = 100
MAX_CHECK_PAGES = 10
GITHUB_ACTIONS_APP_ID = 15368
CODERABBIT_APP_ID = 347564
KODY_APP_ID = 413034
KODY_BOT_ID = 148880201
KODY_COMPLETION_MARKER = (
    r"(?m)^<!-- kody-codereview-completed-([0-9]{13})-[A-Za-z0-9_-]{1,64} -->\r?\n"
    r"<!-- kody-codereview -->(?:[\r\n\t ]|&#8203;|\u200b)*\Z"
)
KODY_INCOMPLETE_TITLE = (
    r"\b(?:warnings?|skipped|failed|starting|pending|cancelled|canceled|neutral|"
    r"in\s+progress|timed\s+out)\b"
)
GREPTILE_APP_ID = 867647
GREPTILE_BOT_ID = 165735046
CODEX_APP_ID = 1144995
CODEX_BOT_ID = 199175422
MAX_CODEX_STATE_CHARACTERS = 10000
CODEQL_APP_ID = 57789
REPOWISE_APP_ID = 3768688
MAX_REPOWISE_STATE_CHARACTERS = 10000
MAX_PR_FILES = 150
MAX_DOCUMENTATION_SCOPE_FILES = 20
DOCUMENTATION_SCOPE_PATH = (
    r"README\.md|CONTRIBUTING\.md|AGENTS\.md|docs/index\.md|"
    r"(?:docs/(?:users|development)|design)/(?!(?i:agents)\.md\Z)"
    r"[A-Za-z0-9][A-Za-z0-9_-]*\.md"
)
PREREQUISITE_CHECKS = (
    ("Quick checks", GITHUB_ACTIONS_APP_ID),
    ("GitHub Verified PR commits", GITHUB_ACTIONS_APP_ID),
    ("CodeQL", CODEQL_APP_ID),
)


@dataclass(frozen=True)
class ReadyTransitionRequest:
    """Webhook and repository identity for one Ready transition check."""

    webhook_at: object
    repository: str
    number: int
    revision: tuple
    client: object


@dataclass(frozen=True)
class ReviewTarget:
    """Repository, PR and revision identity for review evidence checks."""

    repository: str | None = None
    number: int | None = None
    head: str | None = None
    base: str | None = None
    client: object = None


@dataclass(frozen=True)
class DispositionRequest:
    """Current PR evidence used to validate the RepoWise disposition."""

    checks: list
    comments: list
    current: dict
    comparison: dict
    repository: str
    client: object
    ready_at: object = None


@dataclass(frozen=True)
class ScanUnchangedRequest:
    """Accepted scan and target used to detect changed RepoWise evidence."""

    repository: str
    head: str
    base: str
    client: object
    accepted_scan: object
    ready_at: object = None


class ReadyCandidateParked(Exception):
    """The ordinary Ready event is awaiting new RepoWise evidence or has a manual request."""


def _ready_timestamp(value):
    """Require the UTC timestamps used in the authenticated GitHub payloads."""
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value):
        raise VerificationError("Missing or invalid Ready/RepoWise timestamp")
    return datetime.fromisoformat(value)


def _ready_transition(request):
    """Bind the webhook to the latest distinct readiness transition for this revision."""
    head, base = request.revision
    owner, name = request.repository.split("/")
    result = request.client.post(
        "graphql",
        {
            "query": """
        query ReadyTransition($owner: String!, $name: String!, $number: Int!) {
          repository(owner: $owner, name: $name) {
            pullRequest(number: $number) {
              headRefOid baseRefOid isDraft
              labelsApplied: timelineItems(last: 100, itemTypes: [LABELED_EVENT]) {
                pageInfo { hasPreviousPage }
                nodes { ... on LabeledEvent { createdAt label { name } } }
              }
              timelineItems(last: 2, itemTypes: [READY_FOR_REVIEW_EVENT, CONVERT_TO_DRAFT_EVENT]) {
                nodes {
                  __typename
                  ... on ReadyForReviewEvent { createdAt }
                  ... on ConvertToDraftEvent { createdAt }
                }
              }
            }
          }
        }
        """,
            "variables": {"owner": owner, "name": name, "number": request.number},
        },
    )
    if result.get("errors"):
        raise VerificationError("GitHub Ready transition evidence unavailable")
    pr = result["data"]["repository"]["pullRequest"]
    nodes = pr["timelineItems"]["nodes"]
    current_revision = (pr["headRefOid"], pr["baseRefOid"], pr["isDraft"] is False)
    if current_revision != (head, base, True):
        raise VerificationError("Ready event is stale or its exact transition is ambiguous")
    if not nodes or nodes[-1]["__typename"] != "ReadyForReviewEvent":
        raise VerificationError("Ready event is stale or its exact transition is ambiguous")
    observed_at = _ready_timestamp(nodes[-1]["createdAt"])
    if observed_at != request.webhook_at or (
        len(nodes) == 2 and _ready_timestamp(nodes[0]["createdAt"]) >= observed_at
    ):
        raise VerificationError("Ready event is stale or its exact transition is ambiguous")
    _require_no_later_candidate_label(pr["labelsApplied"], request.webhook_at)
    return request.webhook_at


def _require_no_later_candidate_label(timeline, ready_at):
    """Keep the deliberate same-epoch label request ahead of delayed Ready delivery."""
    nodes = timeline["nodes"]
    if not isinstance(nodes, list) or len(nodes) > 100:
        raise VerificationError("Invalid Ready-epoch candidate-label evidence")
    earlier = False
    for event in nodes:
        if _ready_timestamp(event["createdAt"]) < ready_at:
            earlier = True
        elif event["label"]["name"] == REQUEST_CI_LABEL:
            raise ReadyCandidateParked
    if timeline["pageInfo"]["hasPreviousPage"] is not False and not earlier:
        raise VerificationError("Incomplete Ready-epoch candidate-label evidence")


def require_included_base(repository, head, base, client):
    """Require the selected current main revision in the frozen head before final review."""
    comparison = client.get(f"repos/{repository}/compare/{base}...{head}?per_page=1")
    common = comparison.get("merge_base_commit")
    if (
        not isinstance(common, dict)
        or common.get("sha") != base
        or comparison.get("status") not in {"ahead", "identical"}
    ):
        raise VerificationError(
            "Include the current main in this PR and retest before final review"
        )
    return comparison


def _add_file_names(rows, names):
    """Validate each path once, across every page of the file inventory."""
    for row in rows:
        name = row.get("filename") if isinstance(row, dict) else None
        if not isinstance(name, str) or not name or name in names:
            raise VerificationError("Invalid or duplicate changed-file evidence")
        names.add(name)


def _read_changed_file_page(client, path, page, names):
    """Accept one bounded nonempty file page and return the number of rows."""
    rows = client.get_list(f"{path}/files?per_page=100&page={page}")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        raise VerificationError("Incomplete changed-file evidence")
    _add_file_names(rows, names)
    return len(rows)


def changed_files(repository, number, current, client):
    """Require a complete inventory of at most 150 changed files, without filtering file kinds."""
    count = current.get("changed_files")
    if type(count) is not int or not 1 <= count <= MAX_PR_FILES:
        raise VerificationError("PR must contain between 1 and 150 changed files. Split larger PRs")
    names = set()
    for page in range(1, 3):
        page_size = _read_changed_file_page(
            client, f"repos/{repository}/pulls/{number}", page, names
        )
        if len(names) == count:
            return count
        if len(names) > count or page_size < 100:
            raise VerificationError("Changed-file count does not match its inventory")
    raise VerificationError("Changed-file evidence exceeds the page limit")


def _check_page(result, head):
    """Validate one page before accepting any check identities."""
    rows = result.get("check_runs")
    total = result.get("total_count")
    if not isinstance(rows, list) or len(rows) > CHECKS_PER_PAGE:
        raise VerificationError("Invalid or stale check-run evidence")
    if type(total) is not int or total < 0:
        raise VerificationError("Invalid or stale check-run evidence")
    if any(not isinstance(row, dict) or row.get("head_sha") != head for row in rows):
        raise VerificationError("Invalid or stale check-run evidence")
    return rows, total


def _has_evidence_id(row):
    """Validate one numeric GitHub evidence identifier."""
    identifier = row.get("id")
    return type(identifier) is int and identifier > 0


def _unique_evidence_ids(rows):
    """Require positive integer evidence IDs with no duplicates across pages."""
    ids = [row.get("id") for row in rows]
    return all(_has_evidence_id(row) for row in rows) and len(set(ids)) == len(ids)


def current_checks(repository, head, client):
    """Read complete, bounded check evidence tied to exactly one immutable head."""
    checks = []
    for page in range(1, MAX_CHECK_PAGES + 1):
        result = client.get(
            f"repos/{repository}/commits/{head}/check-runs?filter=all&per_page={CHECKS_PER_PAGE}&page={page}"
        )
        rows, total = _check_page(result, head)
        checks.extend(rows)
        if not _unique_evidence_ids(checks):
            raise VerificationError("Ambiguous check-run evidence")
        if len(checks) == total:
            return checks
        if not rows or len(checks) > total:
            raise VerificationError("Incomplete check-run evidence")
    raise VerificationError("Check-run evidence exceeds the page limit")


def _metadata_skip(row, app_id):
    """Identify publication-only skips that leave the last substantive result authoritative."""
    if row.get("conclusion") != "skipped":
        return False
    if app_id == GITHUB_ACTIONS_APP_ID:
        return True
    if row.get("status") != "completed":
        return False
    if app_id == CODERABBIT_APP_ID:
        return True
    output = row.get("output")
    return (
        app_id == KODY_APP_ID
        and isinstance(output, dict)
        and output.get("title") == "Code Review Skipped"
        and output.get("summary")
        in {
            "No New Commits (No changes detected since last review)",
            "No changed files in this pull request.",
            "Automated Review is disabled — Enable 'Automated Code Review' in General Settings",
        }
    )


def latest_check(checks, name, app_id):
    """Select the service's newest evidence, preserving head proof across completed metadata skips."""
    matching = [
        row
        for row in checks
        if row.get("name") == name
        and isinstance(row.get("app"), dict)
        and row["app"].get("id") == app_id
        and not _metadata_skip(row, app_id)
    ]
    return max(matching, key=lambda row: row["id"]) if matching else None


def require_prerequisites(checks):
    """Require successful current-head lint, complete signature verification and CodeQL."""
    for name, app_id in PREREQUISITE_CHECKS:
        latest = latest_check(checks, name, app_id)
        if not latest:
            raise VerificationError(f"Missing current-head evidence: {name}")
        if latest.get("status") != "completed" or latest.get("conclusion") != "success":
            raise VerificationError(f"Current-head check has not passed: {name}")


def _require_coderabbit_phases(summary):
    """Reject missing, duplicate or incomplete substantive review phases."""
    required = {
        "Prepare review scope",
        "Prepare repository workspace",
        "Run analysis checks",
        "Generate review feedback",
        "Publish review results",
    }
    phases = {}
    for line in summary.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) >= 2 and cells[0] in required:
            if cells[0] in phases:
                raise VerificationError("Ambiguous CodeRabbit review phases")
            phases[cells[0]] = cells[1]
    if set(phases) != required or any(status != "Completed" for status in phases.values()):
        raise VerificationError(
            "CodeRabbit scope, workspace, analysis or feedback did not complete"
        )


def require_coderabbit_review(checks):
    """Reject green skipped/rate-limited results without completed substantive review phases."""
    latest = latest_check(checks, "CodeRabbit", CODERABBIT_APP_ID)
    if not latest or latest.get("status") != "completed" or latest.get("conclusion") != "success":
        raise VerificationError("Current-head check has not passed: CodeRabbit")
    output = latest.get("output")
    if not isinstance(output, dict) or output.get("title") != "Finished":
        raise VerificationError("CodeRabbit did not complete an actual review")
    summary = output.get("summary")
    if not isinstance(summary, str) or not re.match(
        r"\AResult: Success - Review completed(?:\r?\n|\Z)", summary
    ):
        raise VerificationError("CodeRabbit review completion is unavailable")
    _require_coderabbit_phases(summary)


def _valid_comment_page(rows):
    """Accept only bounded, identified PR comments with a readable body."""
    return (
        isinstance(rows, list)
        and len(rows) <= CHECKS_PER_PAGE
        and all(isinstance(row, dict) and isinstance(row.get("body"), str) for row in rows)
    )


def review_comments(repository, number, client):
    """Read complete bounded PR comments before trusting a provider's publication evidence."""
    comments = []
    for page in range(1, MAX_CHECK_PAGES + 1):
        rows = client.get_list(
            f"repos/{repository}/issues/{number}/comments?per_page=100&page={page}"
        )
        if not _valid_comment_page(rows) or not all(_has_evidence_id(row) for row in rows):
            raise VerificationError("Invalid review comment evidence")
        comments.extend(rows)
        if not _unique_evidence_ids(comments):
            raise VerificationError("Duplicate review comment evidence")
        if len(rows) < CHECKS_PER_PAGE:
            return comments
    raise VerificationError("Review comment history exceeds the page limit")


def provider_comment(comment, login, bot_id, app_id):
    """Authenticate provider publications using both numeric bot and GitHub App identities."""
    user = comment.get("user")
    app = comment.get("performed_via_github_app")
    return (
        isinstance(user, dict)
        and user.get("type") == "Bot"
        and user.get("login") == login
        and user.get("id") == bot_id
        and isinstance(app, dict)
        and app.get("id") == app_id
    )


def _repowise_report(check_run):
    """Read the human report and its trailing bounded machine state."""
    output = check_run.get("output")
    report = output.get("text") if isinstance(output, dict) else None
    if not isinstance(report, str):
        return None, None
    # A report with no findings can begin with the metadata fence.
    normalized = "\n" + report.replace("\r\n", "\n").rstrip()
    findings, fence, state_block = normalized.rpartition("\n```json\n")
    if not fence or not state_block.endswith("\n```"):
        return None, None
    state_json = state_block.removesuffix("\n```")
    if len(state_json) > MAX_REPOWISE_STATE_CHARACTERS:
        return None, None
    try:
        return json.loads(state_json), findings.strip()
    except ValueError:
        return None, None


def recorded_repowise_disposition(comment, marker, author_ids):
    """Accept explanatory text with the exact scan marker from an identified human author."""
    author = comment.get("user")
    if not isinstance(author, dict) or author.get("type") != "User":
        return False
    author_id = author.get("id")
    if type(author_id) is not int or author_id <= 0 or author_id not in author_ids:
        return False
    first, _, explanation = comment["body"].partition("\n")
    return first.rstrip("\r") == marker and bool(explanation.strip())


def _repowise_documentation_skip(output, state):
    """Recognize the app's recorded no-code scope result and reject setup skips."""
    visible_scope = (output.get("title"), output.get("summary"))
    if visible_scope != (
        "Not reviewed: no changed files in scope",
        "Every changed file is ignored or not code.",
    ):
        return False
    scan_state = (state.get("status"), state.get("setup_state"), state.get("threads"))
    if scan_state != ("skipped", "ok", []):
        return False
    return _empty_repowise_priorities(state.get("open"))


def _empty_repowise_priorities(counts):
    """Require one actual integer zero for each known finding priority."""
    if not isinstance(counts, dict) or set(counts) != {"p0", "p1", "p2", "p3"}:
        return False
    return all(type(value) is int and value == 0 for value in counts.values())


def _repowise_report_evidence(output, state, findings):
    """Compare the reviewed content independently of JSON layout and line endings."""
    summary = (output.get("title"), output.get("summary"))
    if any(value is not None and not isinstance(value, str) for value in summary):
        raise VerificationError("Invalid RepoWise report title or summary")
    visible = tuple((value or "").replace("\r\n", "\n").strip() for value in summary)
    return visible, findings, json.dumps(state, sort_keys=True, separators=(",", ":"))


def _bound_repowise_report(scan, head, base):
    """Match a published report to its exact head, base and check run."""
    state, findings = _repowise_report(scan)
    if (
        not isinstance(state, dict)
        or type(state.get("run")) is not int
        or (state.get("head"), state.get("base"), state.get("run")) != (head, base, scan["id"])
    ):
        raise VerificationError("Missing or invalid RepoWise check output for this head and base")
    return state, findings


def _completed_repowise_conclusion(latest, ready_at):
    """Require a completed usable scan or park a Ready request while a scan runs."""
    status = latest.get("status") if latest else None
    if ready_at is not None and status in {
        "queued",
        "in_progress",
        "pending",
        "requested",
        "waiting",
    }:
        raise ReadyCandidateParked
    if status != "completed" or latest.get("conclusion") not in {"success", "neutral"}:
        raise VerificationError("Wait for the current-head RepoWise scan to finish successfully")
    return latest["conclusion"]


def _repowise_scan(checks, head, base, *, ready_at=None):
    """Return the latest matching scan, its documentation scope requirement and report evidence."""
    latest = latest_check(checks, "Repowise review", REPOWISE_APP_ID)
    conclusion = _completed_repowise_conclusion(latest, ready_at)
    state, findings = _bound_repowise_report(latest, head, base)
    output = latest["output"]
    report = _repowise_report_evidence(output, state, findings)
    needs_scope = conclusion == "neutral"
    acceptable_scope = (
        _repowise_documentation_skip(output, state)
        if needs_scope
        else state.get("status") != "skipped"
    )
    if not acceptable_scope:
        raise VerificationError("Wait for the current-head RepoWise scan to finish successfully")
    completed_at = _ready_scan_completion(latest, ready_at) if ready_at is not None else None
    return latest["id"], needs_scope, report, completed_at


def _ready_scan_completion(scan, ready_at):
    """Prove the completed scan belongs to this Ready epoch and can be dispositioned."""
    started_at = _ready_timestamp(scan.get("started_at"))
    if started_at <= ready_at:
        raise ReadyCandidateParked
    completed_at = _ready_timestamp(scan.get("completed_at"))
    if completed_at < started_at:
        raise VerificationError("RepoWise completion precedes scan start")
    return completed_at


def _documentation_entry_path(row):
    """Treat malformed rows as missing proof even when checking for an absent file."""
    path = row.get("path") if isinstance(row, dict) else None
    if not isinstance(path, str) or not path:
        raise VerificationError("Invalid RepoWise documentation scope tree entry")
    return path


def _documentation_tree_entry(repository, tree_sha, component, client, *, allow_missing=False):
    """Read one unambiguous entry from a complete, exact Git tree."""
    tree = client.get(f"repos/{repository}/git/trees/{tree_sha}")
    rows = tree.get("tree")
    if (tree.get("sha"), tree.get("truncated") is False, type(rows)) != (tree_sha, True, list):
        raise VerificationError("Invalid RepoWise documentation scope tree")
    entries = [row for row in rows if _documentation_entry_path(row) == component]
    if allow_missing and not entries:
        return None
    if len(entries) != 1:
        raise VerificationError("Missing or ambiguous RepoWise documentation path")
    return entries[0]


def _documentation_blob(repository, revision, components, client, *, allow_missing=False):
    """Prove a regular Markdown blob or an absent leaf in the pinned commit."""
    commit = client.get(f"repos/{repository}/git/commits/{revision}")
    if commit.get("sha") != revision or not isinstance(commit.get("tree"), dict):
        raise VerificationError("Invalid RepoWise documentation scope commit")
    tree_sha = sha(commit["tree"].get("sha"))
    for directory in components[:-1]:
        entry = _documentation_tree_entry(repository, tree_sha, directory, client)
        if (entry.get("type"), entry.get("mode")) != ("tree", "040000"):
            raise VerificationError("RepoWise documentation path requires regular directories")
        tree_sha = sha(entry.get("sha"))
    blob = _documentation_tree_entry(
        repository, tree_sha, components[-1], client, allow_missing=allow_missing
    )
    if blob is None:
        return None
    if (blob.get("type"), blob.get("mode")) != ("blob", "100644"):
        raise VerificationError("RepoWise scope skip requires a regular Markdown file")
    return sha(blob.get("sha"))


def _documentation_change(file):
    """Recognize in-place documentation edits and deletion of an existing design guide."""
    if not isinstance(file, dict) or file.get("previous_filename") is not None:
        raise VerificationError("RepoWise scope skip requires a documentation content edit")
    path = file.get("filename")
    if not isinstance(path, str) or not re.fullmatch(DOCUMENTATION_SCOPE_PATH, path):
        raise VerificationError("RepoWise scope skip requires an eligible documentation path")
    status = file.get("status")
    allowed_statuses = ("modified", "removed") if path.startswith("design/") else ("modified",)
    if status not in allowed_statuses:
        raise VerificationError("RepoWise scope skip requires a documentation content edit")
    return path, status


def _documentation_scope_changes(current, comparison):
    """Check that the exact comparison contains only distinct allowlisted paths."""
    files = comparison.get("files")
    count = current.get("changed_files")
    if (type(files), type(count)) != (list, int):
        raise VerificationError("Invalid RepoWise documentation diff or file count")
    if len(files) != count or not 1 <= count <= MAX_DOCUMENTATION_SCOPE_FILES:
        raise VerificationError(
            "RepoWise scope skip requires a complete bounded documentation diff"
        )
    changes = [_documentation_change(file) for file in files]
    if len({path for path, _ in changes}) != count:
        raise VerificationError("Duplicate RepoWise documentation path")
    return changes


def _require_documentation_scope(current, comparison, repository, client):
    """Prove every content edit or design-guide deletion in both exact revisions."""
    changes = _documentation_scope_changes(current, comparison)
    head, base = current["head"]["sha"], current["base"]["sha"]
    for path, status in changes:
        components = path.split("/")
        original = _documentation_blob(repository, base, components, client)
        removed = status == "removed"
        updated = _documentation_blob(repository, head, components, client, allow_missing=removed)
        if removed and updated is not None:
            raise VerificationError("RepoWise documentation deletion must be absent in the head")
        if updated == original:
            raise VerificationError("RepoWise scope skip requires a documentation content edit")


def repowise_disposition_author_ids(current):
    """Read numeric identities from current GitHub PR metadata."""
    repo = current["base"].get("repo")
    owner = repo.get("owner") if isinstance(repo, dict) else None
    return [
        actor.get("id")
        for actor in (current.get("user"), owner)
        if isinstance(actor, dict) and type(actor.get("id")) is int
    ]


def require_repowise_disposition(request):
    """Return the exact scan identity and scope after checking the author or owner disposition."""
    current = request.current
    head, base = current["head"]["sha"], current["base"]["sha"]
    accepted_scan = _repowise_scan(request.checks, head, base, ready_at=request.ready_at)
    check_id, needs_scope, _, completed_at = accepted_scan
    if needs_scope:
        _require_documentation_scope(
            current, request.comparison, request.repository, request.client
        )
    author_ids = repowise_disposition_author_ids(current)
    marker = f"<!-- oep-repowise-disposition:{head}:{base}:{check_id} -->"
    if not any(
        recorded_repowise_disposition(comment, marker, author_ids)
        and (completed_at is None or _ready_timestamp(comment.get("created_at")) >= completed_at)
        for comment in request.comments
    ):
        if request.ready_at is not None:
            raise ReadyCandidateParked
        raise VerificationError(
            "Record the RepoWise disposition for the current head, base and scan"
        )
    return accepted_scan


def require_unchanged_repowise_scan(request):
    """Reject new or changed report evidence published during the other gate checks."""
    if request.accepted_scan is None:
        return
    latest_scan = _repowise_scan(
        current_checks(request.repository, request.head, request.client),
        request.head,
        request.base,
        ready_at=request.ready_at,
    )
    if request.ready_at is not None and latest_scan[0] != request.accepted_scan[0]:
        raise ReadyCandidateParked
    if latest_scan != request.accepted_scan:
        raise VerificationError("RepoWise report changed. Review the current scan output")


def _require_codex_completion_fields(state):
    """Require both finding fields for a completed code review."""
    if state.get("status") == "completed" and any(
        type(state.get(field)) is not bool
        for field in ("has_any_findings", "has_unresolved_findings")
    ):
        raise VerificationError("Incomplete Codex review completion evidence")


def codex_review_state(comments, head):
    """Read Codex's published code-review state, never treating reactions as completion.

    Security-review state is a separate product and does not satisfy this gate.
    Findings remain subject to thread, formal-review and operator disposition.
    """
    summaries = [
        row
        for row in comments
        if provider_comment(row, "chatgpt-codex-connector[bot]", CODEX_BOT_ID, CODEX_APP_ID)
        and row["body"].startswith("<!-- codex-pull-request-review-summary -->\n")
    ]
    if not summaries:
        return None
    if len(summaries) != 1:
        raise VerificationError("Ambiguous Codex review summaries")
    state = _codex_code_review(summaries[0]["body"])
    if not isinstance(state, dict) or state.get("commit_sha") != head:
        return None
    _require_codex_completion_fields(state)
    return state


def _codex_code_review(body):
    """Decode the single bounded code-review marker from an authenticated publication."""
    markers = re.findall(r"(?m)^<!-- codex-review-state:v1 (.+) -->$", body)
    if len(markers) != 1 or len(markers[0]) > MAX_CODEX_STATE_CHARACTERS:
        raise VerificationError("Codex publication has no usable review state")
    try:
        return json.loads(markers[0])["code_review"]
    except (ValueError, KeyError, TypeError):
        raise VerificationError("Invalid Codex code-review state") from None


def greptile_completed_check(checks):
    """Recognize observed substantive Greptile completion, separately from summary publication."""
    latest = latest_check(checks, "Greptile Review", GREPTILE_APP_ID)
    if not latest or latest.get("status") != "completed" or latest.get("conclusion") != "success":
        return None
    output = latest.get("output")
    if (
        isinstance(output, dict)
        and output.get("title") == "Base review"
        and isinstance(output.get("summary"), str)
        and re.fullmatch(
            r"Greptile has reviewed the Pull Request\.\n\n[1-9][0-9]* files reviewed, [0-9]+ comments added\.",
            output["summary"],
        )
    ):
        return latest
    return None


def greptile_review_summary(comments, repository, head):
    """Require one authentic Greptile summary whose reviewed-commit link identifies this head."""
    summaries = [
        row
        for row in comments
        if provider_comment(row, "greptile-apps[bot]", GREPTILE_BOT_ID, GREPTILE_APP_ID)
        and row["body"].startswith("<!-- greptile_summary -->\n")
    ]
    if len(summaries) > 1:
        raise VerificationError("Ambiguous Greptile review summaries")
    return bool(
        summaries
        and re.search(
            r"Last reviewed commit: \[(?:\\[^\r\n]|[^\\\]\r\n])+\]\(https://github\.com/"
            + re.escape(repository)
            + r"/commit/"
            + re.escape(head)
            + r"\)",
            summaries[0]["body"],
        )
    )


def kody_completed_check(checks):
    """Find an authentic successful conclusion and exclude explicitly incomplete results."""
    latest = latest_check(checks, "Kody Code Review", KODY_APP_ID)
    if not latest or latest.get("status") != "completed" or latest.get("conclusion") != "success":
        return None
    output = latest.get("output")
    title = output.get("title") if isinstance(output, dict) else None
    if (
        isinstance(title, str)
        and title.strip()
        and not re.search(KODY_INCOMPLETE_TITLE, title, re.IGNORECASE)
    ):
        return latest
    return None


def _legacy_kody_completion(review):
    """Keep the original authenticated check whose summary itself attests publication."""
    output = review["output"]
    return (
        output.get("title") == "Code Review Complete"
        and output.get("summary")
        == "Review finished successfully. Suggestions (if any) were posted as PR/file comments."
    )


def _kody_completion_published(review, comments):
    """Match one machine receipt to the authenticated exact-head check's time window."""
    try:
        started = int(_ready_timestamp(review.get("started_at")).timestamp()) * 1000
        completed = int(_ready_timestamp(review.get("completed_at")).timestamp()) * 1000
    except VerificationError:
        return False
    if started > completed:
        return False
    receipts = [
        issued
        for row in comments
        if provider_comment(row, "kody-ai[bot]", KODY_BOT_ID, KODY_APP_ID)
        for issued in re.findall(KODY_COMPLETION_MARKER, row["body"])
        # GitHub truncates check timestamps to seconds. The receipt includes milliseconds.
        if started <= int(issued) < completed + 1000
    ]
    return len(receipts) == 1


def _review_from_publication(checks, comments, repository, head):
    """Match provider-specific completed publications independently of CodeRabbit."""
    kody = kody_completed_check(checks)
    if kody is not None and _kody_completion_published(kody, comments):
        return True
    if greptile_completed_check(checks) and greptile_review_summary(comments, repository, head):
        return True
    codex = codex_review_state(comments, head)
    return codex is not None and codex.get("status") == "completed"


def require_automated_review(checks, target):
    """Accept published current-head review evidence from an authenticated provider.

    Provider completion does not dispose of findings. The caller still checks all
    review threads, and the operator must evaluate outside-diff feedback too.
    """
    try:
        require_coderabbit_review(checks)
        return
    except VerificationError as error:
        coderabbit_error = str(error)
    kody = kody_completed_check(checks)
    if kody is not None and _legacy_kody_completion(kody):
        return
    if target.client is not None:
        comments = review_comments(target.repository, target.number, target.client)
        if _review_from_publication(checks, comments, target.repository, target.head):
            return
    raise VerificationError(
        f"No completed current-head CodeRabbit or Kody-ai review, nor Greptile or Codex. CodeRabbit: {coderabbit_error}"
    )


def _owner_review_run(run, title, base):
    """Match the exact audited dispatch on the trusted main revision."""
    if not isinstance(run, dict) or type(run.get("run_attempt")) is not int:
        return False
    expected_fields = {
        "display_title": title,
        "path": OWNER_REVIEW_WORKFLOW,
        "event": "workflow_dispatch",
        "head_branch": "main",
        "head_sha": base,
        "status": "completed",
        "conclusion": "success",
        "run_attempt": 1,
    }
    if any(run.get(key) != value for key, value in expected_fields.items()):
        return False
    return all(
        isinstance(run.get(key), dict) and run[key].get("id") == expected_id
        for key, expected_id in (
            ("actor", OWNER_REVIEW_ACCOUNT_ID),
            ("triggering_actor", OWNER_REVIEW_ACCOUNT_ID),
            ("head_repository", OWNER_REVIEW_REPOSITORY_ID),
            ("repository", OWNER_REVIEW_REPOSITORY_ID),
        )
    )


def _owner_review_exception(target):
    """Read the authorization from GitHub Actions. PR comments and labels cannot grant it."""
    if target.repository != OWNER_REVIEW_REPOSITORY:
        return None
    title = (
        f"Owner review exception for PR {target.number} at {sha(target.head)} on {sha(target.base)}"
    )
    runs = target.client.get(
        f"repos/{target.repository}/actions/workflows/review-state.yaml/runs"
        f"?event=workflow_dispatch&branch=main&head_sha={target.base}&status=success&per_page=50"
    ).get("workflow_runs")
    if not isinstance(runs, list):
        raise VerificationError("Owner review exception evidence is unavailable")
    for run in runs:
        if _owner_review_run(run, title, target.base) and _has_evidence_id(run):
            return run["id"]
    return None


def require_review_evidence(checks, target):
    """Use a provider review or the repository owner's audited exact-revision exception."""
    try:
        require_automated_review(checks, target)
    except VerificationError:
        run_id = _owner_review_exception(target)
        if run_id is None:
            raise
        print(f"Verified owner review exception from Actions run {run_id}.")


def _require_candidate_request(event):
    """Allow only an ordinary Ready event or a deliberate labeled retry."""
    action = event.get("action")
    if action == "ready_for_review":
        return
    if action == "labeled" and event.get("label", {}).get("name") == REQUEST_CI_LABEL:
        return
    raise VerificationError("Candidate CI requires Ready for review or a ci: run retry")


def check(event, repository, client):
    """Reject stale requests, missing evidence and pending/failed current-head checks.

    Ready for review or the retry label requests one candidate run. Its operator
    must first address every finding, including outside-diff comments. A successful review check proves
    review completion, not the disposition of every finding. Final merge review
    must still inspect threads and the full test result on the same head.
    """
    number, base, head = identity(event, repository)
    _require_candidate_request(event)
    path = f"repos/{repository}/pulls/{number}"

    def current_pr():
        """Bind admission to the open, ready PR's original immutable base and head."""
        current = client.get(path)
        if (
            current.get("state") != "open"
            or current.get("draft") is not False
            or not isinstance(current.get("head"), dict)
            or not isinstance(current.get("base"), dict)
            or current.get("head", {}).get("sha") != head
            or current.get("base", {}).get("sha") != base
        ):
            raise VerificationError(
                "PR changed or is not ready. Request CI on the current candidate"
            )
        return current

    current = current_pr()
    comparison = require_included_base(repository, head, base, client)
    file_count = changed_files(repository, number, current, client)
    checks = current_checks(repository, head, client)
    require_prerequisites(checks)
    reviewed = current.get("user", {}).get("login") != "dependabot[bot]"
    target = ReviewTarget(repository, number, head, base, client)
    if reviewed:
        require_review_evidence(checks, target)
    require_resolved_threads(repository, number, client)
    require_clear_formal_reviews(FormalReviewRequest(repository, number, head, base, client))
    ready_at = accepted = None
    try:
        if reviewed:
            if event["action"] == "ready_for_review":
                webhook_at = _ready_timestamp(event["pull_request"].get("updated_at"))
                ready_at = _ready_transition(
                    ReadyTransitionRequest(webhook_at, repository, number, (head, base), client)
                )
            accepted = require_repowise_disposition(
                DispositionRequest(
                    checks,
                    review_comments(repository, number, client),
                    current,
                    comparison,
                    repository,
                    client,
                    ready_at=ready_at,
                )
            )
    except ReadyCandidateParked:
        _require_same_file_count(current_pr(), file_count)
        return None
    _require_same_file_count(current_pr(), file_count)
    try:
        require_unchanged_repowise_scan(
            ScanUnchangedRequest(repository, head, base, client, accepted, ready_at=ready_at)
        )
    except ReadyCandidateParked:
        return None
    return head


def _require_same_file_count(current, file_count):
    """Ensure the frozen PR still advertises its proven inventory size."""
    final_count = current.get("changed_files")
    if type(final_count) is not int or final_count != file_count:
        raise VerificationError("PR file count changed during admission")


def main():
    """Gate PR label requests with a read-only token. Other events use their own CI routing."""
    if environ.get("GITHUB_EVENT_NAME") != "pull_request":
        print("No PR candidate admission needed for this event.")
    else:
        try:
            event = json.loads(Path(environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
            head = check(event, environ["GITHUB_REPOSITORY"], GitHub(environ["GITHUB_TOKEN"]))
        except (VerificationError, KeyError, OSError, ValueError, TypeError) as error:
            print(
                f"Candidate not admitted: {error}"
                if isinstance(error, VerificationError)
                else "Candidate evidence unavailable or invalid."
            )
            return 1
        if head is None:
            with Path(environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
                output.write("parked=true\n")
            print("Ready candidate parked for updated RepoWise evidence or a newer manual request.")
            return 0
        print(f"Candidate admitted: {head}, base: {event['pull_request']['base']['sha']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
