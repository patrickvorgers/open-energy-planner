"""Shared durable claims for initial PR candidates and expressly requested retries."""

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime

from script.ci.proof_git import VerificationError, sha

REPOSITORY = "patrickvorgers/open-energy-planner"
EMPTY_OID = "0" * 40
CLAIM_PREFIX = "refs/tags/oep-ci-claim/v1"
RUN_PREFIX = "refs/tags/oep-ci-run/v1"
REFS_QUERY = """
query CandidateClaims($owner: String!, $name: String!, $claim: String!, $run: String!) {
  repository(owner: $owner, name: $name) {
    claim: ref(qualifiedName: $claim) { target { __typename oid } }
    run: ref(qualifiedName: $run) { target { __typename oid } }
  }
}
"""
CREATE_REFS = """
mutation ClaimCandidate($input: UpdateRefsInput!) {
  updateRefs(input: $input) { clientMutationId }
}
"""


def number(value):
    """Require a positive GitHub numeric identity."""
    if type(value) is not int or value <= 0:
        raise VerificationError("Invalid candidate numeric identity")
    return value


def instant(value):
    """Convert GitHub time to a timezone-aware immutable point."""
    if not isinstance(value, str):
        raise VerificationError("Invalid candidate timestamp")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise VerificationError("Invalid candidate timestamp") from None
    if parsed.tzinfo is None:
        raise VerificationError("Invalid candidate timestamp")
    return parsed


def require_event_id(value):
    """Return one bounded immutable timeline identifier."""
    if not isinstance(value, str) or not 1 <= len(value) <= 128:
        raise VerificationError("Invalid candidate timeline event")
    return value


def report_sha256(accepted_scan):
    """Fingerprint the shared validator's canonical scan evidence without reparsing the report."""
    encoded = json.dumps(accepted_scan, separators=(",", ":"), ensure_ascii=True).encode()
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class CandidateClaim:
    """Bind the Ready generation, exact provider evidence and native workflow attempt."""

    pull: int
    generation: str
    head: str
    base: str
    scan: int
    report_sha256: str
    disposition: int
    run: int
    attempt: int
    retry_of: int
    label_event: str | None
    publisher: int
    published_at: str

    def __post_init__(self):
        """Refuse invalid inputs before they can select a namespace or a workflow."""
        for identifier in (
            self.pull,
            self.scan,
            self.disposition,
            self.run,
            self.attempt,
            self.publisher,
        ):
            number(identifier)
        if type(self.retry_of) is not int or self.retry_of < 0:
            raise VerificationError("Invalid candidate retry identity")
        if self.manual:
            require_event_id(self.label_event)
        elif self.retry_of:
            raise VerificationError("A candidate retry requires an explicit label event")
        require_event_id(self.generation)
        if not isinstance(self.report_sha256, str) or not re.fullmatch(
            r"[a-f0-9]{64}", self.report_sha256
        ):
            raise VerificationError("Invalid RepoWise report fingerprint")
        sha(self.head)
        sha(self.base)
        instant(self.published_at)

    @property
    def manual(self):
        """Identify reservations tied to an explicit label application."""
        return self.label_event is not None

    @property
    def key(self):
        """Share one slot per Ready generation or previous explicitly failed run."""
        identity = f"{self.pull}/{self.generation}/{self.retry_of}"
        return hashlib.sha256(identity.encode()).hexdigest()

    @property
    def refs(self):
        """Index the same claim by Ready generation and by native candidate attempt."""
        return (f"{CLAIM_PREFIX}/{self.pull}/{self.key}", run_ref(self.run, self.attempt))

    def message(self):
        """Produce exact bounded canonical metadata for the annotated Git tag."""
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))


def run_ref(run, attempt):
    """Find the immutable tag documenting a native GitHub workflow attempt."""
    return f"{RUN_PREFIX}/{number(run)}/{number(attempt)}"


def _oid(row):
    """Return one verified annotated-tag identity or explicit absence."""
    if row is None:
        return None
    target = row.get("target") if isinstance(row, dict) else None
    if not isinstance(target, dict) or target.get("__typename") != "Tag":
        raise VerificationError("Invalid candidate claim ref")
    return sha(target.get("oid"))


def _find(claim_ref, attempt_ref, client):
    """Read both references without treating permission errors as absence."""
    owner, name = REPOSITORY.split("/")
    response = client.post(
        "graphql",
        {
            "query": REFS_QUERY,
            "variables": {"owner": owner, "name": name, "claim": claim_ref, "run": attempt_ref},
        },
    )
    if response.get("errors"):
        raise VerificationError("Candidate claim inventory unavailable")
    try:
        refs = response["data"]["repository"]
        return _oid(refs["claim"]), _oid(refs["run"])
    except (KeyError, TypeError):
        raise VerificationError("Candidate claim inventory unavailable") from None


def _tag(claim, client):
    """Write an immutable, uniquely attributable tag object before atomically naming it."""
    response = client.create_candidate_tag(
        {
            "tag": claim.refs[1].removeprefix("refs/tags/"),
            "message": claim.message(),
            "object": claim.base,
            "type": "commit",
            "tagger": {
                "name": "github-actions[bot]",
                "email": "41898282+github-actions[bot]@users.noreply.github.com",
                "date": claim.published_at,
            },
        }
    )
    return sha(response.get("sha"))


def reserve(claim, client):
    """Atomically claim both indexes and reconcile only this publisher's exact object."""
    claim_ref, attempt_ref = claim.refs
    if any(_find(claim_ref, attempt_ref, client)):
        return False
    oid = _tag(claim, client)
    owner = client.get(f"repos/{REPOSITORY}")["node_id"]
    request = {
        "query": CREATE_REFS,
        "variables": {
            "input": {
                "repositoryId": owner,
                "clientMutationId": str(claim.publisher),
                "refUpdates": [
                    {"name": name, "beforeOid": EMPTY_OID, "afterOid": oid} for name in claim.refs
                ],
            }
        },
    }
    try:
        client.post("graphql", request)
    except VerificationError:
        pass
    observed = _find(claim_ref, attempt_ref, client)
    if observed == (oid, oid):
        return True
    if any(observed):
        return False
    raise VerificationError("Candidate claim was not confirmed")


def read_claim(run, attempt, client, *, missing_ok=False):
    """Verify both immutable claim indexes before admitting expensive workflow jobs."""
    attempt_ref = run_ref(run, attempt)
    _, oid = _find(attempt_ref, attempt_ref, client)
    if oid is None:
        if missing_ok:
            return None
        raise VerificationError("No current candidate claim for this attempt")
    tag = client.get(f"repos/{REPOSITORY}/git/tags/{oid}")
    try:
        claim = CandidateClaim(**json.loads(tag["message"]))
    except (TypeError, KeyError, ValueError):
        raise VerificationError("Invalid candidate claim object") from None
    if (
        tag.get("sha") != oid
        or tag.get("tag") != attempt_ref.removeprefix("refs/tags/")
        or tag.get("object", {}).get("sha") != claim.base
        or tag.get("object", {}).get("type") != "commit"
        or tag.get("message") != claim.message()
        or (claim.run, claim.attempt) != (run, attempt)
        or _find(*claim.refs, client) != (oid, oid)
    ):
        raise VerificationError("Candidate claim does not match the attempted run")
    return claim
