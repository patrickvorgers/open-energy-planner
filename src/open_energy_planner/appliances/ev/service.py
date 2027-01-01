"""Durable EV intent and fresh identified charging sessions. No HA client or physical control."""

from collections import Counter
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo

from open_energy_planner.appliances.cycles.model import instant
from open_energy_planner.appliances.ev.configuration import configuration
from open_energy_planner.appliances.ev.model import (
    AC_EFFICIENCY_DEFAULTS,
    EV_ENERGY_TOLERANCE_KWH,
    EV_LOSS_PROFILE_VERSION,
    MAX_EFFICIENCY_STAGES,
    VEHICLE_LOSS_PROFILE_VERSION,
    EVWork,
    charging_profile,
    refine,
)
from open_energy_planner.appliances.ev.notifications import (
    EV_FORECAST_UNAVAILABLE,
    EV_METER_MISSING,
    EXECUTION_DEVIATION_ADVICE,
    NO_CHARGING_ADVICE,
    forecast_boundary_issue,
)
from open_energy_planner.appliances.ev.observations import (
    CLOCK_SKEW_SECONDS,
    EV_STARTUP_GRACE_SECONDS,
    REPORT_MAX_AGE_SECONDS,
    observation_configuration_version,
    validate_observation_report,
)
from open_energy_planner.appliances.ev.recognition import recognition_evidence, recognize
from open_energy_planner.appliances.ev.requests import (
    REQUEST_HISTORY_PAGE_SIZE,
    RequestPlanningStatus,
    active_request,
    advance_requests,
    cancel_request,
    departure,
    planning_request_states,
    request_document,
    save_request,
)
from open_energy_planner.appliances.ev.telemetry import (
    TELEMETRY_KEY,
    configure_telemetry,
    empty_telemetry,
    linked_vehicle,
    update_telemetry,
    vehicle_estimates,
)
from open_energy_planner.core.electrical import THREE_PHASE_COUNT
from open_energy_planner.demand.calculation.model import digest
from open_energy_planner.home_assistant.names import source_names, vehicle_source_names
from open_energy_planner.optimization.adapters.process.worker import DEFAULT_WORKER_TIMEOUT_SECONDS

STATE_KEY = "ev-state.json"
REQUEST_CURRENT_PREFIX = "ev-request-current-"
REQUEST_VERSION_PREFIX = "ev-request-version-"
HA_HANDOVER_SECONDS = 5
EV_DISPATCH_LEAD_SECONDS = DEFAULT_WORKER_TIMEOUT_SECONDS + HA_HANDOVER_SECONDS
EV_POWER_DEVIATION_W = 500
MIN_VARIABLE_CONTINUATION_POWER_W = 500
EV_POWER_DEVIATION_SECONDS = 60


@dataclass(frozen=True)
class PointPlanEvidence:
    """Hold point-indexed work, schedules and actual deviations from the same projection."""

    works: dict
    schedules: dict
    deviations: dict


@dataclass(frozen=True)
class _DispatchTiming:
    """Clock bounds that determine when an EV charging session may start."""

    now: datetime
    earliest_dispatch: datetime
    current_plan: dict | None = None

    def available_from(self, control, actual, limits):
        """Apply the new-start lead unless current metering proves the session is charging."""
        power = actual.get("power_w")
        if power is None or power <= 0:
            return self.earliest_dispatch
        _, maximum = limits
        if control == "on_off" and abs(power - maximum) < EV_POWER_DEVIATION_W:
            return self.now
        if control == "variable" and self._variable_charging(actual, limits):
            return self.now
        return self.earliest_dispatch

    def _variable_charging(self, actual, limits):
        """Accept unchanged metering from the current connection within the physical range."""
        reported = actual.get("power_reported_at")
        minimum, maximum = limits
        return bool(
            reported
            and instant(reported) <= self.now + timedelta(seconds=CLOCK_SKEW_SECONDS)
            and max(minimum, MIN_VARIABLE_CONTINUATION_POWER_W) <= actual["power_w"] <= maximum
        )


def _reported_startup(actual, vehicle_id, now):
    """Keep the original request time only for the currently assigned physical session."""
    startup = actual.get("startup")
    if startup is None or startup["vehicle_id"] != vehicle_id:
        return None
    started = instant(startup["started_at"])
    until = started + timedelta(seconds=EV_STARTUP_GRACE_SECONDS)
    return until if started <= now < until else None


def _scheduled_startup(plan, point_id, session, now):
    """Cover a valid planned start that precedes the reporting of its local request."""
    if not plan or now >= instant(plan["valid_until"]):
        return None
    started = _contiguous_request_start(plan["steps"], point_id, session, now)
    if not started:
        return None
    work = next(
        (row for row in plan.get("ev_context", {}).get("work", []) if row["point_id"] == point_id),
        {},
    )
    continuation = work.get("continuation_until")
    if continuation and started < instant(continuation):
        # The opening grant may carry an earlier start. A later ordinary run owns its own clock.
        until = _archived_startup_until(plan, point_id, session)
    else:
        until = started + timedelta(seconds=EV_STARTUP_GRACE_SECONDS)
    return until if until and now < until else None


def _archived_startup_until(plan, point_id, session):
    """Reuse the original startup deadline carried in the prior immutable EV work."""
    problem = plan.get("input_snapshot", {}).get("problem", {})
    for row in problem.get("ev_work", ()):
        if (row["point_id"], row["session_id"], row["vehicle_id"]) == (point_id, *session):
            delay = row.get("startup_delay_s", 0)
            return instant(row["ready_at"]) + timedelta(seconds=delay) if delay else None
    return None


def _contiguous_request_start(steps, point_id, session, now):
    """Find the start of the active positive command, across adjacent command segments."""
    started = None
    for step in steps:
        left, right = instant(step["start"]), instant(step["end"])
        if left > now:
            break
        command = step["devices"].get(point_id, {})
        command_session = command.get("session_id"), command.get("vehicle_id")
        if command_session != session or (command.get("power_w") or 0) <= 0:
            started = None
            continue
        started = started or left
        if now < right:
            return started
    return None


def _unconfirmed_startup_power(actual, command, now):
    """Bound the explainable decrease in grid draw to the unsettled EV setpoint."""
    power = command.get("power_w") or 0
    if (
        power <= 0
        or actual.get("session_id") != command.get("session_id")
        or not _reported_startup(actual, command.get("vehicle_id"), now)
    ):
        return 0
    return max(0, power - (actual.get("power_w") or 0))


def _new_deviation(previous, signature, power, captured_at):
    """Restart deviation timing after changed evidence or a reporting gap."""
    return (
        previous is None
        or previous["signature"] != signature
        or abs(power - previous["power_w"]) >= EV_POWER_DEVIATION_W
        or (captured_at - previous["last_seen"]).total_seconds() >= REPORT_MAX_AGE_SECONDS
    )


def _execution_advice(deviation):
    """Explain a sustained charging mismatch using only the admitted evidence."""
    if deviation is None:
        return None
    if deviation["signature"][1] > 0 and deviation["power_w"] == 0:
        return NO_CHARGING_ADVICE
    return EXECUTION_DEVIATION_ADVICE


class EVService:
    """Retain intent and labelled SoC estimates while requiring fresh physical connection evidence."""

    def __init__(self, documents, consumers, appliances, *, connection=None):
        """Restore intent without promoting retained SoC or old vehicle assignments to live facts."""
        self.documents, self.consumers, self.appliances = documents, consumers, appliances
        self.connection = connection
        persisted = documents.read(STATE_KEY) if documents.exists(STATE_KEY) else None
        self.archive_revision = digest(persisted) if persisted else None
        self.state = {
            "vehicles": [],
            "points": [],
            "assignments": {},
            "requests": {},
            "active_requests": {},
        }
        if persisted:
            self.state.update({key: persisted[key] for key in self.state if key in persisted})
        self.state["requests"].update(
            {record["id"]: record for record in documents.iter_prefix(REQUEST_CURRENT_PREFIX)}
        )
        self.report = None
        self.telemetry = (
            documents.read(TELEMETRY_KEY) if documents.exists(TELEMETRY_KEY) else empty_telemetry()
        )
        self.issue = None
        self.power_deviations = {}
        self._submitted_sessions = {}

    def commit(self, state, selected=None, telemetry=None):
        """Commit intent and current telemetry atomically without archiving every sensor refresh."""
        if state == self.state:
            self._commit_unchanged_state(selected, telemetry)
            return
        snapshot, changed = self._configuration_archive(state)
        revision = digest(snapshot)
        transaction = (
            self.documents.transaction()
            if selected is None
            else self.consumers.saving_selection(
                tuple(selected), self.consumers.version, self.documents
            )
        )
        with transaction:
            self._write_request_versions(changed, snapshot["request_changes"])
            self.documents.write("ev-state-" + revision + ".json", snapshot)
            self.documents.write(STATE_KEY, snapshot)
            if telemetry is not None and telemetry != self.telemetry:
                self.documents.write(TELEMETRY_KEY, telemetry)
        self.state = state
        self.archive_revision = revision
        if telemetry is not None:
            self.telemetry = telemetry

    def _commit_unchanged_state(self, selected, telemetry):
        """Keep existing intent history when only selection or observed telemetry changes."""
        with self.documents.transaction():
            if selected is not None and tuple(selected) != self.consumers.selected:
                self.consumers.save(tuple(selected), self.consumers.version)
            if telemetry is not None and telemetry != self.telemetry:
                self.documents.write(TELEMETRY_KEY, telemetry)
        if telemetry is not None:
            self.telemetry = telemetry

    def _configuration_archive(self, state):
        """Build the immutable revision with active requests and pointers to changed requests."""
        changed = {
            request_id: record
            for request_id, record in state["requests"].items()
            if record != self.state["requests"].get(request_id)
        }
        snapshot = {
            **{key: state[key] for key in ("vehicles", "points", "assignments", "active_requests")},
            "requests": {
                request_id: state["requests"][request_id]
                for request_id in state["active_requests"].values()
            },
            "request_changes": {
                request_id: digest(record) for request_id, record in changed.items()
            },
            "previous_revision": self.archive_revision,
        }
        return snapshot, changed

    def _write_request_versions(self, changed, versions):
        """Persist the original request evidence and its latest pointer in the same transaction."""
        for request_id, record in changed.items():
            self.documents.write(
                REQUEST_VERSION_PREFIX + versions[request_id] + ".json",
                record,
            )
            self.documents.write(REQUEST_CURRENT_PREFIX + request_id + ".json", record)

    @property
    def revision(self):
        """Separate hard intent/connection changes from ordinary new SoC reports."""
        connections = [
            {key: row[key] for key in ("id", "session_id", "connected")}
            for row in (self.report or {}).get("points", [])
        ]
        current = {key: self.state[key] for key in ("vehicles", "points")}
        current["assignments"] = {
            point_id: {key: assigned[key] for key in ("vehicle_id", "session_id")}
            for point_id, assigned in self.state["assignments"].items()
        }
        current["requests"] = {
            vehicle_id: self.state["requests"][request_id]
            for vehicle_id, request_id in self.state["active_requests"].items()
        }
        return digest([current, connections])

    def configure(self, body, catalogue, now=None):
        """Reuse Energy ownership and automatically request each charger's component forecast."""
        checked, selected = configuration(
            body, catalogue, self.consumers, self.appliances, self.state["points"]
        )
        state = {**deepcopy(self.state), **checked, "assignments": {}}
        vehicle_ids = {car["id"] for car in checked["vehicles"]}
        for vehicle_id, request_id in tuple(state["active_requests"].items()):
            if vehicle_id not in vehicle_ids:
                state = cancel_request(
                    state,
                    request_id,
                    digest(state["requests"][request_id]),
                    now or datetime.now(UTC),
                )
        if (
            not self.state["points"]
            and not checked["points"]
            and selected == self.consumers.selected
        ):
            selected = None
        telemetry = configure_telemetry(self.telemetry, self.state, state)
        self.commit(state, selected, telemetry)
        self._submitted_sessions = {
            point["id"]: self._submitted_sessions[point["id"]]
            for point in checked["points"]
            if point["id"] in self._submitted_sessions
        }
        self.report = None
        self.power_deviations.clear()
        self.issue = None

    def receive(self, body, now, timezone=None):
        """Accept bounded current HA readings with exact configured provenance and explicit unknowns."""
        at = validate_observation_report(body, self.state, self.report, now)
        state = deepcopy(self.state)
        completion_state = {**state, "assignments": recognize(state, body, at)}
        state["assignments"] = recognize(state, body, now)
        telemetry = update_telemetry(
            self.telemetry, state, body, connection_phases=self._connection_phases()
        )
        completion_report = deepcopy(body)
        estimates = vehicle_estimates(telemetry, state["vehicles"], now)
        for vehicle in completion_report["vehicles"]:
            vehicle["soc"] = estimates.get(vehicle["id"], {}).get("soc")
            vehicle["soc_basis"] = estimates.get(vehicle["id"], {}).get("basis")
        self._attribute_completion_requests(completion_state, telemetry, at)
        current_assignments = state["assignments"]
        state = advance_requests(completion_state, completion_report, now, timezone)
        state["assignments"] = current_assignments
        if timezone:
            state = self._admit_session_requests(state, telemetry, now, timezone)
        self.commit(advance_requests(state, completion_report, now, timezone), telemetry=telemetry)
        self.report = deepcopy(body)

    @staticmethod
    def _attribute_completion_requests(state, telemetry, captured_at):
        """Link observed charging to the request that owned the original capture."""
        for point_id, assignment in state["assignments"].items():
            vehicle_id = assignment.get("vehicle_id")
            request = active_request(state, vehicle_id)
            if request and instant(request["ready_at"]) <= captured_at < instant(
                request["departure"]
            ):
                telemetry["sessions"][point_id]["request_ids"][vehicle_id] = request["id"]

    @staticmethod
    def _admit_session_requests(state, telemetry, now, timezone):
        """Bind current controlled sessions to active intent or create one default per session."""
        for point in state["points"]:
            session = telemetry["sessions"][point["id"]]
            vehicle_id = session["vehicle_id"]
            if not vehicle_id or point["control"] == "read_only":
                continue
            request = active_request(state, vehicle_id)
            if request is not None:
                session["request_ids"][vehicle_id] = request["id"]
                continue
            if session["request_ids"].get(vehicle_id):
                continue
            request_id = str(uuid5(UUID(session["session_id"]), vehicle_id))
            state = save_request(
                state, {"request_id": request_id, "vehicle_id": vehicle_id}, now, timezone
            )
            session["request_ids"][vehicle_id] = request_id
        return state

    @property
    def configuration_version(self):
        """Correlate HA capture with configuration while allowing separate native intent controls."""
        return observation_configuration_version(self.state)

    def assign(self, point_id, vehicle_id, session_id, now):
        """Bind one explicitly identified car to the current connection only. Never infer the car."""
        rows = self.live(now)
        point = next((row for row in rows if row["id"] == point_id), {})
        if point.get("connected") is not True or point["session_id"] != session_id:
            raise ValueError("A fresh connected charging session is required")
        if vehicle_id is not None:
            self._validate_point_assignment(rows, point_id, vehicle_id)
        state = deepcopy(self.state)
        state["assignments"][point_id] = {"vehicle_id": vehicle_id, "session_id": session_id}
        self.commit(state)

    def _validate_point_assignment(self, rows, point_id, vehicle_id):
        """Check vehicle membership and uniqueness for a fresh connected session."""
        configured = next((row for row in self.state["points"] if row["id"] == point_id), None)
        if vehicle_id not in configured["vehicle_ids"]:
            raise ValueError("Vehicle is not allowed at this charge point")
        if self._assigned_elsewhere(rows, point_id, vehicle_id):
            raise ValueError("This vehicle is already assigned to another connected point")

    def _assigned_elsewhere(self, rows, point_id, vehicle_id):
        """Detect a competing assignment within the same still-connected session."""
        for other in rows:
            if other["id"] == point_id or other["connected"] is not True:
                continue
            assigned = self.state["assignments"].get(other["id"], {})
            if (
                assigned.get("session_id") == other["session_id"]
                and assigned.get("vehicle_id") == vehicle_id
            ):
                return True
        return False

    def intent(self, vehicle_id, field, value, now, timezone):
        """Edit the current request through native controls without changing vehicle defaults."""
        vehicle = next((row for row in self.state["vehicles"] if row["id"] == vehicle_id), None)
        if vehicle is None:
            raise ValueError("Unknown vehicle")
        request = active_request(self.state, vehicle_id)
        if request is None:
            raise ValueError("Plan a charging request before changing its values")
        body = {
            "request_id": request["id"],
            "vehicle_id": vehicle_id,
            "target_soc": request["target_soc"],
            "departure": request["departure"],
            "repeat_weekdays": request["repeat_weekdays"],
            "expected_version": digest(request),
        }
        if field == "target_soc":
            body[field] = value
        elif field == "departure_override":
            body["departure"] = (
                departure(vehicle, now, timezone).isoformat() if value is None else value
            )
        elif field in ("departure_date", "departure_clock", "departure_time"):
            zone = ZoneInfo(timezone)
            previous = instant(request["departure"]).astimezone(zone)
            local_date = date.fromisoformat(value) if field == "departure_date" else previous.date()
            local_time = (
                time.fromisoformat(value)
                if field in ("departure_clock", "departure_time")
                else previous.time()
            )
            if local_time.tzinfo:
                raise ValueError("Use a local departure time")
            local = datetime.combine(local_date, local_time, zone)
            deadline = local.astimezone(UTC)
            if deadline.astimezone(zone).replace(tzinfo=None) != local.replace(tzinfo=None):
                raise ValueError("This local departure time does not exist")
            body["departure"] = deadline.isoformat()
        else:
            raise ValueError("Unknown EV intent field")
        self.save_request(body, now, timezone)

    def save_request(self, body, now, timezone):
        """Persist a complete charging request atomically with immutable state history."""
        self.commit(save_request(self.state, body, now, timezone))

    def cancel_request(self, request_id, expected_version, now, vehicle_id):
        """Cancel the request and repetition without erasing completed or cancelled history."""
        request = self.state["requests"].get(request_id)
        if request and request["vehicle_id"] != vehicle_id:
            raise ValueError("Charging request belongs to a different vehicle")
        self.commit(cancel_request(self.state, request_id, expected_version, now))

    def request_history(self, catalogue=None, cursor=None):
        """Page retained requests independently of bounded live HA device projections."""
        records = self.state["requests"]
        if cursor is not None and cursor not in records:
            raise ValueError("Unknown charging history cursor")
        ordered = sorted(
            records.values(), key=lambda row: (row["created_at"], row["id"]), reverse=True
        )
        if cursor is not None:
            boundary = (records[cursor]["created_at"], cursor)
            ordered = [row for row in ordered if (row["created_at"], row["id"]) < boundary]
        page = ordered[:REQUEST_HISTORY_PAGE_SIZE]
        names = vehicle_source_names(catalogue)
        cars = {car["id"]: car for car in self.state["vehicles"]}
        return {
            "requests": [
                {
                    **request_document(row),
                    "vehicle_name": names.get(cars.get(row["vehicle_id"], {}).get("soc_entity"))
                    or ("Vehicle" if row["vehicle_id"] in cars else "Removed vehicle"),
                }
                for row in page
            ],
            "next_cursor": page[-1]["id"] if len(ordered) > len(page) else None,
        }

    def live(self, now):
        """Return fresh connection evidence, never retained readings after a transport outage."""
        if (
            not self.report
            or not -CLOCK_SKEW_SECONDS
            <= (now - instant(self.report["at"])).total_seconds()
            < REPORT_MAX_AGE_SECONDS
        ):
            return []
        return self.report["points"]

    def vehicle_readings(self, now):
        """Return labelled last-known estimates. Fresh session evidence is independently required by work."""
        return vehicle_estimates(self.telemetry, self.state["vehicles"], now)

    def energy_source_available(self, point):
        """Require the saved measurement pair to match current authoritative Energy configuration."""
        return any(
            source["entity_id"] == point["energy_entity"]
            and source.get("power_entity") == point["power_entity"]
            for source in self.consumers.options
        )

    def work(
        self, now, timezone, *, dispatch_lead_seconds=EV_DISPATCH_LEAD_SECONDS, current_plan=None
    ):
        """Collect eligible sessions at the earliest dispatch and exclude ambiguous assignments."""
        timing = _DispatchTiming(now, now + timedelta(seconds=dispatch_lead_seconds), current_plan)
        telemetry = {row["id"]: row for row in self.live(now)}
        readings = self.vehicle_readings(now)
        vehicles = {car["id"]: (car, readings.get(car["id"], {})) for car in self.state["vehicles"]}
        selected = []
        for point in self.state["points"]:
            work = self._work_for_point(point, telemetry.get(point["id"]), vehicles, timing)
            if work is not None:
                selected.append(work)
        counts = Counter(work.vehicle_id for work in selected)
        return tuple(work for work in selected if counts[work.vehicle_id] == 1)

    def _work_for_point(self, point, actual, vehicles, timing):
        """Build one candidate from fresh identified, controllable charging evidence."""
        if not self.energy_source_available(point):
            return None
        assigned = self.state["assignments"].get(point["id"], {})
        vehicle_id = linked_vehicle(actual or {}, assigned)
        vehicle_observation = vehicles.get(vehicle_id)
        if vehicle_observation is None or point["control"] == "read_only":
            return None
        if vehicle_observation[1].get("soc") is None:
            return None
        return self._requested_work(point, actual, vehicle_observation, timing)

    def _connection_phases(self):
        """Use installation-owned wiring while retaining legacy standalone defaults."""
        installation = self.connection() if self.connection else None
        return installation.effective_connection_phases if installation else THREE_PHASE_COUNT

    def _requested_work(self, point, actual, vehicle_observation, timing):
        """Project one current request onto the admitted equipment and live session."""
        car, measured = vehicle_observation
        request = active_request(self.state, car["id"])
        if request is None:
            return None
        deadline = instant(request["departure"])
        if deadline <= timing.now:
            return None
        maximum, stages, phase = charging_profile(car, point, self._connection_phases())
        minimum = maximum if point["control"] == "on_off" else point["minimum_w"]
        if maximum < minimum:
            return None
        dispatch, startup = self._admitted_dispatch(point, actual, car, (minimum, maximum), timing)
        ready = min(
            max(dispatch, instant(request["ready_at"])),
            deadline - timedelta(microseconds=1),
        )
        return EVWork(
            actual["session_id"],
            point["id"],
            car["id"],
            ready,
            deadline,
            car["capacity_kwh"],
            measured["soc"],
            request["target_soc"],
            minimum,
            maximum,
            point["control"],
            stages,
            phase,
            startup_delay_s=max(0, ((startup or ready) - ready).total_seconds()),
        )

    def _admitted_dispatch(self, point, actual, car, limits, timing):
        """Keep an ordinary start window unless the session is running or still starting."""
        if (
            self._vehicle_status_for_dispatch(car) is True
            and timing.available_from(point["control"], actual, limits) == timing.now
        ):
            return timing.now, None
        session = actual["session_id"], car["id"]
        startup = _reported_startup(actual, car["id"], timing.now) or _scheduled_startup(
            timing.current_plan, point["id"], session, timing.now
        )
        return (timing.now, startup) if startup else (timing.earliest_dispatch, None)

    def _vehicle_status_for_dispatch(self, car):
        """Use the current configured status as a veto independently of its report age."""
        if not car.get("charging_entity"):
            return True
        vehicles = self.report["vehicles"] if self.report else ()
        reading = next((row for row in vehicles if row["id"] == car["id"]), {})
        return (reading.get("charging") or {}).get("value")

    def unsubmitted_sessions(self, problem, replaced_snapshot_id=None):
        """Identify new connections with energy demand and a window in the prepared horizon."""
        work_items = getattr(problem, "ev_work", ())
        if not work_items:
            return {}
        first, last = problem.intervals[0], problem.intervals[-1]
        horizon_end = last.start + timedelta(hours=last.duration_h)
        return {
            work.point_id: work.session_id
            for work in work_items
            if work.required_kwh > EV_ENERGY_TOLERANCE_KWH
            and work.ready_at < horizon_end
            and self._session_needs_submission(work, replaced_snapshot_id)
            and work.deadline > first.start
        }

    def _session_needs_submission(self, work, replaced_snapshot_id):
        """A replaced or rejected snapshot cannot consume the connection's admission."""
        session_id, snapshot_id = self._submitted_sessions.get(work.point_id, (None, None))
        return session_id != work.session_id or snapshot_id == replaced_snapshot_id

    def record_submitted_sessions(self, sessions, snapshot_id, replaced_snapshot_id):
        """Transfer admissions from discarded work and retain admissions from other rounds."""
        if replaced_snapshot_id is not None:
            self._submitted_sessions = {
                point_id: admission
                for point_id, admission in self._submitted_sessions.items()
                if admission[1] != replaced_snapshot_id
            }
        self._submitted_sessions.update(
            (point_id, (session_id, snapshot_id)) for point_id, session_id in sessions.items()
        )

    def hard_revision(self, now, timezone):
        """Bind availability/identity/departure, allowing ordinary valid SoC readings to finish a round."""
        return digest(
            [
                self.revision,
                [
                    (work.session_id, work.vehicle_id, work.deadline.isoformat())
                    for work in self.work(now, timezone)
                ],
            ]
        )

    def missing_energy_meters(self):
        """Identify absent meter links only after Home Assistant has supplied its Energy catalogue."""
        if not self.consumers.catalogue_known:
            return ()
        available = {option["entity_id"] for option in self.consumers.options}
        return tuple(
            point["energy_entity"]
            for point in self.state["points"]
            if point["energy_entity"] not in available
        )

    def _planning_points(self, snapshot):
        """Keep unapproved EV consumption in the uncontrolled household baseline."""
        points = self.state["points"]
        if not snapshot.island_mode:
            return points
        allowed = set(snapshot.island_start_entities)
        return [point for point in points if point["energy_entity"] in allowed]

    def prepare(
        self,
        snapshot,
        demand,
        now,
        timezone,
        *,
        excluded_entities=(),
        replacement_windows=(),
        current_plan=None,
    ):
        """Remove every configured charger forecast and add only explicit live SOC work."""
        dispatch_lead = EV_DISPATCH_LEAD_SECONDS + snapshot.additional_solver_time_s
        works = self.work(
            now, timezone, dispatch_lead_seconds=dispatch_lead, current_plan=current_plan
        )
        points = self._planning_points(snapshot)
        point_ids = {point["id"] for point in points}
        works = tuple(work for work in works if work.point_id in point_ids)
        entities = {point["energy_entity"] for point in points}
        entities.update(excluded_entities)
        prepared = self.appliances.prepare(
            snapshot,
            demand,
            now,
            excluded_entities=entities,
            replacement_windows=replacement_windows,
        )
        missing_evidence = bool(entities and not prepared.appliance_evidence)
        self.issue = self._planning_evidence_issue(missing_evidence)
        if missing_evidence:
            works = ()
        problem = refine(prepared.problem, works) if works else prepared.problem
        if any(point.get("phase") for point in points):
            problem = replace(problem, ev_phase_configured=True)
        return replace(
            prepared,
            problem=problem,
            ev_revision=self.hard_revision(now, timezone),
            ev_power_bounds=tuple((point["energy_entity"], point["maximum_w"]) for point in points)
            if works
            else (),
            ev_evidence=self._work_evidence(works, now, dispatch_lead) if works else (),
            ev_connections=self._connection_evidence(now),
        )

    def _planning_evidence_issue(self, missing_evidence):
        """Preserve a shared forecast failure before assigning it to the charger."""
        if not missing_evidence:
            return None
        if self.state["points"] and self.missing_energy_meters():
            return EV_METER_MISSING
        shared_issue = getattr(self.appliances, "issue_reason", None)
        if shared_issue:
            return shared_issue
        if self.state["points"]:
            return EV_FORECAST_UNAVAILABLE
        return None

    def _connection_evidence(self, now):
        """Freeze physically present vehicles independently of work sent to the solver."""
        readings = self.vehicle_readings(now)
        assignments = self.state["assignments"]
        return tuple(
            self._connected_vehicle(point, assignments.get(point["id"], {}), readings)
            for point in self.live(now)
            if point["connected"] is True
        )

    @staticmethod
    def _connected_vehicle(point, assignment, readings):
        """Keep unrecognized connections without inventing a vehicle or charge level."""
        vehicle_id = linked_vehicle(point, assignment)
        reading = readings.get(vehicle_id, {})
        return {"point_id": point["id"], "vehicle_id": vehicle_id, "soc": reading.get("soc")}

    @staticmethod
    def _continuation_evidence(work, now, dispatch_lead):
        """Freeze the ordinary new-start boundary for a session admitted to continue early."""
        start = min(
            now + timedelta(seconds=dispatch_lead), work.deadline - timedelta(microseconds=1)
        )
        return {"continuation_until": start} if work.ready_at < start else {}

    def _work_evidence(self, works, now, dispatch_lead):
        """Archive source and measurement evidence that supported the submitted work."""
        points = {point["id"]: point for point in self.state["points"]}
        vehicles = {car["id"]: car for car in self.state["vehicles"]}
        readings = self.vehicle_readings(now)
        return tuple(
            {
                "work": asdict(work),
                "request_version": digest(active_request(self.state, work.vehicle_id)),
                **self._continuation_evidence(work, now, dispatch_lead),
                "energy_entity": points[work.point_id]["energy_entity"],
                "soc_reading": deepcopy(readings[work.vehicle_id]),
                "recognition": recognition_evidence(self.state, self.report, work.point_id),
                "energy_checkpoint": deepcopy(self.telemetry["sessions"].get(work.point_id)),
                "soc_source": {
                    field: vehicles[work.vehicle_id].get(field)
                    for field in ("soc_entity", "soc_timestamp_attribute")
                },
                "loss_profile": {
                    "version": VEHICLE_LOSS_PROFILE_VERSION
                    if work.efficiency_stages
                    else EV_LOSS_PROFILE_VERSION,
                    "delivered_power_points": work.delivery_points,
                },
            }
            for work in works
        )

    def execution_deviated(self, plan, now):
        """Latch sustained point-power deviations until one replacement round accepts them.

        Missing readings are not zero power. A new session, setpoint or material
        measured-power change starts a new episode. Unchanged refusal remains
        visible without repeatedly requesting the same early calculation.
        """
        active = self._current_execution_step(plan, now)
        live = {row["id"]: row for row in self.live(now)} if active else {}
        if not live:
            self.power_deviations.clear()
            return False
        captured_at = instant(self.report["at"])
        if captured_at < instant(active["start"]):
            self.power_deviations.clear()
            return False
        self._retain_power_deviations(live, active["devices"], captured_at)
        return any(
            not deviation["acknowledged"]
            for deviation in self.confirmed_power_deviations(now).values()
        )

    def startup_grid_allowance(self, plan, now):
        """Explain only the missing AC demand of currently starting, commanded sessions."""
        active = self._current_execution_step(plan, now)
        if active is None:
            return 0
        return sum(
            _unconfirmed_startup_power(actual, active["devices"].get(actual["id"], {}), now)
            for actual in self.live(now)
        )

    @staticmethod
    def _current_execution_step(plan, now):
        """Find the commanded interval only while its plan is still valid."""
        active = next(
            (
                step
                for step in plan.get("steps", ())
                if instant(step["start"]) <= now < instant(step["end"])
            ),
            None,
        )
        if active is not None and now < instant(plan["valid_until"]):
            return active
        return None

    def _retain_power_deviations(self, live, commands, captured_at):
        """Refresh only episodes that still have current mismatched power evidence."""
        retained = {}
        for point in self.state["points"]:
            point_id = point["id"]
            deviation = self._point_deviation(point_id, live, commands, captured_at)
            if deviation is not None:
                retained[point_id] = deviation
        self.power_deviations = retained

    def _point_deviation(self, point_id, live, commands, captured_at):
        """Retain a continuing episode or start one from newly mismatched evidence."""
        actual = live.get(point_id, {})
        power = actual.get("power_w")
        if power is None:
            return None
        command = commands.get(point_id, {})
        expected = command.get("power_w", 0)
        vehicle_id = command.get("vehicle_id")
        if expected and _reported_startup(actual, vehicle_id, captured_at):
            return None
        stopped = expected > 0 and self._reported_charge_stop(actual, command)
        if stopped:
            power = 0
        if abs(power - expected) < EV_POWER_DEVIATION_W:
            return None
        signature = (actual.get("session_id"), expected)
        previous = self.power_deviations.get(point_id)
        if _new_deviation(previous, signature, power, captured_at):
            previous = {
                "signature": signature,
                "power_w": power,
                "since": captured_at,
                "acknowledged": False,
            }
        previous["last_seen"] = captured_at
        return previous

    def _reported_charge_stop(self, actual, command):
        """Recognize a reported stop even when the current watt source retains its value."""
        if actual.get("session_id") != command.get("session_id") or not self.report:
            return False
        return any(
            row["id"] == command.get("vehicle_id")
            and (row.get("charging") or {}).get("value") is False
            for row in self.report["vehicles"]
        )

    def confirmed_power_deviations(self, now):
        """Require advancing accepted power captures, not elapsed wall time or SoC sample age."""
        if not self.live(now):
            return {}
        captured_at = instant(self.report["at"])
        return {
            point_id: deviation
            for point_id, deviation in self.power_deviations.items()
            if deviation["last_seen"] == captured_at
            and (deviation["last_seen"] - deviation["since"]).total_seconds()
            >= EV_POWER_DEVIATION_SECONDS
        }

    def accept_execution_deviations(self, now):
        """Coalesce an unchanged deviation after submitting its replacement calculation."""
        for deviation in self.confirmed_power_deviations(now).values():
            deviation["acknowledged"] = True

    def _point_status(self, point, actual, vehicle_id, session_request):
        """Apply current telemetry, ownership and request admission in priority order."""
        if not self.energy_source_available(point):
            return "energy_source_unavailable"
        if not actual:
            return "telemetry_unavailable"
        if actual["connected"] is False:
            return "disconnected"
        if actual["connected"] is None:
            return "connection_unknown"
        if not vehicle_id:
            return "vehicle_unknown"
        if point["control"] == "read_only":
            return "measurement_only"
        if active_request(self.state, vehicle_id) is None:
            if session_request and session_request["status"] != "planned":
                return "request_finished"
            return "request_missing"
        return None

    def _point_documents(self, names, live, plan):
        """Project current charge-point sessions, schedules and execution advice.

        Callers pass schedules and confirmed deviations only for an unexpired
        plan with the current EV revision. Use empty mappings otherwise.
        """
        return [
            self._point_document(point, names, live.get(point["id"], {}), plan)
            for point in self.state["points"]
        ]

    def _point_document(self, point, names, actual, plan):
        """Describe only the identified vehicle and schedule for this live session."""
        point_id = point["id"]
        assigned = self.state["assignments"].get(point_id, {})
        vehicle_id = linked_vehicle(actual, assigned)
        checkpoint = self.telemetry["sessions"].get(point_id, {})
        request_id = checkpoint.get("request_ids", {}).get(vehicle_id)
        session_request = self.state["requests"].get(request_id)
        status = self._point_status(point, actual, vehicle_id, session_request)
        if status is None:
            status = "ready" if point_id in plan.works else "soc_or_limits_unavailable"
        schedule = plan.schedules.get(point_id)
        if schedule is not None and schedule.get("session_id") != actual.get("session_id"):
            schedule = None
        return {
            **point,
            "name": names.get(point["energy_entity"], "Charge point"),
            "actual": actual,
            "vehicle_id": vehicle_id,
            "session_request_status": session_request["status"] if session_request else None,
            "recognition": assigned,
            "energy_issue": checkpoint.get("energy_issue"),
            "status": status,
            "execution_issue": _execution_advice(plan.deviations.get(point_id)),
            "schedule": schedule,
        }

    def _vehicle_documents(self, vehicle_names, now, timezone, request_states):
        """Expose current requests and defaults alongside accepted vehicle measurements."""
        readings = self.vehicle_readings(now)
        vehicles = []
        for car in self.state["vehicles"]:
            vehicle_id = car["id"]
            request = request_document(active_request(self.state, vehicle_id))
            default_departure = departure(car, now, timezone).isoformat()
            if request:
                request["planning_status"] = request_states.get(
                    request["version"], RequestPlanningStatus.WAITING
                )
            vehicles.append(
                {
                    **car,
                    "name": vehicle_names.get(car["soc_entity"]) or "Vehicle",
                    "actual": readings.get(vehicle_id),
                    "next_departure": request["departure"] if request else default_departure,
                    "default_departure": default_departure,
                    "charging_request": request,
                }
            )
        return vehicles

    def document(self, now, timezone, catalogue=None, plan=None, *, calculating=()):
        """Expose authoritative configuration, current session issues and explicit predicted shortfall."""
        names = source_names(catalogue)
        vehicle_names = vehicle_source_names(catalogue)
        live = {row["id"]: row for row in self.live(now)}
        works = {work.point_id: work for work in self.work(now, timezone)}
        confirmed = self.confirmed_power_deviations(now)
        current_revision = self.hard_revision(now, timezone)
        usable = bool(
            plan
            and instant(plan["valid_until"]) > now
            and plan.get("ev_context", {}).get("revision") == current_revision
        )
        schedules = {row["point_id"]: row for row in plan.get("ev_schedule", [])} if usable else {}
        evidence = PointPlanEvidence(works, schedules, confirmed if usable else {})
        points = self._point_documents(names, live, evidence)
        request_states = planning_request_states(now, plan, calculating)
        return {
            "configuration_version": self.configuration_version,
            "revision": current_revision,
            "observed_at": self.report["at"] if self.report and self.live(now) else None,
            "issue": forecast_boundary_issue(self.issue, self.missing_energy_meters(), names),
            "timezone": timezone,
            "connection_phases": self._connection_phases(),
            "efficiency_defaults": {
                phases: [
                    {"power_w": power, "efficiency_percent": efficiency}
                    for power, efficiency in stages
                ]
                for phases, stages in AC_EFFICIENCY_DEFAULTS.items()
            },
            "max_efficiency_stages": MAX_EFFICIENCY_STAGES,
            "vehicles": self._vehicle_documents(vehicle_names, now, timezone, request_states),
            "points": points,
        }
