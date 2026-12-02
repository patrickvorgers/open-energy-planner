"""Store exact forecast intervals in shared UTC-aligned blocks."""

import gzip
import json
import zlib
from datetime import datetime
from hashlib import sha256
from itertools import batched, groupby, pairwise

from sqlalchemy import select

from open_energy_planner.storage.adapters.lifecycle.document_references import (
    archive_family,
    next_archive_id,
)
from open_energy_planner.storage.adapters.lifecycle.schema import (
    FORECAST_BLOCK_LINKS,
    FORECAST_BLOCKS,
    FORECAST_MANIFESTS,
)
from open_energy_planner.storage.adapters.payloads import (
    MAX_COMPRESSED_JSON_BYTES,
    _inflate_single_member,
    decode_payload,
    encode_payload,
)

FORECAST_PAYLOAD_PREFIX = "oep:forecast-blocks:"
BLOCK_SECONDS = 6 * 3600
BATCH_IDS = 128
SERIES_FIELDS = {"steps", "energies"}
ARCHIVE_KINDS = {("solar", "forecast"), ("demand", "forecast"), ("demand", "consumer-forecast")}


def archive_has_blocks(namespace, name):
    """Match only the immutable forecast types that own block storage."""
    kind, _ = archive_family(namespace, name)
    return (namespace, kind) in ARCHIVE_KINDS


def _json(value):
    """Keep archived numbers and field names exact and deterministic."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _seconds(value):
    """Read an aware ISO time without rounding or inferring its timezone."""
    if not isinstance(value, str):
        raise TypeError("Invalid forecast interval time")
    instant = datetime.fromisoformat(value)
    if instant.utcoffset() is None or instant.microsecond:
        raise ValueError("Invalid forecast interval time")
    return int(instant.timestamp())


def _intervals(value):
    """Admit only rows with an explicit positive duration and aware interval start."""
    if not value or any(not isinstance(row, dict) for row in value):
        return ()
    try:
        intervals = [_bounds(row) for row in value]
    except (TypeError, ValueError, OverflowError, OSError):
        return ()
    if any(start >= end for start, end in intervals):
        return ()
    return intervals


def _bounds(row):
    """Derive coverage from an explicit end or the forecast's duration in hours."""
    start = _seconds(row.get("start"))
    if "end" in row:
        return start, _seconds(row["end"])
    duration = row.get("duration_h")
    if type(duration) not in (int, float):
        raise ValueError("Invalid forecast interval duration")
    return start, start + round(duration * 3600)


def _groups(value, intervals):
    """Retain original order and group by each interval's UTC start."""
    for bucket, group in groupby(zip(intervals, value), lambda row: row[0][0] // BLOCK_SECONDS):
        members = list(group)
        bounds = bucket * BLOCK_SECONDS, (bucket + 1) * BLOCK_SECONDS
        full = (members[0][0][0], members[-1][0][1]) == bounds
        full = full and all(left[0][1] == right[0][0] for left, right in pairwise(members))
        yield bucket, tuple(_json(row) for _, row in members), full


def _binary(raw):
    """Compress individual blocks when profitable, within the shared JSON byte bound."""
    if len(raw) > MAX_COMPRESSED_JSON_BYTES:
        return raw
    compressed = gzip.compress(raw, compresslevel=6, mtime=0)
    return min(raw, compressed, key=len)


def _rows(payload):
    """Decode and validate a block's JSON array."""
    raw = _inflate_single_member(payload) if payload.startswith(b"\x1f\x8b") else payload
    rows = json.loads(raw)
    if not isinstance(rows, list) or not rows:
        raise ValueError("Invalid stored forecast block")
    return rows


class _BlockWriter:
    """Reuse exact whole blocks or contiguous slices of already stored full blocks."""

    def __init__(self, connection):
        """Keep candidate lists local to a single document write."""
        self.connection = connection
        self.candidates = {}

    def reference(self, bucket, rows, full):
        """Return a block ID or a block ID with a zero-based row offset and length."""
        raw = ("[" + ",".join(rows) + "]").encode()
        digest = sha256(raw).hexdigest()
        existing = self.connection.scalar(
            select(FORECAST_BLOCKS.c.id).where(FORECAST_BLOCKS.c.digest == digest)
        )
        if existing is not None:
            return existing
        if not full:
            match = self._find_slice(bucket, rows)
            if match is not None:
                return match
        block_id = next_archive_id(self.connection, FORECAST_BLOCKS)
        self.connection.execute(
            FORECAST_BLOCKS.insert().values(
                id=block_id,
                digest=digest,
                full_bucket=bucket if full else None,
                payload=_binary(raw),
            )
        )
        if full:
            self.candidates.pop(bucket, None)
        return block_id

    def _find_slice(self, bucket, rows):
        """Require every serialized row in the requested slice to match exactly."""
        if bucket not in self.candidates:
            table = FORECAST_BLOCKS
            candidates = self.connection.execute(
                select(table.c.id, table.c.payload).where(table.c.full_bucket == bucket)
            )
            self.candidates[bucket] = [
                (block_id, tuple(map(_json, _rows(payload)))) for block_id, payload in candidates
            ]
        for block_id, candidate in self.candidates[bucket]:
            try:
                offset = candidate.index(rows[0])
            except ValueError:
                continue
            if candidate[offset : offset + len(rows)] == rows:
                return [block_id, offset, len(rows)]
        return None


def _extract(value, path, series, writer):
    """Record list paths explicitly so original metadata cannot collide with block markers."""
    if isinstance(value, dict):
        return {key: _extract(item, (*path, key), series, writer) for key, item in value.items()}
    if not isinstance(value, list):
        return value
    intervals = _intervals(value) if path and path[-1] in SERIES_FIELDS else ()
    if intervals:
        references = [writer.reference(*group) for group in _groups(value, intervals)]
        series.append([path, references])
        return None
    return [_extract(item, (*path, index), series, writer) for index, item in enumerate(value)]


def _block_id(reference):
    """Read the numeric address from a full-block reference or slice."""
    return reference if type(reference) is int else reference[0]


def pack_forecast(connection, value):
    """Encode admitted forecast arrays and return the exact set of referenced blocks."""
    series = []
    manifest = _extract(value, (), series, _BlockWriter(connection))
    if not series:
        return encode_payload(_json(value)), set()
    links = {_block_id(reference) for _, series_refs in series for reference in series_refs}
    payload = FORECAST_PAYLOAD_PREFIX + encode_payload(_json([manifest, series]))
    return payload, links


def _linked_rows(blocks, reference):
    """Resolve a full block or validate a nonempty in-bounds slice before restoring it."""
    rows = blocks[_block_id(reference)]
    if type(reference) is int:
        return rows
    _, offset, count = reference
    if (
        type(offset) is not int
        or type(count) is not int
        or not 0 <= offset < offset + count <= len(rows)
    ):
        raise ValueError("Invalid stored forecast range")
    return rows[offset : offset + count]


def _restore_series(manifest, series, blocks):
    """Put exact arrays back into their recorded positions in the document."""
    for path, refs in series:
        parent = manifest
        for part in path[:-1]:
            parent = parent[part]
        if parent[path[-1]] is not None:
            raise ValueError("Invalid stored forecast path")
        parent[path[-1]] = [row for reference in refs for row in _linked_rows(blocks, reference)]
    return manifest


def unpack_document(connection, payload):
    """Read ordinary or block-encoded JSON with unchanged logical document contents."""
    if not payload.startswith(FORECAST_PAYLOAD_PREFIX):
        return json.loads(decode_payload(payload))
    try:
        manifest, series = json.loads(decode_payload(payload.removeprefix(FORECAST_PAYLOAD_PREFIX)))
        block_ids = {_block_id(reference) for _, refs in series for reference in refs}
        table = FORECAST_BLOCKS
        blocks = {}
        for batch in batched(sorted(block_ids), BATCH_IDS):
            rows = connection.execute(
                select(table.c.id, table.c.payload).where(table.c.id.in_(batch))
            )
            blocks.update((block_id, _rows(block_payload)) for block_id, block_payload in rows)
        return _restore_series(manifest, series, blocks)
    except (IndexError, KeyError, TypeError, ValueError, zlib.error):
        raise ValueError("Stored forecast blocks are invalid or missing") from None


def _collect_unused(connection, block_ids):
    """Reclaim only blocks whose last owner no longer exists."""
    for batch in batched(sorted(block_ids), BATCH_IDS):
        connection.execute(
            FORECAST_BLOCKS.delete().where(
                FORECAST_BLOCKS.c.id.in_(batch),
                ~select(FORECAST_BLOCK_LINKS.c.block_id)
                .where(FORECAST_BLOCK_LINKS.c.block_id == FORECAST_BLOCKS.c.id)
                .exists(),
            )
        )


def _owner_links(connection, owner_id):
    """Return one immutable manifest's existing block IDs."""
    return set(
        connection.scalars(
            select(FORECAST_BLOCK_LINKS.c.block_id).where(
                FORECAST_BLOCK_LINKS.c.manifest_id == owner_id
            )
        )
    )


def replace_forecast_links(connection, namespace, name, block_ids):
    """Keep ownership synchronized with the document and reclaim replaced blocks."""
    table = FORECAST_MANIFESTS
    key = (table.c.namespace == namespace) & (table.c.name == name)
    owner_id = connection.scalar(select(table.c.id).where(key))
    if owner_id is None and not block_ids:
        return
    if owner_id is None:
        owner_id = next_archive_id(connection, table)
        connection.execute(table.insert().values(id=owner_id, namespace=namespace, name=name))
        previous = set()
    else:
        previous = _owner_links(connection, owner_id)
    removed = previous - block_ids
    added = block_ids - previous
    if added:
        connection.execute(
            FORECAST_BLOCK_LINKS.insert(),
            [{"manifest_id": owner_id, "block_id": block_id} for block_id in sorted(added)],
        )
    for batch in batched(sorted(removed), BATCH_IDS):
        connection.execute(
            FORECAST_BLOCK_LINKS.delete().where(
                FORECAST_BLOCK_LINKS.c.manifest_id == owner_id,
                FORECAST_BLOCK_LINKS.c.block_id.in_(batch),
            )
        )
    if not block_ids:
        connection.execute(table.delete().where(table.c.id == owner_id))
    _collect_unused(connection, removed)


def forget_forecast_links(connection, namespace, names):
    """Remove owners and collect unreferenced blocks before deleting forecast documents."""
    for name in names:
        if archive_has_blocks(namespace, name):
            replace_forecast_links(connection, namespace, name, set())
