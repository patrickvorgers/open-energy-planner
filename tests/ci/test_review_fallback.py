"""Verify exact terminal failure meanings before the controller seeks fallback evidence."""

import pytest

from script.ci.review_orchestration import _terminal_fallback_target


@pytest.mark.parametrize(
    ("phase", "name", "conclusion", "title", "target"),
    [
        ("coderabbit", "current", "timed_out", None, "kody"),
        ("greptile", "current", "timed_out", None, "codex"),
        ("kody", "current", "timed_out", None, "greptile"),
        ("kody", "current", "failure", "Code Review Failed", "greptile"),
        ("coderabbit", "current", "failure", "Code Review Failed", None),
        ("greptile", "current", "failure", "Code Review Failed", None),
        ("kody", "current", "failure", "Ordinary review output", None),
        ("kody", "current", "cancelled", "Code Review Failed", None),
        ("kody", "obsolete", "timed_out", None, None),
        ("codex", "current", "timed_out", None, None),
    ],
)
def test_terminal_fallback_matches_provider_and_documented_outcome(
    phase, name, conclusion, title, target
):
    """Only the current provider's documented terminal signal names a fallback candidate."""
    check = {
        "name": name,
        "conclusion": conclusion,
        "output": {"title": title} if title else None,
    }

    assert _terminal_fallback_target(phase, "current", check) == target
