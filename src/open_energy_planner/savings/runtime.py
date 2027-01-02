"""App-owned settlement orchestration. Original plans and measured evidence are never rewritten."""

import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from itertools import pairwise
from zoneinfo import ZoneInfo

from open_energy_planner.core.calendar import day_window
from open_energy_planner.installation.location import SiteLocation

from .inventory import historical_batteries, inventory_request, retain_inventory
from .meter_timing import (
    TIMING_GAP,
    TIMING_ISSUE,
    admit_timing,
    boundary_key,
    charge_meters,
    read_timing,
    retain_timing,
)
from .model import (
    MAX_BATCH_INTERVALS,
    MISSING_MEASUREMENTS,
    SETTLEMENT_INTERVAL,
    PendingSettlement,
    parse_frame,
)

SETTLEMENT_RECORDER_DELAY = timedelta(minutes=10)
MAX_RECOVERY_DAYS_PER_READ = 4
MAX_EVALUATION_VERSIONS = 20
SHA256_HEX_LENGTH = 64
EVALUATION_HEAD = "head.json"

# Only fixed owned guidance is public. Other caught exceptions may contain stored or driver values.
PENDING_SETTLEMENT_MESSAGES = {
    "Historical effective tariffs are unavailable": "Measured financial savings require historical effective tariffs. The current tariff source provides prices for planning.",
    "Historical market identity is unresolved": "The historical electricity market or currency cannot be confirmed for some measurements. Those intervals are excluded from cash savings.",
    "Historical market identity changed": "Some measurements belong to a different historical electricity market or currency. Those intervals are excluded from cash savings.",
    "Without-battery comparison requires measured AC solar energy": "The solar source measures DC energy. A without-battery cash comparison requires measured AC solar energy at the household boundary.",
    TIMING_ISSUE: TIMING_GAP,
    "Published price coverage is missing": "Published electricity prices are missing for this measurement interval.",
}
SETTLEMENT_VALIDATION_MESSAGES = ("Contract coverage is missing",)
INVALID_SETTLEMENT_EVIDENCE = (
    "Retained settlement evidence is invalid. Check recorded meter data and published prices. "
    "Existing successful results are retained"
)


def settlement_issue(error):
    """Project safe evidence guidance without copying retained values or arbitrary exception text."""
    messages = (
        PENDING_SETTLEMENT_MESSAGES
        if isinstance(error, PendingSettlement)
        else SETTLEMENT_VALIDATION_MESSAGES
    )
    for message in messages:
        if len(error.args) == 1 and type(error.args[0]) is str and error.args[0] == message:
            return message
    if isinstance(error, PendingSettlement):
        return (
            "Settlement is waiting for complete validated evidence. "
            "Existing successful results are retained"
        )
    return INVALID_SETTLEMENT_EVIDENCE


def version(value):
    """Hash finite detached settlement inputs without connection or provider details."""
    return sha256(
        json.dumps(value, sort_keys=True, default=str, allow_nan=False).encode()
    ).hexdigest()


def _evaluation_name(revision, invalid_message):
    """Use the same archive identity rules for a selected revision and a page cursor."""
    if len(revision) != SHA256_HEX_LENGTH or any(
        digit not in "0123456789abcdef" for digit in revision
    ):
        raise ValueError(invalid_message)
    return f"evaluation-{revision}.json"


def quarter(instant):
    """Floor an aware instant to a settlement boundary in UTC."""
    instant = instant.astimezone(UTC)
    seconds = int(SETTLEMENT_INTERVAL.total_seconds())
    return datetime.fromtimestamp(int(instant.timestamp()) // seconds * seconds, UTC)


def _settlement_frames(pending, body, now):
    """Parse the reported frames and validate their bounds independently of meter roles."""
    if not isinstance(body, dict) or body.get("request_version") != pending["version"]:
        raise ValueError("Settlement request changed")
    sparse = "scanned_until" in body
    frames = (
        _parse_timing_receipt(body)
        if pending.get("battery_timing")
        else _parse_capture_frames(body, sparse=sparse)
    )
    start, end = (
        datetime.fromisoformat(pending["start"]),
        datetime.fromisoformat(pending["end"]),
    )
    scanned = datetime.fromisoformat(body["scanned_until"]) if sparse else frames[-1].end
    _validate_reported_coverage(frames, (start, end), scanned, now, sparse=sparse)
    return frames, start, scanned


def _parse_timing_receipt(body):
    """Keep auxiliary timing evidence separate from ordinary immutable frame receipts."""
    if set(body) != {
        "request_version",
        "frames",
        "imports",
        "exports",
        "scanned_until",
        "battery_timing",
    }:
        raise ValueError("Invalid battery timing response")
    if body["frames"] != []:
        raise ValueError("Invalid battery timing response")
    return ()


def _parse_capture_frames(body, *, sparse):
    """Require the exact bounded response shape and decode each measured frame."""
    keys = {"request_version", "frames", "imports", "exports"}
    if sparse:
        keys.add("scanned_until")
    if set(body) != keys:
        raise ValueError("Invalid settlement response")
    frames = body["frames"]
    if (
        not isinstance(frames, list)
        or not (0 if sparse else 1) <= len(frames) <= MAX_BATCH_INTERVALS
    ):
        raise ValueError("Invalid settlement batch")
    return tuple(parse_frame(row) for row in frames)


def _reported_frames_ordered(frames, *, sparse):
    """Allow gaps only for an acknowledged sparse scan. Neither mode permits overlaps."""
    if sparse:
        return all(previous.end <= current.start for previous, current in pairwise(frames))
    return all(previous.end == current.start for previous, current in pairwise(frames))


def _validate_reported_coverage(frames, bounds, scanned, now, *, sparse):
    """Enforce request bounds, frame order and UTC quarter alignment before archiving."""
    start, end = bounds
    _validate_scan_window(frames, bounds, scanned, now, sparse=sparse)
    if not _reported_frames_ordered(frames, sparse=sparse):
        raise ValueError("Settlement batch has gaps or overlaps")
    # Only request edges may split a quarter when physical configuration changes.
    if not _is_capture_boundary(scanned, end) or any(
        not _is_capture_boundary(frame.start, start) or not _is_capture_boundary(frame.end, end)
        for frame in frames
    ):
        raise ValueError("Settlement frame does not end on a requested quarter boundary")


def _validate_scan_window(frames, bounds, scanned, now, *, sparse):
    """Require reported frames to belong to the requested and completed scan window."""
    start, end = bounds
    message = "Settlement response outside requested coverage"
    if scanned.utcoffset() is None or not start < scanned <= min(end, now):
        raise ValueError(message)
    if any(frame.start < start or frame.end > scanned for frame in frames):
        raise ValueError(message)
    if not sparse and frames[0].start != start:
        raise ValueError(message)


def _is_capture_boundary(instant, request_edge):
    """Only an explicitly requested edge may fall between UTC quarters."""
    return instant == request_edge or instant == quarter(instant)


def _market_identity(original):
    """Return the same historical billing identity captured at a plan activation."""
    return (
        {key: original[key] for key in ("currency", "market_area") if key in original}
        if original
        else None
    )


def _grid_ids_match_direction(ids, terms, sign):
    """Require a list of distinct known meters for one direction."""
    if not isinstance(ids, list) or len(ids) != len(set(ids)):
        return False
    return all(terms.get(entity) == sign for entity in ids)


def _validate_grid_meter_roles(bindings, body, terms):
    """Validate disjoint directional meter roles against the captured Energy configuration."""
    for kind, sign in (("imports", 1), ("exports", -1)):
        ids = body[kind]
        if not _grid_ids_match_direction(ids, terms, sign) or (
            kind in bindings and set(ids) != set(bindings[kind])
        ):
            raise ValueError("Grid settlement meters do not match Energy configuration")
    if not body["imports"]:
        raise ValueError("Grid import measurement is required")


def _validate_meter_bindings(bindings, body, frames):
    """Require the submitted roles and channels to match the requested Energy configuration."""
    terms = {energy_term["entity_id"]: energy_term["sign"] for energy_term in bindings["terms"]}
    _validate_grid_meter_roles(bindings, body, terms)
    allowed = (
        set(terms)
        | {solar_flow["entity_id"] for solar_flow in bindings["solar"]}
        | {battery["energy_entity"] for battery in bindings["batteries"]}
    )
    batteries = {battery["device_id"] for battery in bindings["batteries"]}
    for frame in frames:
        if (
            set(frame.channels) != allowed
            or set(frame.meter_start) - allowed
            or not set(frame.battery_start) <= batteries
            or not set(frame.battery_end) <= batteries
        ):
            raise ValueError("Settlement channels do not match requested Energy bindings")


def capture_start(instant):
    """Start at the first complete quarter after publication, preserving an exactly aligned midnight."""
    boundary = quarter(instant)
    return boundary if instant == boundary else boundary + SETTLEMENT_INTERVAL


def _timing_boundaries(gaps, first, last):
    """Yield the left edges of recoverable quarters whose full pair fits the day."""
    for gap in gaps:
        if gap["reason"] != TIMING_GAP:
            continue
        boundary = max(first, capture_start(datetime.fromisoformat(gap["start"])))
        gap_end = datetime.fromisoformat(gap["end"])
        while boundary < gap_end and boundary + SETTLEMENT_INTERVAL <= last:
            yield boundary
            boundary += SETTLEMENT_INTERVAL


@dataclass(frozen=True)
class CaptureWindow:
    """Distinguish a normal meter capture from a repair of retained intervals."""

    start: datetime
    end: datetime
    timing_context: dict | None = None


@dataclass(frozen=True)
class SettlementRequest:
    """Group one captured settlement request without changing source ownership."""

    now: datetime
    settings: object
    solar: object
    demand: object
    location: object

    def identity(self):
        """Return the source fields that must stay frozen during an archive read."""
        return self.settings, self.solar, self.demand, self.location


class SavingsRuntime:
    """Keep measured-energy ingestion and immutable historical readers outside planning."""

    def __init__(self, store, documents, plans):
        """Borrow app-owned stores. A dedicated settlement lock serializes mutations."""
        self.store, self.documents, self.plans = store, documents, plans
        self.issue = None
        self.attention = False
        self.events = None
        self._request_bindings = None, None, None
        self._recovery_search = None, None

    def request(self, request):
        """Request at most one day after first publication. Wait for completed Recorder statistics."""
        now, settings, solar, demand, location = (
            request.now,
            request.settings,
            request.solar,
            request.demand,
            request.location,
        )
        if settings is None or solar is None or demand is None:
            return None
        window = self._capture_window(now, location)
        if window is None:
            return None
        start, end = window.start, window.end
        bindings = {
            "terms": [asdict(energy_term) for energy_term in demand.terms],
            "solar": [asdict(source) for source in solar.sources],
            "batteries": [asdict(battery) for battery in settings.batteries],
        }
        if window.timing_context is None:
            bindings, market_identity = self._capture_context(start, bindings)
            end = self._capture_end(start, end, bindings, market_identity)
        else:
            bindings = window.timing_context["bindings"]
            market_identity = window.timing_context.get("market_identity")
        request = {"start": start.isoformat(), "end": end.isoformat(), "bindings": bindings}
        if window.timing_context is not None:
            request["battery_timing"] = window.timing_context["battery_timing"]
        if market_identity:
            request["market_identity"] = market_identity
        request["version"] = version(request)
        return request

    def battery_inventory_request(self, arguments):
        """Offer one independent inventory day for the paired Recorder."""
        now, location = arguments.now, arguments.location
        first = self.store.first_activation()
        if first is None or location is None:
            return None
        request = inventory_request(
            self.documents,
            (datetime.fromisoformat(first), now),
            location.timezone,
            recorder_delay=SETTLEMENT_RECORDER_DELAY,
        )
        if request is not None:
            start, end = (datetime.fromisoformat(request[key]) for key in ("start", "end"))
            day = self.store.day(after=start, before=end, finalized=True) or {}
            request["battery_inventory"].update(
                historical_batteries(self.store, self.plans, (start, end), day)
            )
            request["version"] = version(request)
        return request

    def _capture_window(self, now, location):
        """Choose the next forward window, or a recoverable gap after catching up."""
        first = self.store.first_activation()
        if first is None:
            return None
        start = capture_start(datetime.fromisoformat(first))
        if self.documents.exists("capture.json"):
            start = datetime.fromisoformat(self.documents.read("capture.json")["end"])
        end = min(
            quarter(now - SETTLEMENT_RECORDER_DELAY),
            start + SETTLEMENT_INTERVAL * MAX_BATCH_INTERVALS,
        )
        if start >= end:
            return self._missing_capture(now, location)
        return CaptureWindow(start, end)

    def _capture_context(self, start, bindings):
        """Borrow the exact historical bindings and market from one cached plan context."""
        plan_id = self.store.context_plan(start)
        if not plan_id:
            return bindings, None
        cached_plan, historical_bindings, market_identity = self._request_bindings
        if cached_plan != plan_id:
            original = self.plans.get_context(plan_id)
            historical_bindings = original.get("comparison_bindings") if original else None
            market_identity = _market_identity(original)
            self._request_bindings = plan_id, historical_bindings, market_identity
        return historical_bindings or bindings, market_identity

    def _capture_end(self, start, end, bindings, market_identity):
        """Cut off a request before any change of physical bindings or billing market."""
        changed = self.store.next_configuration(start, end, bindings)
        if changed:
            end = datetime.fromisoformat(changed)
        # Unchanged meters do not imply unchanged market or currency during catch-up.
        for activation in self.store.activations(start, end):
            boundary = datetime.fromisoformat(activation["activated_at"])
            if boundary <= start or not activation["plan_id"]:
                continue
            original = self.plans.get_context(activation["plan_id"])
            identity = _market_identity(original)
            if identity != market_identity:
                end = boundary
                break
        return end

    def _missing_capture(self, now, location):
        """Rotate bounded recovery reads after acknowledged attempts, including empty replies.

        Daily reports own the recovery window and distinguish absent metering from
        accounting failures. Retained frames remain immutable. A retry fills only
        missing intervals and never moves the forward capture cursor backwards.
        The independent durable recovery cursor prevents a permanent first gap
        from starving later gaps. A read-only cache pages past days without gaps.
        It does not advance a selected attempt before its receipt commits.
        """
        if location is None:
            return None
        today = now.astimezone(ZoneInfo(location.timezone)).date()
        last, _ = day_window(today.isoformat(), location.timezone)
        initial = capture_start(datetime.fromisoformat(self.store.first_activation()))
        checkpoint, cursor = self._recovery_origin(initial)
        wrapped = False
        for _ in range(MAX_RECOVERY_DAYS_PER_READ):
            report = self._next_recovery_day(cursor, last, location.timezone)
            if report is None:
                if wrapped:
                    return None
                cursor, wrapped = initial, True
                report = self._next_recovery_day(initial, last, location.timezone)
                if report is None:
                    return None
            gap = self._recoverable_gap(report, cursor, quarter(now - SETTLEMENT_RECORDER_DELAY))
            if gap is not None:
                return gap
            cursor = datetime.fromisoformat(report["end"])
            self._recovery_search = checkpoint, cursor
        return None

    def _recovery_origin(self, initial):
        """Reuse a paged cursor only while the acknowledged receipt is unchanged."""
        checkpoint = (
            self.documents.read("recovery.json")["end"]
            if self.documents.exists("recovery.json")
            else initial.isoformat()
        )
        cached_checkpoint, cached_cursor = self._recovery_search
        cursor = (
            cached_cursor if cached_checkpoint == checkpoint else datetime.fromisoformat(checkpoint)
        )
        return checkpoint, cursor

    def _next_recovery_day(self, cursor, last, timezone):
        """Read the next unfinalized local-day report within the existing recovery window."""
        day = cursor.astimezone(ZoneInfo(timezone)).date()
        first, _ = day_window(day.isoformat(), timezone)
        return self.store.day(after=first, before=last, finalized=False)

    def _recoverable_gap(self, report, cursor, recorded_until):
        """Rotate both recovery kinds by time so an unfillable gap cannot starve the other."""
        for gap in report["scenarios"]["actual"]["missing"]:
            if gap["reason"] != MISSING_MEASUREMENTS:
                continue
            start = max(datetime.fromisoformat(gap["start"]), cursor)
            end = min(
                datetime.fromisoformat(gap["end"]),
                recorded_until,
                start + SETTLEMENT_INTERVAL * MAX_BATCH_INTERVALS,
            )
            missing = self._first_unretained_span(start, end)
            if missing is not None:
                timing = self._recoverable_timing(report, cursor, missing[0])
                return timing or CaptureWindow(*missing)
        return self._recoverable_timing(report, cursor, recorded_until)

    def _recoverable_timing(self, report, cursor, recorded_until):
        """Request one completed adjacent pair for a still-provisional comparison gap."""
        gaps = report["scenarios"].get("without_battery", {}).get("missing", ())
        if not any(gap["reason"] == TIMING_GAP for gap in gaps):
            return None
        evidence = read_timing(self.documents)
        earliest = max(cursor, datetime.fromisoformat(report["start"]))
        first = capture_start(earliest) + SETTLEMENT_INTERVAL
        last = min(recorded_until, datetime.fromisoformat(report["end"]))
        for boundary in _timing_boundaries(gaps, first, last):
            start, end = boundary - SETTLEMENT_INTERVAL, boundary + SETTLEMENT_INTERVAL
            context = self._timing_context(start, boundary, end)
            if context is None:
                continue
            captured = evidence.get(boundary_key(boundary), {})
            missing = {
                meter: power
                for meter, power in charge_meters(context["bindings"]).items()
                if meter not in captured
            }
            if missing:
                return CaptureWindow(
                    start, end, timing_context={**context, "battery_timing": missing}
                )
        return None

    def _timing_context(self, start, boundary, end):
        """Use exactly two intact recorded quarters and their original meter bindings."""
        rows = self.store.frames(start, end=end, limit=3)
        if len(rows) != 2 or rows[0]["context"] != rows[1]["context"]:
            return None
        context = rows[0]["context"]
        for row, (left, right) in zip(rows, ((start, boundary), (boundary, end)), strict=True):
            frame = parse_frame(row["frame"])
            if frame.start != left or frame.end != right or frame.quality != "recorded":
                return None
        return context

    def _first_unretained_span(self, start, end):
        """Skip retained frames, including across pages, without moving the recovery cursor."""
        while start < end:
            retained = self.store.frames(start, end=end)
            if not retained:
                return start, end
            for row in retained:
                frame = parse_frame(row["frame"])
                if frame.start > start:
                    return start, frame.start
                start = max(start, frame.end)
        return None

    def receive(
        self,
        pending: dict,
        body: object,
        now: datetime,
        location: SiteLocation | None,
    ) -> None:
        """Validate scanned coverage and measured intervals before atomically archiving them.

        Each frame spans at most SETTLEMENT_INTERVAL (a timedelta representing
        fifteen minutes). With scanned_until, absent intervals remain unmeasured
        while later frames advance capture. Legacy reports require a contiguous
        prefix. Only request edges may be off-grid after a configuration change.
        Interior boundaries align to UTC quarters. A scan may stop at a complete
        quarter before the requested end. Recovery fills absent evidence without
        rewinding the cursor or replacing retained frames. Frame documents kWh
        units, sign rules and reconstruction quality.

        Args:
            pending: App-owned versioned request with aware bounds and frozen
                Energy bindings. It is not supplied by the reporting client.
            body: Untrusted JSON response with request identity, frames and
                disjoint import/export meter identities.
            now: Aware current time. Future measurement intervals are rejected.
            location: Optional installation coordinates/timezone for later billing.

        Returns:
            None after committing the receipt. Ordinary receipts archive frames
            and update capture.json. Timing receipts retain matching witnesses and
            update recovery.json, preserving both the original frames and
            capture.json. The accounting worker confirms financial recovery.

        Raises:
            ValueError: Request identity, interval coverage, contiguity, quarter
                boundaries, meter roles, channels or finite energy values are
                invalid, or stored immutable evidence conflicts with this batch.
            TypeError: Timestamp fields have unsupported JSON types.

        All intake validation finishes before any write. Storage conflicts or
        other transaction failures leave no durable partial frames or pointer
        advance. The caller serializes ingestion with other settlement mutations.
        """
        if "battery_inventory" in pending:
            retain_inventory(self.documents, pending, body, now)
            return
        frames, start, scanned = _settlement_frames(pending, body, now)
        _validate_meter_bindings(pending["bindings"], body, frames)
        if pending.get("battery_timing"):
            self._receive_timing(pending, body, (start, scanned))
            return
        context = json.loads(
            json.dumps(
                {
                    "bindings": {
                        **pending["bindings"],
                        "imports": body["imports"],
                        "exports": body["exports"],
                    },
                    **(
                        {"market_identity": pending["market_identity"]}
                        if pending.get("market_identity")
                        else {}
                    ),
                    "location": asdict(location) if location else None,
                },
                default=lambda value_item: value_item.isoformat(),
            )
        )
        # Raw capture and pointer share the same database transaction.
        with self.documents.transaction():
            self.store.put_frames(frames, context, self.documents.pending.connection)
            previous = (
                datetime.fromisoformat(self.documents.read("capture.json")["end"])
                if self.documents.exists("capture.json")
                else start
            )
            self.documents.write("capture.json", {"end": max(previous, scanned).isoformat()})
            if start < previous:
                self.documents.write("recovery.json", {"end": scanned.isoformat()})

    def _receive_timing(self, pending, body, window):
        """Commit a comparison witness and recovery cursor independently of raw quarter frames."""
        start, scanned = window
        boundary = start + SETTLEMENT_INTERVAL
        if (
            start != quarter(start)
            or scanned != boundary + SETTLEMENT_INTERVAL
            or scanned != datetime.fromisoformat(pending["end"])
        ):
            raise ValueError("Invalid battery timing window")
        admitted = admit_timing(pending, body["battery_timing"], start, scanned)
        rows = self.store.frames(boundary, end=scanned, limit=1) if admitted else []
        frame = parse_frame(rows[0]["frame"]) if rows else None
        provisional = self.store.day(finalized=False) if frame is not None else None
        with self.documents.transaction():
            if provisional is not None and frame.start == boundary:
                retain_timing(
                    self.documents, frame, admitted, datetime.fromisoformat(provisional["start"])
                )
            self.documents.write("recovery.json", {"end": scanned.isoformat()})

    def overview(self, start, end, revision=None):
        """Filter stored nonoverlapping results. Never reset either scenario or run a historical optimizer."""
        head, (versions, next_revision) = self._select_evaluations(revision)
        revision_id, contract_version = (
            (head["revision"], head["contract_version"]) if head else (None, None)
        )
        rows = self.store.results(revision_id, start, end) if head else []
        summary, daily = self.store.summary(revision_id or "", start, end)
        totals = {
            scenario: {
                key: summary[f"{scenario}_{key}"]
                for key in (
                    "purchase",
                    "sale",
                    "bonus",
                    "grid_cash",
                    "wear",
                    "inventory_change",
                    "economic_cost",
                    "import_kwh",
                    "export_kwh",
                )
            }
            for scenario in ("actual", "reference")
        }
        expected = int((end - start) / SETTLEMENT_INTERVAL)
        return {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "revision": revision_id,
            "contract_version": contract_version,
            "issue": self.issue if not revision else None,
            "intervals": rows,
            "chart": daily,
            "details_truncated": len(rows) < summary["count"],
            "totals": totals,
            "savings": summary["savings"],
            "avoided_import_kwh": summary["avoided_import_kwh"],
            "coverage": {
                "evaluated": summary["duration_h"] / (SETTLEMENT_INTERVAL.total_seconds() / 3600),
                "expected": expected,
                "estimated": summary["estimated"],
            },
            "reference": "Simulated self-consumption without EMS",
            "versions": versions,
            "next_evaluation": next_revision,
            "corrected": bool(head and head.get("previous_revision")),
        }

    def _select_evaluations(self, revision):
        """Read an explicit selection and the latest evaluation page from one head."""
        name = (
            _evaluation_name(revision, "Invalid evaluation version")
            if revision
            else EVALUATION_HEAD
        )
        documents = self.documents.read_many((EVALUATION_HEAD, name))
        if revision and name not in documents:
            raise FileNotFoundError("Archived document is missing")
        return documents.get(name), self._evaluation_page(documents.get(EVALUATION_HEAD))

    def evaluation_versions(self, before=None):
        """Page immutable correction descriptors without exposing or loading interval payloads."""
        current = (
            self.documents.read(_evaluation_name(before, "Invalid evaluation cursor"))
            if before
            else self.documents.read_many((EVALUATION_HEAD,)).get(EVALUATION_HEAD)
        )
        return self._evaluation_page(current)

    def _evaluation_page(self, current):
        """Follow retained predecessors from the descriptor selected by the caller."""
        versions = []
        while current:
            versions.append(
                {key: current.get(key) for key in ("revision", "created_at", "contract_version")}
            )
            parent = current.get("previous_revision")
            if len(versions) == MAX_EVALUATION_VERSIONS:
                return versions, parent
            current = self.documents.read(f"evaluation-{parent}.json") if parent else None
        return versions, None
