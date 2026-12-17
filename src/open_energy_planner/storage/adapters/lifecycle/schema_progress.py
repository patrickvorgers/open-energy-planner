"""Publish bounded, process-local schema migration progress to the startup gateway."""

from collections.abc import Callable
from contextvars import ContextVar
from enum import StrEnum


class SchemaPhase(StrEnum):
    """Stable phases available to any versioned conversion."""

    PREPARING = "preparing"
    CONVERTING = "converting"
    INDEXING = "indexing"
    VERIFYING = "verifying"
    RELEASING = "releasing"
    STARTING = "starting"


Progress = Callable[[SchemaPhase, int | None, int | None], None]
SCHEMA_PROGRESS: ContextVar[Progress | None] = ContextVar("schema-progress", default=None)


def report_schema_progress(
    phase: SchemaPhase, *, done: int | None = None, total: int | None = None
) -> None:
    """Publish a fixed phase and optional consistent counts without exposing stored data."""
    counts = (done, total)
    numbered = all(type(count) is int for count in counts) and 0 <= done <= total
    if counts != (None, None) and not numbered:
        raise ValueError("Invalid database conversion progress")
    if reporter := SCHEMA_PROGRESS.get():
        reporter(SchemaPhase(phase), done, total)
