"""Keep review wire receipts closed to malformed, stale or mismatched evidence."""

import json

import pytest

from script.ci.check_commit_signatures import VerificationError
from script.ci.review_orchestration import STATE_PREFIX, confirmed_comment, parse_durable_state

HEAD = "2" * 40
BASE = "1" * 40
SENT = "2026-12-02T09:00:00+00:00"


def durable_receipt():
    """Represent an independently specified legacy receipt using the persisted schema."""
    return {
        "request": 10,
        "consumed": 10,
        "sequence": 3,
        "command": 11,
        "checks_after": 15,
        "queries": 1,
        "reviews": 0,
        "kody_used": False,
        "head": HEAD,
        "base": BASE,
        "target": "codex",
        "phase": "sending",
        "started": "2026-12-02T08:00:00+00:00",
        "sent": SENT,
        "resume": None,
    }


def state_envelope(state):
    """Use the stored controller wire representation, independent of production formatting."""
    return STATE_PREFIX + json.dumps(state) + " -->\nStored request state."


def test_legacy_and_credit_receipts_keep_their_wire_identity():
    """Older receipts get existing defaults and an authenticated owner's credit tuple survives."""
    old = durable_receipt()
    decoded = parse_durable_state(state_envelope(old))
    assert decoded == {**old, "greptile_used": False, "codex_used": False}
    current = {
        **old,
        "publisher_id": 1001,
        "greptile_used": True,
        "codex_used": True,
        "greptile_credit": [42, 41, "2026-12-02T08:55:00+00:00"],
    }
    assert parse_durable_state(state_envelope(current)) == current


@pytest.mark.parametrize(
    "change",
    [
        {"target": "greptile", "greptile_credit": [42, 41, SENT]},
        {"greptile_credit": [42, False, SENT]},
        {"greptile_credit": [41, 42, SENT]},
        {"greptile_credit": [42, 41, "2026-12-02T09:00:01+00:00"]},
        {"greptile_credit": {"response": 42, "original_command": 41, "created_at": SENT}},
    ],
)
def test_credit_receipt_cannot_authorize_another_provider_or_command(change):
    """Fail closed on credit evidence outside the selected phase, identity and chronology."""
    with pytest.raises(VerificationError, match="Invalid durable Greptile credit evidence"):
        parse_durable_state(state_envelope({**durable_receipt(), **change}))


@pytest.mark.parametrize(
    "override",
    [
        {"id": None},
        {"databaseId": True},
        {"createdAt": "not-an-instant"},
        {"body": "different acknowledgement"},
    ],
)
def test_graphql_publication_must_confirm_the_exact_outbox_comment(override):
    """A response value never substitutes for the expected body and durable comment identity."""
    body = "Fixture command and immutable receipt marker"
    original = {"id": "fixture-node", "databaseId": 75, "body": body, "createdAt": SENT}

    def response(node):
        """Construct only the established GraphQL response path."""
        return {"data": {"addComment": {"commentEdge": {"node": node}}}}

    assert confirmed_comment(response(original), body) == original
    with pytest.raises(VerificationError, match="publication was not confirmed"):
        confirmed_comment(response({**original, **override}), body)
