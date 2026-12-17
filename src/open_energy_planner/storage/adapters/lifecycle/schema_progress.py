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
    STARTING = "starting"


Progress = Callable[[SchemaPhase, int | None, int | None], None]
SCHEMA_PROGRESS: ContextVar[Progress | None] = ContextVar("schema-progress", default=None)


def report_schema_progress(
    phase: SchemaPhase, *, done: int | None = None, total: int | None = None
) -> None:
    """Publish a fixed phase and optional consistent counts without exposing stored data."""
    if (done is None) != (total is None) or (
        done is not None
        and (type(done) is not int or type(total) is not int or not 0 <= done <= total)
    ):
        raise ValueError("Invalid database conversion progress")
    if reporter := SCHEMA_PROGRESS.get():
        reporter(SchemaPhase(phase), done, total)
