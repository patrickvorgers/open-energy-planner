"""Store exact forecast and historical evidence in shared archive blocks."""

import gzip
import json
import zlib
from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from itertools import batched, groupby, pairwise
from math import isfinite

from sqlalchemy import select

from open_energy_planner.core.units import SECONDS_PER_DAY
from open_energy_planner.storage.adapters.lifecycle.archive_ids import next_archive_id
from open_energy_planner.storage.adapters.lifecycle.document_references import archive_family
from open_energy_planner.storage.adapters.lifecycle.schema import (
    FORECAST_BLOCK_LINKS,
    FORECAST_BLOCKS,
)
from open_energy_planner.storage.adapters.payloads import (
    MAX_COMPRESSED_JSON_BYTES,
    _inflate_single_member,
    decode_payload,
    encode_payload,
)

FORECAST_PAYLOAD_PREFIX = "oep:forecast-blocks:"
BLOCK_SECONDS = 6 * 3600
BLOCK_COMPRESSION_LEVEL = 6
BATCH_IDS = 128
SERIES_FIELDS = {"steps", "energies"}
SOLAR_FIT_KIND = "historical-fit"
HISTORY_CHUNK_PREFIX = "history-import-chunk-"
DAYS_PER_WEEK = 7
UNIX_EPOCH_WEEKDAY = 3  # Thursday, with Monday indexed as zero.
ARCHIVE_KINDS = {
    ("solar", "forecast"),
    ("solar", SOLAR_FIT_KIND),
    ("demand", "forecast"),
    ("demand", "consumer-forecast"),
}


def archive_has_blocks(namespace, name):
    """Match immutable documents whose storage can span multiple rows."""
    kind, _ = archive_family(namespace, name)
    return (namespace, kind) in ARCHIVE_KINDS or archive_shares_history_weeks(namespace, name)


def archive_shares_weather_runs(namespace, name):
    """Recognize the immutable solar replay fits that share exact weather cohorts."""
    kind, _ = archive_family(namespace, name)
    return namespace == "solar" and kind == SOLAR_FIT_KIND


def archive_shares_history_weeks(namespace, name):
    """Recognize historical solar and demand imports without changing their retention."""
    return namespace in {"solar", "demand"} and name.startswith(HISTORY_CHUNK_PREFIX)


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


@dataclass(frozen=True)
class _Block:
    """Canonical rows with a UTC bucket only for interval series."""

    bucket: int | None
    rows: tuple[str, ...]
    full: bool
    raw: bytes
    digest: str


def _groups(value, intervals):
    """Retain original order and group by each interval's UTC start."""
    for bucket, group in groupby(zip(intervals, value), lambda row: row[0][0] // BLOCK_SECONDS):
        members = list(group)
        bounds = bucket * BLOCK_SECONDS, (bucket + 1) * BLOCK_SECONDS
        full = (members[0][0][0], members[-1][0][1]) == bounds
        full = full and all(left[0][1] == right[0][0] for left, right in pairwise(members))
        rows = tuple(_json(row) for _, row in members)
        raw = ("[" + ",".join(rows) + "]").encode()
        yield _Block(bucket, rows, full, raw, sha256(raw).hexdigest())


def _binary(raw):
    """Compress individual blocks when profitable, within the shared JSON byte bound."""
    if len(raw) > MAX_COMPRESSED_JSON_BYTES:
        return raw
    compressed = gzip.compress(raw, compresslevel=BLOCK_COMPRESSION_LEVEL, mtime=0)
    return min(raw, compressed, key=len)


def _rows(digest, payload):
    """Verify the original uncompressed contents before restoring their JSON array."""
    raw = _inflate_single_member(payload) if payload.startswith(b"\x1f\x8b") else payload
    if sha256(raw).hexdigest() != digest:
        raise ValueError("Invalid stored forecast block")
    rows = json.loads(raw)
    if not isinstance(rows, list) or not rows:
        raise ValueError("Invalid stored forecast block")
    return rows


def _existing_blocks(connection, blocks):
    """Resolve whole-block matches before considering any slices."""
    table = FORECAST_BLOCKS
    digests = sorted({block.digest for block in blocks})
    existing = {}
    for batch in batched(digests, BATCH_IDS):
        existing.update(
            connection.execute(
                select(table.c.digest, table.c.id).where(table.c.digest.in_(batch))
            ).all()
        )
    return existing


def _full_candidates(connection, buckets):
    """Load complete blocks only for buckets that need an edge match."""
    table = FORECAST_BLOCKS
    candidates = defaultdict(list)
    for batch in batched(sorted(buckets), BATCH_IDS):
        rows = connection.execute(
            select(table.c.full_bucket, table.c.id, table.c.digest, table.c.payload)
            .where(table.c.full_bucket.in_(batch))
            .order_by(table.c.id)
        )
        for bucket, block_id, digest, payload in rows:
            candidates[bucket].append((block_id, tuple(map(_json, _rows(digest, payload)))))
    return candidates


def _find_slice(candidates, rows):
    """Require every serialized row in the requested slice to match exactly."""
    for block_id, candidate in candidates:
        try:
            offset = candidate.index(rows[0])
        except ValueError:
            continue
        if candidate[offset : offset + len(rows)] == rows:
            return [block_id, offset, len(rows)]
    return None


class _BlockWriter:
    """Resolve all blocks in a forecast and publish new blocks in bounded inserts."""

    def __init__(self, connection, blocks):
        """Preload whole and edge candidates once for the document."""
        self.connection = connection
        self.existing = _existing_blocks(connection, blocks)
        buckets = {
            block.bucket
            for block in blocks
            if block.bucket is not None and not block.full and block.digest not in self.existing
        }
        self.candidates = _full_candidates(connection, buckets)
        self.pending = []
        self.next_id = None

    def reference(self, block):
        """Return a block ID or a block ID with a zero-based row offset and length."""
        existing = self.existing.get(block.digest)
        if existing is not None:
            return existing
        if block.bucket is not None and not block.full:
            match = _find_slice(self.candidates[block.bucket], block.rows)
            if match is not None:
                return match
        return self._add(block)

    def _add(self, block):
        """Allocate one private ID and make the new whole block available to later arrays."""
        if self.next_id is None:
            self.next_id = next_archive_id(self.connection, FORECAST_BLOCKS)
        block_id = self.next_id
        self.next_id += 1
        self.pending.append(
            {
                "id": block_id,
                "digest": block.digest,
                "full_bucket": block.bucket if block.full else None,
                "payload": _binary(block.raw),
            }
        )
        self.existing[block.digest] = block_id
        if block.full:
            self.candidates[block.bucket].append((block_id, block.rows))
        return block_id

    def flush(self):
        """Store only new blocks, using the caller's single archive transaction."""
        for batch in batched(self.pending, BATCH_IDS):
            self.connection.execute(FORECAST_BLOCKS.insert(), list(batch))


def _selection_path(path):
    """Recognize the two model selection fields of a composite demand forecast."""
    return tuple(path) == ("components", "residual_selection") or (
        len(path) == 4
        and tuple(path[:2]) == ("components", "devices")
        and type(path[2]) is int
        and path[3] == "model_selection"
    )


def _extract(value, path, series, share_selection):
    """Record block paths explicitly without placing markers in forecast values."""
    if isinstance(value, dict):
        if share_selection and _selection_path(path):
            series.append((path, (_shared_rows([value]),)))
            return None
        return {
            key: _extract(item, (*path, key), series, share_selection)
            for key, item in value.items()
        }
    if not isinstance(value, list):
        return value
    intervals = _intervals(value) if path and path[-1] in SERIES_FIELDS else ()
    if intervals:
        series.append((path, tuple(_groups(value, intervals))))
        return None
    return [
        _extract(item, (*path, index), series, share_selection) for index, item in enumerate(value)
    ]


def _shared_rows(value):
    """Encode an ordered array without an interval bucket or slice lookup."""
    rows = tuple(map(_json, value))
    raw = ("[" + ",".join(rows) + "]").encode()
    return _Block(None, rows, False, raw, sha256(raw).hexdigest())


def _extract_weather_runs(value, series):
    """Share only a nonempty original run list, keeping its order and duplicates."""
    runs = value.get("run_references") if isinstance(value, dict) else None
    if not isinstance(runs, list) or not runs or not all(isinstance(run, str) for run in runs):
        return value
    series.append((("run_references",), (_shared_rows(runs),)))
    return {**value, "run_references": None}


def _history_week(row):
    """Return the Monday-based UTC week of the original Unix timestamp in seconds."""
    return (row[0] // SECONDS_PER_DAY + UNIX_EPOCH_WEEKDAY) // DAYS_PER_WEEK


def _has_history_timestamp(row):
    """Recognize rows whose first field can be assigned a UTC week."""
    if not isinstance(row, list) or not row:
        return False
    timestamp = row[0]
    return type(timestamp) in (int, float) and isfinite(timestamp)


def _extract_history_weeks(value, series):
    """Share consecutive runs from the same UTC week without sorting or altering readings."""
    hours = value.get("hours") if isinstance(value, dict) else None
    if not isinstance(hours, list) or not hours or not all(map(_has_history_timestamp, hours)):
        return value
    blocks = tuple(_shared_rows(rows) for _, rows in groupby(hours, key=_history_week))
    series.append((("hours",), blocks))
    return {**value, "hours": None}


def _block_id(reference):
    """Read the numeric address from a full-block reference or slice."""
    return reference if type(reference) is int else reference[0]


def pack_forecast(
    connection, value, *, share_selection=False, share_weather_runs=False, share_history_weeks=False
):
    """Encode exact series as an ordered manifest of reusable blocks."""
    series = []
    if share_history_weeks:
        manifest = _extract_history_weeks(value, series)
    elif share_weather_runs:
        manifest = _extract_weather_runs(value, series)
    else:
        manifest = _extract(value, (), series, share_selection)
    if not series:
        return encode_payload(_json(value)), set()
    writer = _BlockWriter(connection, tuple(block for _, blocks in series for block in blocks))
    references = []
    links = set()
    for path, blocks in series:
        refs = [writer.reference(block) for block in blocks]
        links.update(map(_block_id, refs))
        # A bare integer restores a selection dictionary. Reference lists restore arrays.
        references.append((path, refs[0] if _selection_path(path) else refs))
    writer.flush()
    payload = FORECAST_PAYLOAD_PREFIX + encode_payload(_json([manifest, references]))
    return payload, links


def _linked_rows(blocks, reference):
    """Resolve a full block or validate a nonempty in-bounds slice before restoring it."""
    rows = blocks[_block_id(reference)]
    if type(reference) is int:
        return deepcopy(rows)
    _, offset, count = reference
    if (
        type(offset) is not int
        or type(count) is not int
        or not 0 <= offset < offset + count <= len(rows)
    ):
        raise ValueError("Invalid stored forecast range")
    return deepcopy(rows[offset : offset + count])


def _restore_series(manifest, series, blocks):
    """Put exact arrays back into their recorded positions in the document."""
    for path, refs in series:
        parent = manifest
        for part in path[:-1]:
            parent = parent[part]
        if parent[path[-1]] is not None:
            raise ValueError("Invalid stored forecast path")
        if type(refs) is int:
            rows = blocks[refs]
            if not _selection_path(path) or len(rows) != 1 or not isinstance(rows[0], dict):
                raise ValueError("Invalid stored forecast selection")
            parent[path[-1]] = deepcopy(rows[0])
        else:
            parent[path[-1]] = [
                row for reference in refs for row in _linked_rows(blocks, reference)
            ]
    return manifest


def _manifests(payloads):
    """Parse each representation and collect the IDs needed for the entire read page."""
    parsed = {}
    block_ids = set()
    for name, payload in payloads:
        if payload.startswith(FORECAST_PAYLOAD_PREFIX):
            manifest, series, ids = _read_manifest(payload)
            block_ids.update(ids)
            parsed[name] = manifest, series
        else:
            parsed[name] = json.loads(decode_payload(payload)), ()
    return parsed, block_ids


def _read_manifest(payload):
    """Validate the block envelope while plain-payload readers retain their original errors."""
    try:
        manifest, series = json.loads(decode_payload(payload.removeprefix(FORECAST_PAYLOAD_PREFIX)))
        block_ids = set()
        for _, refs in series:
            block_ids.update((refs,) if type(refs) is int else map(_block_id, refs))
        return manifest, series, block_ids
    except (IndexError, KeyError, TypeError, ValueError):
        raise ValueError("Stored forecast blocks are invalid or missing") from None


def _load_blocks(connection, block_ids):
    """Fetch each block once per page, bounding SQL parameters across all supported engines."""
    table = FORECAST_BLOCKS
    blocks = {}
    for batch in batched(sorted(block_ids), BATCH_IDS):
        rows = connection.execute(
            select(table.c.id, table.c.digest, table.c.payload).where(table.c.id.in_(batch))
        )
        blocks.update((block_id, _rows(digest, payload)) for block_id, digest, payload in rows)
    return blocks


def iter_unpacked_documents(connection, payloads):
    """Restore one document at a time after loading shared blocks for the bounded page."""
    parsed, block_ids = _manifests(payloads)
    try:
        blocks = _load_blocks(connection, block_ids)
        for name in tuple(parsed):
            manifest, series = parsed.pop(name)
            yield name, _restore_series(manifest, series, blocks)
    except (IndexError, KeyError, TypeError, ValueError, zlib.error):
        raise ValueError("Stored forecast blocks are invalid or missing") from None


def unpack_documents(connection, payloads):
    """Read ordinary or block-encoded documents, sharing lookups across a batch."""
    return dict(iter_unpacked_documents(connection, payloads))


def unpack_document(connection, payload):
    """Restore one archive document with the same decoding rules as a page."""
    return unpack_documents(connection, ((None, payload),))[None]


def collect_unused_forecast_blocks(connection, block_ids):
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
                FORECAST_BLOCK_LINKS.c.document_id == owner_id
            )
        )
    )


def replace_forecast_links(connection, document_id, block_ids):
    """Keep ownership synchronized with the document and reclaim replaced blocks."""
    previous = _owner_links(connection, document_id)
    removed = previous - block_ids
    added = block_ids - previous
    if added:
        connection.execute(
            FORECAST_BLOCK_LINKS.insert(),
            [{"document_id": document_id, "block_id": block_id} for block_id in sorted(added)],
        )
    links = FORECAST_BLOCK_LINKS
    key = links.c.document_id == document_id
    if not block_ids and removed:
        connection.execute(links.delete().where(key))
    elif removed:
        for batch in batched(sorted(removed), BATCH_IDS):
            connection.execute(links.delete().where(key, links.c.block_id.in_(batch)))
    collect_unused_forecast_blocks(connection, removed)


def forecast_block_ids(connection, document_ids):
    """Capture affected block IDs before deleting a bounded family of documents."""
    return set(
        connection.scalars(
            select(FORECAST_BLOCK_LINKS.c.block_id).where(
                FORECAST_BLOCK_LINKS.c.document_id.in_(document_ids)
            )
        )
    )
