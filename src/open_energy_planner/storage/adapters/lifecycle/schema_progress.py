"""Publish bounded, process-local schema migration progress to the startup gateway."""

from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum


class SchemaPhase(StrEnum):
    """Stable phases available to any versioned conversion."""

    PREPARING = "preparing"
    CONVERTING = "converting"
    INDEXING = "indexing"
    INDEXING_PLANS = "indexing_plans"
    REPLACING_INDEX = "replacing_index"
    VERIFYING = "verifying"
    SAVING = "saving"
    RELEASING = "releasing"
    STARTING = "starting"


@dataclass(frozen=True)
class ConversionProgress:
    """Identify a registered transition within the validated upgrade path."""

    step: int
    total: int
    label: str


SCHEMA_CONVERSION: ContextVar[ConversionProgress | None] = ContextVar(
    "schema-conversion", default=None
)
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
