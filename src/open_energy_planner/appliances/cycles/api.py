"""Authenticated task transport. The application service owns lifecycle and physical execution stays in HA."""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from time import monotonic

from aiohttp import web

from open_energy_planner.appliances.cycles import history as historical
from open_energy_planner.appliances.cycles.learning import HOURLY_SAMPLE_SECONDS, SAMPLE_SECONDS
from open_energy_planner.appliances.cycles.learning_round import record as record_learning_round
from open_energy_planner.appliances.cycles.model import instant
from open_energy_planner.appliances.cycles.raw import MAX_RAW_BODY_BYTES
from open_energy_planner.appliances.cycles.start_authority import StartAuthority
from open_energy_planner.appliances.sources import SOURCE_ALREADY_ASSIGNED
from open_energy_planner.runtime.diagnostics.logging import request_error_message
from open_energy_planner.storage.writes import complete_write

CYCLE_STATUS = web.AppKey("cycle_status", Callable)
SETTINGS_OPERATIONS = ("device", "profile_options", "manual_profile", "island_start")

# Only these reviewed owned literals may cross the public error boundary.
PUBLIC_VALIDATION_MESSAGES = (
    SOURCE_ALREADY_ASSIGNED,
    "Appliance activity is unresolved. Wait for quiet measurements before submitting readiness",
    "A complete measured cycle profile is required",
    "Additional profile learning must be boolean",
    "A stable completed cycle identity is required",
    "A stable readiness request identity is required",
    "A timezone-aware timestamp is required",
    "An appliance operation must be an object",
    "An immutable cycle profile is required",
    "Appliance forecast exceeds household boundary",
    "Appliance forecast expired",
    "Appliance settings changed. Reload before saving",
    "Archived cycle evidence is incomplete. Retained profile is unchanged",
    "Choose the default or additional program",
    "Completed cycle identity reused with different evidence",
    "Completed work cannot be cancelled",
    "Completion requires confirmed actual start",
    "Confirm that this attempt cannot execute later",
    "Cycle duration needs at least one quarter and at most twelve hours",
    "Cycle endpoint missing",
    "Cycle evidence must describe a completed measured run",
    "Cycle history does not cover the complete run",
    "Cycle history has gaps, resets or coarse observations",
    "Cycle weighting requires chronological evidence",
    "Enable shifting and resolve the open task before editing",
    "Enable shifting and wait for automatic learning or save a manual cycle profile first",
    "Enable shifting first",
    "Enter a duration of 15 to 720 minutes and positive energy in kWh",
    "Execution feedback has an invalid event time",
    "Fine cumulative energy history is required",
    "Finish-before deadline must be in the next seven days",
    "History must use the current Home Assistant Energy power sensor",
    "History needs ordered completed intervals at the declared resolution",
    "History progress changed. Refresh before continuing",
    "History scan must be initialized for this source",
    "History source range changed. Retained learning is unchanged",
    "History target cannot move backwards",
    "Hourly estimate has a counter reset",
    "Hourly estimate has a history gap",
    "Hourly estimate needs complete finite hourly counter evidence",
    "Hourly samples exceed the requested batch",
    "Invalid appliance history quantity type",
    "Invalid appliance history sample",
    "Invalid appliance task identity",
    "Invalid appliance time window",
    "Invalid deadline field",
    "Invalid deadline timezone",
    "Invalid history provenance",
    "Invalid history scan phase",
    "Invalid hourly cycle duration",
    "Invalid hourly history bounds",
    "Invalid retained cycle weight",
    "Invalid task/attempt identity",
    "Manual average power exceeds 20000 W",
    "Only processing accepts history bounds",
    "No additional program has been learned for this appliance",
    "Readiness identity reused with different times or program",
    "Resolve the open task before changing its deadline",
    "Resolve the open task before changing shift permission",
    "Select this consumer in Appliances settings first",
    "Shift permission must be boolean",
    "Start feedback contradicts execution state",
    "Start request expired, superseded, paused or already claimed",
    "This appliance already has an unresolved task",
    "Too many appliance history samples",
    "Too many cycle observations",
    "Too many execution events",
    "Too many shiftable appliances",
    "Unknown appliance task",
    "Unknown or stale appliance task/attempt",
    "Unsupported appliance operation or fields",
    "Unsupported cycle history resolution",
    "Unsupported execution feedback",
    "Use local time without an offset",
)


@dataclass(frozen=True)
class ApplianceMutation:
    """One HTTP mutation and the two clocks captured after acquiring the write lock."""

    operation: str
    body: dict
    now: datetime
    started: float


def _configuration_action(mutation, service, ev, thermal):
    """Decode settings edits and enforce exclusive ownership of shiftable sources."""
    operation, body = mutation.operation, mutation.body
    if operation == "device" and set(body) in (
        {"entity_id", "shiftable"},
        {"entity_id", "shiftable", "expected_version"},
    ):
        if body["shiftable"] and body["entity_id"] in (
            {row["energy_entity"] for row in ev.state["points"]} | thermal.meters
        ):
            raise ValueError(SOURCE_ALREADY_ASSIGNED)
        return partial(
            service.configure,
            body["entity_id"],
            body["shiftable"],
            expected_version=body.get("expected_version"),
        )
    if operation == "island_start" and set(body) == {
        "entity_id",
        "allow_island_start",
        "expected_version",
    }:
        return partial(
            service.configure_island_start,
            body["entity_id"],
            body["allow_island_start"],
            body["expected_version"],
        )
    if operation == "profile_options" and set(body) == {
        "entity_id",
        "learn_additional_profile",
        "expected_version",
    }:
        return partial(
            service.configure_additional_profile,
            body["entity_id"],
            body["learn_additional_profile"],
            body["expected_version"],
        )
    if operation == "manual_profile" and set(body) == {
        "entity_id",
        "duration_minutes",
        "energy_kwh",
        "expected_version",
    }:
        return partial(
            service.set_manual_profile,
            body["entity_id"],
            body["duration_minutes"],
            body["energy_kwh"],
            body["expected_version"],
        )
    return None


def _validate_raw_device(view, entity):
    """Keep raw appliance details limited to a selected Energy member."""
    if entity is None:
        return
    try:
        view.member(entity)
    except ValueError:
        raise web.HTTPBadRequest(text="Select this consumer in Appliances settings first") from None


def _settings_edits(body):
    """Validate the entire transport envelope before any change can be applied."""
    if not isinstance(body, dict) or set(body) != {"expected_version", "edits"}:
        raise ValueError("Unsupported appliance operation or fields")
    edits = body["edits"]
    if not isinstance(edits, list) or not edits:
        raise ValueError("Unsupported appliance operation or fields")
    for edit in edits:
        _validate_settings_edit(edit)
    return edits


def _validate_settings_edit(edit):
    """Accept only existing settings operations and keep the revision at request level."""
    if not isinstance(edit, dict) or set(edit) != {"operation", "fields"}:
        raise ValueError("Unsupported appliance operation or fields")
    fields = edit["fields"]
    if (
        edit["operation"] not in SETTINGS_OPERATIONS
        or not isinstance(fields, dict)
        or "expected_version" in fields
    ):
        raise ValueError("Unsupported appliance operation or fields")


def _public_operation_error(error):
    """Report only approved validation details, including in partial acknowledgements."""
    return request_error_message(
        error,
        logger=logging.getLogger(__name__),
        operation="Appliance request",
        safe_messages=PUBLIC_VALIDATION_MESSAGES,
        fallback="Appliance request could not be completed. Refresh appliance status before retrying.",
    )


def _learning_action(mutation, service):
    """Decode current or explicit completed-cycle evidence at its original timing."""
    operation, body, now = mutation.operation, mutation.body, mutation.now
    if operation == "raw_history" and set(body) - {"observer_session", "observation_only"} == {
        "entity_id",
        "power_entity",
        "start",
        "end",
        "energy_states",
        "power_states",
        "energy_reported_at",
        "power_reported_at",
        "limited",
        "synthetic",
    }:
        if type(body.get("observation_only", False)) is not bool:
            raise ValueError("Unsupported appliance operation or fields")
        return partial(service.learn_raw_history, body, now, processing_started=mutation.started)
    if operation == "history" and set(body) - {"resolution", "daily_until"} == {
        "entity_id",
        "power_entity",
        "rows",
        "synthetic",
    }:
        from .service import SampledLearning

        reading = SampledLearning(
            (body["entity_id"], body["power_entity"]),
            body["rows"],
            body["synthetic"],
            {"hour": HOURLY_SAMPLE_SECONDS, "5minute": SAMPLE_SECONDS}[
                body.get("resolution", "5minute")
            ],
            instant(body["daily_until"]) if "daily_until" in body else None,
        )
        return partial(service.learn_sampled, reading, now, processing_started=mutation.started)
    if operation == "cycles" and set(body) == {
        "entity_id",
        "cycle_id",
        "started_at",
        "completed_at",
        "points",
        "synthetic",
    }:
        if type(body["synthetic"]) is not bool or instant(body["completed_at"]) > now:
            raise ValueError("Cycle evidence must describe a completed measured run")
        return partial(
            service.record_cycle,
            body["entity_id"],
            body["cycle_id"],
            instant(body["started_at"]),
            instant(body["completed_at"]),
            body["points"],
            synthetic=body["synthetic"],
        )
    return None


def _scan_action(mutation, service):
    """Decode resumable Recorder scan and historical batch operations."""
    operation, body, now = mutation.operation, mutation.body, mutation.now
    if operation == "history_scan" and set(body) - {"resolution"} == {
        "entity_id",
        "power_entity",
        "phase",
        "start",
        "end",
    }:
        update = historical.ScanUpdate(
            (body["entity_id"], body["power_entity"]),
            body["phase"],
            (body["start"], body["end"]),
            body.get("resolution", "hour"),
        )
        return partial(historical.scan, service, update, now)
    if operation in ("hourly_history", "fine_history") and set(body) - {"daily"} == {
        "entity_id",
        "power_entity",
        "rows",
        "synthetic",
        "start",
        "end",
        "read_start",
        "read_end",
    }:
        if type(body.get("daily", False)) is not bool:
            raise ValueError("Unsupported appliance operation or fields")
        reading = historical.SampledRead(
            (body["entity_id"], body["power_entity"]),
            body["rows"],
            body["synthetic"],
            {field: body[field] for field in ("start", "end", "read_start", "read_end")},
        )
        return partial(
            historical.batch,
            service,
            reading,
            now=now,
            resolution="5minute" if operation == "fine_history" else "hour",
        )
    return None


def _task_action(mutation, service, repository):
    """Decode readiness, deadline and execution events with their original authority."""
    operation, body, now = mutation.operation, mutation.body, mutation.now
    if operation == "deadline" and set(body) == {"entity_id", "deadline"}:
        return partial(service.set_deadline, body["entity_id"], instant(body["deadline"]), now)
    if operation == "deadline_field" and set(body) == {
        "entity_id",
        "field",
        "value",
        "time_zone",
    }:
        return partial(
            service.set_deadline_field,
            body["entity_id"],
            body["field"],
            body["value"],
            body["time_zone"],
            now,
        )
    if operation == "tasks" and set(body) - {"program"} == {
        "entity_id",
        "request_id",
        "ready_at",
        "deadline",
    }:
        return partial(
            service.submit,
            body["entity_id"],
            body["request_id"],
            instant(body["ready_at"]),
            instant(body["deadline"]),
            now,
            program=body.get("program"),
        )
    if operation == "cancel" and set(body) == {"entity_id", "task_id"}:
        return partial(service.cancel_task, body["entity_id"], body["task_id"])
    if operation == "claim" and set(body) - {"plan_id"} == {"entity_id", "task_id", "attempt_id"}:

        def claim_current():
            """Check expiry when the operation runs, after lock and worker queue waits."""
            plan = repository.state["plan"]
            if "plan_id" in body and (not plan or body["plan_id"] != plan["plan_id"]):
                raise ValueError("Start request expired, superseded, paused or already claimed")
            return service.claim(
                body["entity_id"],
                body["task_id"],
                body["attempt_id"],
                StartAuthority(datetime.now(UTC), repository.state["enabled"], plan),
            )

        return claim_current
    if operation == "feedback" and set(body) == {
        "entity_id",
        "task_id",
        "attempt_id",
        "event",
        "at",
        "cancelled",
    }:
        return partial(
            service.feedback,
            body["entity_id"],
            body["task_id"],
            body["attempt_id"],
            body["event"],
            instant(body["at"]),
            now,
            cancelled=body["cancelled"],
        )
    return None


@dataclass(frozen=True)
class LearningActivity:
    """The specific appliance evidence that may resolve an Activity failure."""

    entity_id: str
    field: str | None
    batch: bool = False


def _learning_activity(operation, body):
    """Identify the resulting evidence owned by this admitted operation."""
    if "daily_until" in body or body.get("daily") is True:
        return None
    if operation == "history":
        field = (
            "hourly_history" if body.get("resolution", "5minute") == "hour" else "learning_history"
        )
        return LearningActivity(body["entity_id"], field)
    if operation == "cycles":
        return LearningActivity(body["entity_id"], None)
    if operation in ("hourly_history", "fine_history"):
        field = "fine_import" if operation == "fine_history" else "history_import"
        return LearningActivity(body["entity_id"], field, batch=True)
    return None


async def _write_action(app, service, learning, apply):
    """Complete the durable write and record bounded learning activity when applicable.

    The caller holds the appliance mutation lock across the worker wait so the
    history frontiers describe this operation alone. Return deferred cancellation
    so the route can refresh planning after a committed write before raising it.
    """
    from open_energy_planner.activities.api import EVENTS
    from open_energy_planner.activities.events import Outcome

    events = app.get(EVENTS)
    if not events or learning is None:
        return await complete_write(apply)

    entity_id = learning.entity_id
    async with events.attempt(
        "appliances",
        "history",
        "Learn appliance cycles",
        context={
            "label": next(
                (
                    option["name"]
                    for option in service.consumers.options
                    if option["entity_id"] == entity_id
                ),
                "Appliance",
            )
        },
        failure="Cycle learning failed. Previously accepted profiles are retained.",
    ) as activity:
        previous = service.state["devices"].get(entity_id, {}).get(learning.field, {})
        previous_checkpoint = _history_frontier(previous) if learning.batch else None
        cancellation = await complete_write(apply)
        accepted, usable = _learning_outcome(
            service.state["devices"], learning, previous_checkpoint
        )
        await events.finish(
            activity,
            Outcome.COMPLETED if usable else Outcome.SKIPPED,
            "Appliance history was processed. Detected cycles and usable profiles are shown in Appliance settings."
            if usable
            else "Appliance history was processed with no usable paired measurements. Retained profiles remain available."
            if accepted
            else "This appliance history batch was already processed.",
            usable=usable,
        )
        return cancellation


def _history_frontier(progress):
    """Read both directions of the resumable scan's progress."""
    return tuple(progress.get(frontier) for frontier in ("cursor", "forward_cursor"))


def _learning_outcome(devices, learning, previous_checkpoint):
    """Separate replayed or empty history batches from usable learning evidence."""
    if learning.field is None:
        return True, True
    evidence = devices[learning.entity_id][learning.field]
    if not learning.batch:
        return True, evidence["usable_intervals"] > 0
    if previous_checkpoint == _history_frontier(evidence):
        return False, False
    return True, evidence["last_batch"]["usable_intervals"] > 0


async def _refresh_after_mutation(live, operation):
    """Refresh planning only for mutations that can affect current work."""
    if operation not in ("claim", "deadline", "deadline_field"):
        await live.refresh_async(force=operation in SETTINGS_OPERATIONS)


def _mutation_response(service, repository, mutation, result):
    """Acknowledge live observations without sending the full appliance projection."""
    if mutation.operation == "raw_history" and mutation.body.get("observation_only") is True:
        return web.json_response({"accepted": True})
    return web.json_response(
        {
            "result": result,
            "appliances": service.document(
                mutation.now, repository.state["enabled"], repository.state["plan"]
            ),
        }
    )


def register(app, service, repository, live, lock, ev, thermal, *, mark_command_free):
    """Serialize readiness, measurements and execution events with plan admission."""

    async def read_status():
        """Read committed evidence without exporting current start authorization."""
        view = lock.settings.appliances
        return await asyncio.to_thread(view.document, datetime.now(UTC))

    def start_authority_is_current(view, plan, first_expiry):
        """Recheck mutable authority after the response leaves the worker thread."""
        if lock.locked() or not repository.state["enabled"]:
            return False
        if repository.state["plan"] is not plan or repository.pending_invalidation:
            return False
        if not view.same_inputs(lock.settings.appliances):
            return False
        authority = StartAuthority(datetime.now(UTC), True, plan)
        return authority.allows_until(first_expiry)

    async def state(request):
        """Project committed evidence and only still-current start requests."""
        view = lock.settings.appliances
        raw_entity = request.query.get("raw_entity")
        _validate_raw_device(view, raw_entity)
        plan = (
            repository.state["plan"] if not lock.locked() and repository.state["enabled"] else None
        )

        background_paused = bool(live and live.background_work.planning.is_set())
        island_mode_configured = bool(live and live.island_mode_configured)

        def respond(authorized_plan):
            """Render without borrowing any mutable appliance or repository service."""
            document = view.document(
                datetime.now(UTC),
                authorized_plan is not None,
                authorized_plan,
                raw_entity=raw_entity,
            )
            if background_paused:
                document["background_paused"] = True
            first_expiry = min(
                (
                    instant(row["request"]["expires_at"])
                    for row in document["devices"]
                    if row["request"]
                ),
                default=None,
            )
            if island_mode_configured:
                document["island_mode_configured"] = True
            return web.json_response(document), first_expiry

        response, first_expiry = await asyncio.to_thread(respond, plan)
        if first_expiry is not None and not start_authority_is_current(view, plan, first_expiry):
            response, first_expiry = await asyncio.to_thread(respond, None)
        if first_expiry is None:
            mark_command_free(request)
        return response

    def action_for(mutation):
        """Keep validation in the owner of the selected operation group."""
        action = (
            _configuration_action(mutation, service, ev, thermal)
            or _learning_action(mutation, service)
            or _scan_action(mutation, service)
            or _task_action(mutation, service, repository)
        )
        if action is None:
            raise ValueError("Unsupported appliance operation or fields")
        return action

    def apply_settings(mutation, edits, result):
        """Apply existing durable operations in order and acknowledge their committed prefix."""
        for edit in edits:
            try:
                fields = {**edit["fields"], "expected_version": service.revision}
                change = replace(mutation, operation=edit["operation"], body=fields)
                action = _configuration_action(change, service, ev, thermal)
                if action is None:
                    raise ValueError("Unsupported appliance operation or fields")
                action()
            except (ValueError, TypeError, KeyError, OverflowError) as error:
                result["error"] = _public_operation_error(error)
                return
            result["applied"] += 1

    async def save_settings(request):
        """Apply and acknowledge settings within a single appliance mutation lock."""
        try:
            body = await request.json()
            edits = _settings_edits(body)
            async with lock:
                mutation = ApplianceMutation("settings", body, datetime.now(UTC), monotonic())
                previous_revision = service.revision
                if previous_revision != body["expected_version"]:
                    raise ValueError("Appliance settings changed. Reload before saving")
                result = {"applied": 0, "error": None}
                try:
                    cancelled = await complete_write(apply_settings, mutation, edits, result)
                finally:
                    if live and service.revision != previous_revision:
                        await live.refresh_async(force=True)
                if cancelled:
                    raise cancelled
                return web.json_response({**result, "revision": service.revision})
        except (ValueError, TypeError, KeyError, OverflowError) as error:
            raise web.HTTPBadRequest(text=_public_operation_error(error)) from None

    learning_round_lock = asyncio.Lock()

    async def learning_round(request):
        """Publish one result from the sequential Home Assistant learning round."""
        try:
            report = await request.json()
            async with learning_round_lock:
                await record_learning_round(app, service, report)
        except OSError:
            raise web.HTTPServiceUnavailable(
                text="Appliance learning result could not be saved"
            ) from None
        except (ValueError, KeyError, TypeError) as error:
            raise web.HTTPBadRequest(text=_public_operation_error(error)) from None
        return web.json_response({"accepted": True})

    async def mutate(request):
        """Validate exact operation schemas and finish each durable mutation before refreshing planning."""
        try:
            operation = request.match_info["operation"]
            reader = (
                request.clone(client_max_size=MAX_RAW_BODY_BYTES)
                if operation == "raw_history"
                else request
            )
            body = await reader.json()
            if not isinstance(body, dict):
                raise TypeError("An appliance operation must be an object")
            async with lock:
                mutation = ApplianceMutation(operation, body, datetime.now(UTC), monotonic())
                previous_revision = service.revision
                action = action_for(mutation)
                result = []

                def apply():
                    """Capture the durable operation result without retrying an ambiguous write."""
                    result.append(action())

                learning = _learning_activity(operation, body)
                cancellation = await _write_action(app, service, learning, apply)
                if live and service.revision != previous_revision:
                    await _refresh_after_mutation(live, operation)
                if cancellation:
                    raise cancellation
                return _mutation_response(service, repository, mutation, result[0])
        except (ValueError, TypeError, KeyError, OverflowError) as error:
            raise web.HTTPBadRequest(text=_public_operation_error(error)) from None

    app[CYCLE_STATUS] = read_status
    app.router.add_post("/v1/appliances/learning_round", learning_round)
    app.router.add_get("/v1/appliances", state)
    app.router.add_post("/v1/appliances/settings", save_settings)
    app.router.add_post("/v1/appliances/{operation}", mutate)
