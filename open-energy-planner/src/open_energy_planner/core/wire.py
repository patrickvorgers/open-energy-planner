"""Decode settings records while optionally preserving the context of validation errors."""

from contextlib import nullcontext


def parse_setting_records(records, kind, build, *, record_context=None):
    """Parse records in order, with an optional context factory for each row.

    The factory receives the record kind and raw row so setup can attach field
    ownership to validation errors. Other callers retain the original exceptions.
    """
    parsed = []
    for record in records:
        with record_context(kind, record) if record_context else nullcontext():
            parsed.append(build(record))
    return tuple(parsed)
