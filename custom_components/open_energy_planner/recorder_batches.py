"""Share native Recorder batching and numeric admission across history readers."""

from math import isfinite

RECORDER_CHANNEL_BATCH_SIZE = 64


def channel_batches(entities):
    """Yield deterministic channel batches without imposing a total installation-size limit."""
    ordered = sorted(set(entities))
    for offset in range(0, len(ordered), RECORDER_CHANNEL_BATCH_SIZE):
        yield ordered[offset : offset + RECORDER_CHANNEL_BATCH_SIZE]


def finite_recorder_number(value):
    """Require an actual finite Recorder number, excluding booleans."""
    return type(value) in (int, float) and isfinite(value)
