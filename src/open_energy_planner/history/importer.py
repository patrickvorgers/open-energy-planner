"""Resume bounded energy-history transfers for the selected Recorder window."""

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from math import isfinite

from open_energy_planner.history.model import MAX_CUMULATIVE_ENERGY_KWH, MAX_HISTORY_HOURS
from open_energy_planner.history.storage import HistoryArchive, WorkingHistoryDocuments
from open_energy_planner.history.storage import history_version as version
from open_energy_planner.prices.model import aware

HISTORY_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
MAX_REQUEST_DAYS = 367
DISCOVERY_BASIS = "energy_history_range"
CHUNK_BASIS = "energy_history_chunk"
ALIGNMENT_POLICY = "nearest_utc_hour_64s"
MAX_ALIGNMENT_SECONDS = 64


@dataclass(frozen=True)
class EnergyEndpoint:
    """One cumulative Recorder sum endpoint. Physical state is retained only as source evidence."""

    start: datetime
    total_kwh: float


@dataclass(frozen=True)
class CumulativeHistory:
    """Energy-only ordered endpoints, without financial physical-meter baseline semantics."""

    entity_id: str
    hours: tuple[EnergyEndpoint, ...]


class HistoryContinuityError(ValueError):
    """Prevent a changed Recorder statistics identity from replacing the accepted source cohort."""


@dataclass(frozen=True)
class HistoryReport:
    """One validated availability envelope or bounded hourly transfer from Recorder."""

    basis: str
    entity_id: str
    statistics_identity: dict
    history: CumulativeHistory | None = None
    available_start: datetime | None = None
    raw_hours: tuple = ()
    excluded_starts: frozenset[datetime] = frozenset()


@dataclass(frozen=True)
class _ChunkScope:
    """Inputs that select one bounded annual history request."""

    entity: str
    state: dict
    target: datetime
    configuration_version: str
    floor: datetime | None


@dataclass(frozen=True)
class _ChunkWindow:
    """Selected bounded UTC range for one import year."""

    year: int
    start: datetime
    end: datetime


@dataclass(frozen=True)
class _DiscoveryScope:
    """Inputs that select one availability discovery request."""

    entity: str
    state: dict | None
    configuration_version: str
    now: datetime
    target: datetime


@dataclass(frozen=True)
class _IncomingReport:
    """Validated report and its original request context."""

    request: dict
    report: HistoryReport
    bounds: tuple
    now: datetime


def _validate_discovery_bounds(report, bounds):
    """Require an available start within the requested discovery range."""
    start, end = bounds
    if report.available_start is not None and not start <= report.available_start < end:
        raise ValueError("Energy availability outside requested range")


def _available_start_text(report):
    """Format a discovered availability start only when Recorder returned one."""
    return report.available_start.isoformat() if report.available_start else None


def _finite(value):
    """Keep finite numeric source evidence without treating booleans as energy or timestamps."""
    try:
        return type(value) in (int, float) and isfinite(value)
    except OverflowError:
        return False


def _canonical_endpoint(stamp, total):
    """Treat rounded Recorder times as whole hours only within the configured tolerance."""
    if stamp is None or total is None or abs(total) > MAX_CUMULATIVE_ENERGY_KWH:
        return None
    canonical = (stamp + 1800) // 3600 * 3600
    if abs(stamp - canonical) > MAX_ALIGNMENT_SECONDS:
        return None
    try:
        instant = datetime.fromtimestamp(canonical, UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return EnergyEndpoint(instant, total) if instant >= HISTORY_EPOCH else None


def _raw_hour(row):
    """Retain the three original finite Recorder values or mark unknown fields absent."""
    if not isinstance(row, (tuple, list)) or len(row) != 3:
        raise ValueError("Invalid energy history row")
    return tuple(value if _finite(value) else None for value in row)


def _normalized_hours(rows):
    """Recover bounded timestamp rounding and exclude ambiguous sums independently of meter state."""
    if not isinstance(rows, list) or len(rows) > MAX_HISTORY_HOURS:
        raise ValueError("Invalid energy history size")
    raw, hours, excluded = [], {}, set()
    for row in rows:
        original = _raw_hour(row)
        stamp, total, _meter = original
        raw.append(original)
        hour = _canonical_endpoint(stamp, total)
        if hour is None:
            continue
        if hour.start in hours and hours[hour.start] != hour:
            excluded.add(hour.start)
        hours[hour.start] = hour
    return (
        tuple(hours[instant] for instant in sorted(hours) if instant not in excluded),
        tuple(raw),
        frozenset(excluded),
    )


def _statistics_identity(value):
    """Bind cached rows to a Recorder metadata identity and its original energy unit."""
    if (
        not isinstance(value, dict)
        or set(value) != {"metadata_id", "source", "unit"}
        or type(value["metadata_id"]) is not int
        or value["metadata_id"] < 0
        or not isinstance(value["source"], str)
        or not 1 <= len(value["source"]) <= 128
        or value["unit"] not in ("Wh", "kWh", "MWh")
    ):
        raise ValueError("Invalid energy statistics identity")
    return dict(value)


def _parse_available_start(value):
    """Decode discovery boundaries without assigning a start when Recorder returned none."""
    match value:
        case None:
            return None
        case str():
            first = aware(datetime.fromisoformat(value))
        case _:
            raise ValueError("Invalid energy availability start")
    if first < HISTORY_EPOCH or first.minute or first.second or first.microsecond:
        raise ValueError("Invalid energy availability boundary")
    return first


def _report_basis(body, discovery_basis, chunk_basis):
    """Admit only the expected envelope and fields for the requested discovery or chunk."""
    if not isinstance(body, dict):
        raise TypeError("Invalid energy history report")
    common = {"request_version", "basis", "entity_id", "statistics_identity"}
    basis = body.get("basis")
    expected = common | ({"available_start"} if basis == discovery_basis else {"unit", "hours"})
    if basis not in (discovery_basis, chunk_basis) or set(body) != expected:
        raise ValueError("Invalid energy history fields")
    if (
        not isinstance(body["request_version"], str)
        or not isinstance(body["entity_id"], str)
        or not body["entity_id"].startswith("sensor.")
    ):
        raise ValueError("Invalid energy history source")
    return basis


def parse_report(body, *, discovery_basis=DISCOVERY_BASIS, chunk_basis=CHUNK_BASIS):
    """Parse energy-only availability or hourly responses without expanding shared wire limits."""
    basis = _report_basis(body, discovery_basis, chunk_basis)
    identity = _statistics_identity(body["statistics_identity"])
    if basis == discovery_basis:
        first = _parse_available_start(body["available_start"])
        return HistoryReport(basis, body["entity_id"], identity, available_start=first)
    if body["unit"] != "kWh":
        raise ValueError("Unsupported energy history unit")
    hours, raw, excluded = _normalized_hours(body["hours"])
    history = CumulativeHistory(body["entity_id"], hours) if hours else None
    return HistoryReport(
        basis, body["entity_id"], identity, history=history, raw_hours=raw, excluded_starts=excluded
    )


def _has_reference(value):
    """Recognize the expected shape of an immutable content reference."""
    return isinstance(value, str) and len(value) == 64


def _conflict_values(row):
    """Require a whole-hour numeric UTC key and a finite retained cumulative sum."""
    if not isinstance(row, list) or len(row) != 2:
        raise ValueError("Invalid energy history conflict")
    stamp, total = row
    if not (_finite(stamp) and stamp % 3600 == 0 and _finite(total)):
        raise ValueError("Invalid energy history conflict")
    if abs(total) > MAX_CUMULATIVE_ENERGY_KWH:
        raise ValueError("Invalid energy history conflict")
    return stamp


def _validate_conflict_endpoint(row):
    """Reject malformed or unrepresentable endpoints in retained disagreements."""
    stamp = _conflict_values(row)
    try:
        if datetime.fromtimestamp(stamp, UTC) < HISTORY_EPOCH:
            raise ValueError("Invalid energy history conflict")
    except (OverflowError, OSError):
        raise ValueError("Invalid energy history conflict") from None


class HistoryImport:
    """Keep immutable annual chunks and a resumable source-bound current import pointer.

    Annual Recorder transfers remain bounded. Live requests use the consumer's
    lookback window. Empty years cannot truncate later years. Changed source
    identity retains the original blocked cohort.
    """

    def __init__(
        self,
        store,
        *,
        discovery_basis=DISCOVERY_BASIS,
        chunk_basis=CHUNK_BASIS,
        live=False,
        lookback_days=None,
        protect_projection=False,
    ):
        """Use a transient working set and compact durable source bindings in HA mode."""
        self.binding_documents = store.documents if live else None
        self.store = HistoryArchive(WorkingHistoryDocuments()) if live else store
        self.lookback_days = lookback_days if live else None
        self.protect_projection = live and protect_projection
        self.projection_blocked = set()
        self.refreshed = {}
        self.discovery_basis = discovery_basis
        self.chunk_basis = chunk_basis
        self.states = {}
        self.issues = {}
        self.learning_starts = {}
        self._chunks = {}

    @contextmanager
    def transaction(self):
        """Commit source and accepted-cohort pointers together, retaining continuity faults on rejection."""
        states, issues, chunks = self.states.copy(), self.issues.copy(), self._chunks.copy()
        refreshed = self.refreshed.copy()
        projection_blocked = self.projection_blocked.copy()
        durable = (
            self.binding_documents.transaction()
            if self.binding_documents is not None
            else nullcontext()
        )
        continuity_error = None
        try:
            with self.store.transaction(), durable:
                try:
                    yield
                except HistoryContinuityError as error:
                    continuity_error = error
                if self.binding_documents is not None:
                    self.store.documents.retain_current()
        except BaseException:
            self.states, self.issues, self._chunks = states, issues, chunks
            self.refreshed = refreshed
            self.projection_blocked = projection_blocked
            raise
        if continuity_error is not None:
            raise continuity_error

    def configure(self, sources):
        """Bind mutable pointers to each explicitly chosen production regime.

        Clearing a date selects the original meter cohort again, including any
        original quarantine. Immutable chunks from earlier cohorts stay archived.
        """
        starts = {source.entity_id: source.learning_start for source in sources}
        retained = {
            entity for entity, start in starts.items() if self.learning_starts.get(entity) == start
        }
        self.retain_sources(retained)
        self.learning_starts = starts

    def retain_sources(self, entities, cohort_pointers=()):
        """Discard transient evidence for unselected sources and superseded regimes."""
        entities = set(entities)
        self.states = {entity: state for entity, state in self.states.items() if entity in entities}
        self.issues = {entity: issue for entity, issue in self.issues.items() if entity in entities}
        self.refreshed = {key: value for key, value in self.refreshed.items() if key[0] in entities}
        self.projection_blocked.intersection_update(entities)
        self._chunks = {key: value for key, value in self._chunks.items() if key[0] in entities}
        if self.binding_documents is not None:
            pointers = set(cohort_pointers)
            for entity in entities:
                key = self._cohort_key(entity)
                pointers.update(
                    (f"history-import-current-{key}.json", f"history-import-quarantine-{key}.json")
                )
            self.store.documents.retain_current(pointers)

    def _cohort_key(self, entity):
        """Keep default meter pointers stable and bind explicit dates to separate pointer families."""
        start = self.learning_starts.get(entity)
        return version({"entity_id": entity, "learning_start": start}) if start else version(entity)

    def _cohort_fields(self, entity):
        """Record an explicit regime boundary in durable pointer targets without changing defaults."""
        start = self.learning_starts.get(entity)
        return {"learning_start": start} if start else {}

    def _projection_pointer(self, entity):
        """Address the small negative-evidence marker for one live source."""
        return "history-projection-blocked-" + self._cohort_key(entity) + ".json"

    def set_projection_blocked(self, entity, blocked=True):
        """Retain a source rejection until a complete usable Recorder refresh replaces it."""
        if not self.protect_projection or blocked == (entity in self.projection_blocked):
            return
        pointer = self._projection_pointer(entity)
        if blocked:
            self.binding_documents.write(pointer, True)
            self.projection_blocked.add(entity)
        else:
            self.binding_documents.delete(pointer)
            self.projection_blocked.discard(entity)

    def _first_endpoint(self, entity):
        """Keep one cumulative endpoint before the first complete UTC hour in the selected regime."""
        start = self.learning_starts.get(entity)
        if start is None:
            return HISTORY_EPOCH
        boundary = datetime.fromisoformat(start)
        hour = boundary.replace(minute=0, second=0, microsecond=0)
        first_hour = hour + HOUR if boundary > hour else hour
        return max(HISTORY_EPOCH, first_hour - HOUR)

    def _quarantine(self, entity, kind, reference):
        """Persist a blocking pointer to original conflicting evidence before any cache can be reused."""
        fault = {
            "entity_id": entity,
            **self._cohort_fields(entity),
            "issue": "history_continuity_unavailable",
            "incoming_kind": kind,
            "incoming_reference": reference,
        }
        fault_reference = version(fault)
        with self.store.transaction():
            self.store.archive("history-import-fault", fault_reference, fault)
            self.store.documents.write(
                "history-import-quarantine-" + self._cohort_key(entity) + ".json", fault_reference
            )
            self.set_projection_blocked(entity)
        self.issues[entity] = "history_continuity_unavailable"

    def _restore_quarantine(self, entity):
        """Retain known source faults across restart without discarding their last accepted measurements."""
        pointer = "history-import-quarantine-" + self._cohort_key(entity) + ".json"
        if not self.store.documents.exists(pointer):
            return
        reference = self.store.documents.read(pointer)
        if reference is None:
            self.issues.pop(entity, None)
            return
        self.issues[entity] = self._quarantine_issue(entity, reference)

    def _quarantine_issue(self, entity, reference):
        """Verify the retained fault and the kind and reference of the rejected evidence."""
        if not _has_reference(reference):
            raise ValueError("Invalid energy history quarantine")
        fault = self.store.documents.read("history-import-fault-" + reference + ".json")
        self._validate_quarantine_binding(entity, reference, fault)
        if (
            fault["issue"] != "history_continuity_unavailable"
            or fault["incoming_kind"] not in ("history-import-chunk", "history-import-discovery")
            or not _has_reference(fault["incoming_reference"])
        ):
            raise ValueError("Invalid energy history quarantine")
        return fault["issue"]

    def _validate_quarantine_binding(self, entity, reference, fault):
        """Require the archived quarantine document to belong to the requested cohort."""
        if (
            not isinstance(fault, dict)
            or version(fault) != reference
            or set(fault)
            != {"entity_id", "issue", "incoming_kind", "incoming_reference"}
            | set(self._cohort_fields(entity))
            or fault["entity_id"] != entity
            or fault.get("learning_start") != self.learning_starts.get(entity)
        ):
            raise ValueError("Invalid energy history quarantine")

    def _load_state(self, entity, reference):
        """Read an exact immutable manifest and validate it before cache admission."""
        if not _has_reference(reference) or any(
            character not in "0123456789abcdef" for character in reference
        ):
            raise ValueError("Invalid energy history pointer")
        state = self.store.documents.read("history-import-" + reference + ".json")
        self._validate_state(entity, reference, state)
        return state

    def _state(self, entity, reference=None):
        """Read and cache the current source state, or validate a named immutable checkpoint."""
        current = reference is None
        if current and entity in self.states:
            return self.states[entity]
        pointer = "history-import-current-" + self._cohort_key(entity) + ".json"
        state = None
        if not current or self.store.documents.exists(pointer):
            if current:
                reference = self.store.documents.read(pointer)
            state = self._load_state(entity, reference)
        if current:
            self.states[entity] = state
        return state

    def _validate_state(self, entity, reference, state):
        """Verify immutable manifest identity, provenance, and retained coverage."""
        self._validate_manifest_identity(entity, reference, state)
        _statistics_identity(state["statistics_identity"])
        if "conflicts" in state and not isinstance(state["conflicts"], list):
            raise ValueError("Invalid energy history conflicts")
        self._validate_retained_conflicts(state.get("conflicts", []))
        aware(datetime.fromisoformat(state["discovered_at"]))
        if state["available_start"] is not None:
            first = aware(datetime.fromisoformat(state["available_start"]))
            if first < HISTORY_EPOCH:
                raise ValueError("Invalid energy history discovery")
        years = [chunk["year"] for chunk in state["chunks"]]
        if len(set(years)) != len(years) or any(
            type(year) is not int or year < 1970 for year in years
        ):
            raise ValueError("Invalid energy history years")

    def _validate_manifest_identity(self, entity, reference, state):
        """Require the immutable manifest to belong to the requested meter and cohort."""
        if (
            not isinstance(state, dict)
            or set(state) - {"conflicts"}
            != {
                "entity_id",
                "statistics_identity",
                "available_start",
                "discovered_at",
                "chunks",
            }
            | set(self._cohort_fields(entity))
            or state["entity_id"] != entity
            or state.get("learning_start") != self.learning_starts.get(entity)
            or version(state) != reference
            or not isinstance(state["chunks"], list)
        ):
            raise ValueError("Invalid energy history import")

    @staticmethod
    def _validate_retained_conflicts(conflicts):
        """Require unique UTC hour keys and representable cumulative sums in stored conflicts."""
        for row in conflicts:
            _validate_conflict_endpoint(row)
        if len({row[0] for row in conflicts}) != len(conflicts):
            raise ValueError("Duplicate energy history conflict")

    def checkpoint(self, entities):
        """Identify the accepted immutable source states for an atomic multi-meter cohort."""
        return {entity: version(self._state(entity)) for entity in entities}

    def restore_checkpoint(self, references):
        """Restore an accepted cohort independently of newer partially imported source pointers."""
        if not isinstance(references, dict):
            raise TypeError("Invalid energy history cohort")
        histories = {}
        for entity, reference in references.items():
            if not _has_reference(reference):
                raise ValueError("Invalid energy history cohort reference")
            state = self._state(entity, reference=reference)
            history = self._history(state)
            if history is not None:
                histories[entity] = history
        return histories

    @staticmethod
    def _validate_cached_chunk_archive(body, descriptor):
        """Require the exact archived shape, alignment and content addressed by the descriptor."""
        if (
            not isinstance(body, dict)
            or set(body) - {"alignment"}
            != {"entity_id", "statistics_identity", "year", "start", "end", "hours"}
            or body.get("alignment", ALIGNMENT_POLICY) != ALIGNMENT_POLICY
            or version(body) != descriptor["reference"]
        ):
            raise ValueError("Invalid cached energy history chunk")

    @staticmethod
    def _cached_chunk_range(body, state, descriptor):
        """Check immutable evidence, then bind its meter and UTC range to the active manifest."""
        HistoryImport._validate_cached_chunk_archive(body, descriptor)
        if (
            body["entity_id"] != state["entity_id"]
            or body["statistics_identity"] != state["statistics_identity"]
            or any(body[field] != descriptor[field] for field in ("year", "start", "end"))
        ):
            raise ValueError("Invalid cached energy history chunk")
        start, end = (aware(datetime.fromisoformat(body[field])) for field in ("start", "end"))
        if not timedelta(0) < end - start <= timedelta(days=MAX_REQUEST_DAYS):
            raise ValueError("Invalid cached energy history range")
        return start, end

    def _chunk(self, state, descriptor):
        """Verify a bounded immutable chunk before admitting any cached measurement."""
        key = state["entity_id"], descriptor["year"]
        binding = (
            descriptor["reference"],
            descriptor["start"],
            descriptor["end"],
            version(state["statistics_identity"]),
            state.get("learning_start"),
        )
        cached = self._chunks.get(key)
        if cached is not None and cached[0] == binding:
            return cached[1]
        body = self.store.documents.read(
            "history-import-chunk-" + descriptor["reference"] + ".json"
        )
        start, end = self._cached_chunk_range(body, state, descriptor)
        report = parse_report(
            {
                "request_version": "cached",
                "basis": self.chunk_basis,
                "entity_id": body["entity_id"],
                "statistics_identity": body["statistics_identity"],
                "unit": "kWh",
                "hours": body["hours"],
            },
            discovery_basis=self.discovery_basis,
            chunk_basis=self.chunk_basis,
        )
        hours = (
            tuple(hour for hour in report.history.hours if start <= hour.start < end)
            if report.history
            else ()
        )
        admitted = replace(
            report,
            history=CumulativeHistory(state["entity_id"], hours) if hours else None,
            excluded_starts=frozenset(
                instant for instant in report.excluded_starts if start <= instant < end
            ),
        )
        self._chunks[key] = binding, admitted
        return admitted

    def _history(self, state):
        """Merge matching overlapping endpoints while preserving every absent hour as a gap."""
        rows = {}
        excluded = {datetime.fromtimestamp(row[0], UTC) for row in state.get("conflicts", [])}
        for descriptor in state["chunks"]:
            report = self._chunk(state, descriptor)
            excluded.update(report.excluded_starts)
            for hour in report.history.hours if report.history else ():
                if hour.start in rows and rows[hour.start] != hour:
                    excluded.add(hour.start)
                rows[hour.start] = hour
        hours = tuple(rows[key] for key in sorted(rows) if key not in excluded)
        return CumulativeHistory(state["entity_id"], hours) if hours else None

    def restore(self, entities):
        """Restore complete accepted chunks for selected meter identities and isolate cache faults."""
        entities = tuple(entities)
        self._chunks = {key: value for key, value in self._chunks.items() if key[0] not in entities}
        histories = {}
        for entity in entities:
            try:
                if self.protect_projection and self.binding_documents.exists(
                    self._projection_pointer(entity)
                ):
                    self.projection_blocked.add(entity)
                state = self._state(entity)
                history = self._history(state) if state else None
                if history:
                    histories[entity] = history
                self._restore_quarantine(entity)
            except (OSError, ValueError, TypeError, KeyError):
                self.issues[entity] = "history_cache_unreadable"
        return histories

    def initial_source_complete(self, entity, request):
        """Distinguish accepted discovery and drained imports from missing or failed evidence."""
        return (
            self.states.get(entity) is not None and entity not in self.issues and request() is None
        )

    def status(self, entities, histories):
        """Explain discovered monthly coverage and accepted annual chunks without exposing row payloads."""
        result = {}
        for entity in entities:
            state = self.states.get(entity)
            chunks = state["chunks"] if state else []
            result[entity] = {
                "available_from_month": state["available_start"] if state else None,
                "loaded_years": [chunk["year"] for chunk in chunks],
                "loaded_through": max((chunk["end"] for chunk in chunks), default=None),
                "hours": len(histories[entity].hours) if entity in histories else 0,
                "issue": self.issues.get(entity),
            }
        return result

    def request(self, entity, configuration_version, now, *, lookback_days=None):
        """Discover available months, then request only the annual ranges in scope."""
        if self.issues.get(entity) == "history_cache_unreadable":
            return None
        now = aware(now).astimezone(UTC)
        target = now.replace(hour=0, minute=0, second=0, microsecond=0) - HOUR
        state = self._state(entity)
        if self._needs_discovery(state, now):
            return self._discovery_request(
                _DiscoveryScope(entity, state, configuration_version, now, target)
            )
        days = self.lookback_days if lookback_days is None else lookback_days
        floor = target - timedelta(days=days) if days is not None else None
        return self._chunk_request(_ChunkScope(entity, state, target, configuration_version, floor))

    def _needs_discovery(self, state, now):
        """Select discovery for missing coverage or a live source without today's discovery."""
        if state is None or state["available_start"] is None:
            return True
        return self.binding_documents is not None and not self._discovered_today(state, now)

    @staticmethod
    def _discovered_today(state, now):
        """Check whether the retained discovery metadata records the current UTC day."""
        return (
            state is not None
            and datetime.fromisoformat(state["discovered_at"]).date() == now.date()
        )

    def _discovery_request(self, scope):
        """Build an availability discovery request, or skip a repeat on the same UTC day."""
        if self._discovered_today(scope.state, scope.now):
            return None
        body = {
            "basis": self.discovery_basis,
            "entity_id": scope.entity,
            "start": HISTORY_EPOCH.isoformat(),
            "end": scope.target.isoformat(),
            "configuration_version": scope.configuration_version,
        }
        return {**body, "version": version(body)}

    def _chunk_request(self, scope):
        """Request the first incomplete yearly range using the current source boundaries."""
        first = datetime.fromisoformat(scope.state["available_start"])
        first_endpoint = self._first_endpoint(scope.entity)
        if self.learning_starts.get(scope.entity):
            first = max(first, first_endpoint + HOUR)
        if scope.floor is not None:
            first = max(first, scope.floor + HOUR)
        if self.binding_documents is not None:
            first_endpoint = max(first_endpoint, first - HOUR)
        completed = {chunk["year"]: chunk for chunk in scope.state["chunks"]}
        for year in range(first.year, scope.target.year + 1):
            start, end = self._chunk_range(scope, year, first_endpoint)
            if end <= start:
                continue
            window = _ChunkWindow(year, start, end)
            if self._chunk_current(scope, completed, window):
                continue
            return self._chunk_body(scope, window, first_endpoint)
        return None

    def _chunk_range(self, scope, year, first_endpoint):
        """Return the bounded UTC range for one import year up to the target."""
        start = max(first_endpoint, datetime(year, 1, 1, tzinfo=UTC) - HOUR)
        end = min(datetime(year + 1, 1, 1, tzinfo=UTC), scope.target)
        return start, end

    def _chunk_current(self, scope, completed, window):
        """Check whether an accepted chunk and live refresh already cover this range."""
        chunk = completed.get(window.year)
        if (
            chunk is None
            or chunk["start"] != window.start.isoformat()
            or chunk["end"] != window.end.isoformat()
        ):
            return False
        if self.binding_documents is None:
            return True
        return self.refreshed.get((scope.entity, window.year)) == scope.target

    def _chunk_body(self, scope, window, first_endpoint):
        """Build the signed request fields for one bounded annual transfer."""
        body = {
            "basis": self.chunk_basis,
            "entity_id": scope.entity,
            "start": window.start.isoformat(),
            "end": window.end.isoformat(),
            "import_year": window.year,
            "configuration_version": scope.configuration_version,
        }
        if self.binding_documents is not None:
            body["refresh_through"] = scope.target.isoformat()
            body["window_start"] = first_endpoint.isoformat()
        return {**body, "version": version(body)}

    def receive(self, request, report, now):
        """Bind an incoming report to its request and activate validated replacement history."""
        entity = request["entity_id"]
        report = self._normalize_report(request, report)
        bounds = self._request_bounds(request)
        state = self._state(entity)
        proposed = self._admit_report(state, _IncomingReport(request, report, bounds, now))
        if window_start := request.get("window_start"):
            proposed = self._retain_window(proposed, window_start)
        history = self._activate(entity, proposed)
        self._record_refresh(request)
        self._refresh_projection_block(entity, request, now, history)
        return history

    @staticmethod
    def _normalize_report(request, report):
        """Require a matching report and normalize its statistics identity before admission."""
        if (
            not isinstance(report, HistoryReport)
            or report.entity_id != request["entity_id"]
            or report.basis != request["basis"]
        ):
            raise ValueError("Energy history source/range mismatch")
        return replace(report, statistics_identity=_statistics_identity(report.statistics_identity))

    @staticmethod
    def _request_bounds(request):
        """Decode the timezone-aware start and end bounds of one submitted request."""
        return tuple(aware(datetime.fromisoformat(request[field])) for field in ("start", "end"))

    def _admit_report(self, state, incoming):
        """Dispatch a matching report to its discovery or annual chunk admission path."""
        if incoming.request["basis"] == self.discovery_basis:
            return self._admit_discovery(state, incoming)
        return self._admit_chunk(state, incoming)

    def _record_refresh(self, request):
        """Remember which target a live annual refresh completed."""
        if "refresh_through" in request:
            self.refreshed[request["entity_id"], request["import_year"]] = datetime.fromisoformat(
                request["refresh_through"]
            )

    def _refresh_projection_block(self, entity, request, now, history):
        """Block projection until a complete usable refresh replaces a rejected live source."""
        if not self.protect_projection:
            return
        if self.request(entity, request["configuration_version"], now) is None:
            self.set_projection_blocked(entity, history is None)

    def _retain_window(self, state, start):
        """Drop obsolete chunks and their decoded cache after the first bounded response."""
        entity = state["entity_id"]
        first_year = (datetime.fromisoformat(start) + HOUR).year
        chunks = [chunk for chunk in state["chunks"] if chunk["year"] >= first_year]
        years = {chunk["year"] for chunk in chunks}
        self._chunks = {
            key: value for key, value in self._chunks.items() if key[0] != entity or key[1] in years
        }
        self.refreshed = {
            key: value
            for key, value in self.refreshed.items()
            if key[0] != entity or key[1] in years
        }
        return {**state, "chunks": chunks}

    def available_from(self, entity):
        """Return discovery metadata bounded to the configured meter regime."""
        state = self.states.get(entity)
        if state and state["available_start"]:
            return max(
                datetime.fromisoformat(state["available_start"]), self._first_endpoint(entity)
            )
        return None

    def release_before(self, history, floor, cohort_pointer=None):
        """Trim a fitted history and let its older transient checkpoints expire."""
        if history.hours[0].start >= floor:
            return history
        if cohort_pointer is not None:
            self.store.documents.delete(cohort_pointer)
        self.discard_hours(history.entity_id)
        return replace(history, hours=tuple(hour for hour in history.hours if hour.start >= floor))

    def discard_hours(self, entity):
        """Release one transient fitting window while keeping discovery and identity."""
        if (state := self.states.get(entity)) is None:
            return
        with self.transaction():
            self.store.documents.delete(
                "history-import-current-" + self._cohort_key(entity) + ".json"
            )
            self.states[entity] = {**state, "chunks": []}
            self._chunks = {key: value for key, value in self._chunks.items() if key[0] != entity}
            self.refreshed = {
                key: value for key, value in self.refreshed.items() if key[0] != entity
            }

    def _source_binding(self, entity):
        """Load only meter identity from a legacy manifest when adopting the new runtime."""
        documents = self.binding_documents
        key = self._cohort_key(entity)
        pointer = f"history-source-binding-{key}.json"
        if documents.exists(pointer):
            return pointer, _statistics_identity(documents.read(pointer))
        legacy = f"history-import-current-{key}.json"
        if documents.exists(legacy):
            reference = documents.read(legacy)
            state = documents.read(f"history-import-{reference}.json")
            self._validate_state(entity, reference, state)
            return pointer, _statistics_identity(state["statistics_identity"])
        return pointer, None

    def _archive_incoming(self, kind, body, state):
        """Keep original Recorder evidence before quarantining a changed statistics identity."""
        reference = version(body)
        self.store.archive(kind, reference, body)
        entity, incoming = body["entity_id"], body["statistics_identity"]
        accepted = state["statistics_identity"] if state else None
        if self.binding_documents is not None and accepted is None:
            pointer, accepted = self._source_binding(entity)
            if accepted in (None, incoming) and not self.binding_documents.exists(pointer):
                self.binding_documents.write(pointer, incoming)
        if accepted is not None and incoming != accepted:
            self._quarantine(entity, kind, reference)
            raise HistoryContinuityError("Energy statistics identity changed")
        return reference

    def _admit_discovery(self, state, incoming):
        """Record discovered availability while retaining accepted chunks and earlier coverage."""
        report = incoming.report
        _validate_discovery_bounds(report, incoming.bounds)
        entity = report.entity_id
        captured_at = aware(incoming.now).isoformat()
        discovery = {
            "entity_id": entity,
            **self._cohort_fields(entity),
            "statistics_identity": report.statistics_identity,
            "available_start": _available_start_text(report),
            "captured_at": captured_at,
        }
        self._archive_incoming("history-import-discovery", discovery, state)
        available = self._retained_available_start(state, discovery["available_start"])
        proposed = self._proposed_discovery(state, discovery, available)
        if self.binding_documents is not None and available is None:
            return self._retain_window(proposed, HISTORY_EPOCH.isoformat())
        return proposed

    def _proposed_discovery(self, state, discovery, available):
        """Build the accepted discovery state while retaining still-valid chunks."""
        entity = discovery["entity_id"]
        chunks = list(state["chunks"]) if state and available else []
        conflicts = state.get("conflicts", []) if state else []
        return {
            "entity_id": entity,
            **self._cohort_fields(entity),
            "statistics_identity": discovery["statistics_identity"],
            "available_start": available,
            "discovered_at": discovery["captured_at"],
            "chunks": chunks,
            "conflicts": conflicts,
        }

    def _retained_available_start(self, state, available):
        """Keep the earliest recorded availability when the source is not live."""
        if self.binding_documents is None and state and state["available_start"]:
            available = min(filter(None, (state["available_start"], available)))
        return available

    def _admit_chunk(self, state, incoming):
        """Archive one bounded annual batch and prepare its replacement manifest."""
        if state is None:
            raise ValueError("Energy history source/range mismatch")
        request, report, bounds = incoming.request, incoming.report, incoming.bounds
        year = request["import_year"]
        body = {
            "entity_id": report.entity_id,
            "statistics_identity": report.statistics_identity,
            "year": year,
            "start": request["start"],
            "end": request["end"],
            "hours": [list(row) for row in report.raw_hours],
            "alignment": ALIGNMENT_POLICY,
        }
        reference = self._archive_incoming("history-import-chunk", body, state)
        conflicts = (
            self._chunk_conflicts(state, report.history, year, bounds)
            if self.binding_documents is None
            else {}
        )
        descriptor = {field: body[field] for field in ("year", "start", "end")}
        descriptor["reference"] = reference
        return {
            **state,
            "conflicts": [[stamp, total] for stamp, total in sorted(conflicts.items())],
            "chunks": sorted(
                [chunk for chunk in state["chunks"] if chunk["year"] != year] + [descriptor],
                key=lambda chunk: chunk["year"],
            ),
        }

    def _chunk_conflicts(self, state, history, year, bounds):
        """Track changed sums until the original value returns in the same covered range."""
        start, end = bounds
        previous = next((chunk for chunk in state["chunks"] if chunk["year"] == year), None)
        fresh = (
            {hour.start.timestamp(): hour.total_kwh for hour in history.hours} if history else {}
        )
        conflicts = dict(state.get("conflicts", []))
        if previous:
            old = self._chunk(state, previous).history
            for hour in old.hours if old else ():
                stamp = hour.start.timestamp()
                if start <= hour.start < end and fresh.get(stamp) != hour.total_kwh:
                    conflicts.setdefault(stamp, hour.total_kwh)
        return self._unresolved_chunk_conflicts(conflicts, fresh, bounds)

    @staticmethod
    def _unresolved_chunk_conflicts(conflicts, fresh, bounds):
        """Clear a conflict only when its original sum returns in the refreshed range."""
        start, end = bounds
        return {
            stamp: total
            for stamp, total in conflicts.items()
            if not start.timestamp() <= stamp < end.timestamp() or fresh.get(stamp) != total
        }

    def _activate(self, entity, proposed):
        """Validate the aggregate and durably publish its pointer before updating in-memory state."""
        history = self._history(proposed)
        reference = version(proposed)
        with self.store.transaction():
            self.store.archive("history-import", reference, proposed)
            self.store.documents.write(
                "history-import-current-" + self._cohort_key(entity) + ".json", reference
            )
            if self.issues.get(entity) == "history_continuity_unavailable":
                self.store.documents.write(
                    "history-import-quarantine-" + self._cohort_key(entity) + ".json", None
                )
        self.issues.pop(entity, None)
        self.states[entity] = proposed
        return history
