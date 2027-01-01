"""Durable application authority for appliance tasks, attempts, feedback and cycle evidence."""

from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from time import monotonic
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from open_energy_planner.appliances.cycles import (
    cycle_archive,
    phase_grid,
    planning_load,
    start_authority,
)
from open_energy_planner.appliances.cycles.learning import (
    HOURLY_SAMPLE_SECONDS,
    MIN_COMPLETE_CYCLES,
    RECENCY_HALF_LIFE_DAYS,
    SAMPLE_SECONDS,
    detect_cycles,
    history_evidence,
    manual_profile,
)
from open_energy_planner.appliances.cycles.model import (
    CONFIRMATION_SECONDS,
    DURATION_ALLOWANCE_SECONDS,
    ApplianceWork,
    candidates,
    instant,
    learn_cycle,
)
from open_energy_planner.appliances.cycles.model import (
    restore_profile as profile,
)
from open_energy_planner.appliances.cycles.notifications import (
    APPLIANCE_FORECAST_BOUNDARY_UNAVAILABLE,
)
from open_energy_planner.appliances.sources import validate_membership
from open_energy_planner.demand.calculation.model import EnergyTerm, digest
from open_energy_planner.installation.model import InstallationProblem

STATE_KEY = "appliance-state.json"
PROGRESS_KEY = "appliance-progress.json"
PROGRESS_FIELDS = (
    "learning_history",
    "daily_learning",
    "history_import",
    "fine_import",
    "raw_history",
    "report_coverage",
)
LEARNING_PROFILE_FIELDS = (
    "profile",
    "learned_profile",
    "additional_profile",
    "recent_cycles",
    "profile_sources",
    "profile_basis",
    "learning_source",
    "learning_weight",
    "first_detected_start",
    "last_detected_end",
)
MAX_CORRELATION_LENGTH = 64
MAX_CYCLE_OBSERVATIONS = 2048
MAX_FEEDBACK_EVENTS = 1024
MAX_TASK_WINDOW_DAYS = 7
MAX_PROJECTED_IRREGULAR_PHASES = phase_grid.MAX_REFINED_PLAN_INTERVALS
MAX_APPLIANCE_PROJECTION_BYTES = 4 * 1024 * 1024
RAW_PROJECTION_RESERVE_BYTES = 512 * 1024
OPEN_STATUSES = (
    "pending",
    "scheduled",
    "requested",
    "start_not_confirmed",
    "running",
    "execution_observed",
    "deadline_not_achievable",
    "forecast_not_ready",
)


def separate_progress(state):
    """Separate immutable model/task state from mutable history progress without altering the caller.

    Returns:
        Copied state without progress fields and a devices document holding
        those fields. Models, permissions and tasks remain in the state copy.
    """
    archived = deepcopy(state)
    progress = {}
    for entity, settings in archived["devices"].items():
        fields = {field: settings.pop(field) for field in PROGRESS_FIELDS if field in settings}
        if fields:
            progress[entity] = fields
    return archived, {"devices": progress}


@dataclass(frozen=True)
class SampledLearning:
    """One source-bound history read with an optional daily query boundary."""

    pair: tuple[str, str]
    rows: list
    synthetic: bool
    sample_seconds: int
    daily_until: datetime | None = None


class ApplianceService:
    """Keep hardware authority in HA while persisting exact task/attempt transitions in the app."""

    def __init__(self, documents, consumers):
        """Restore authoritative work and source-bound progress. Never replay a claimed start."""
        self.documents, self.consumers = documents, consumers
        self.state = (
            documents.read(STATE_KEY)
            if documents.exists(STATE_KEY)
            else {"devices": {}, "tasks": {}}
        )
        if documents.exists(PROGRESS_KEY):
            for entity, progress in documents.read(PROGRESS_KEY)["devices"].items():
                self.state["devices"][entity].update(progress)
        self.issue = None
        self.issue_reason = None
        self._cycle_records = {}
        self._pause_histories = {}
        self._phase_limited_entities = set()
        self._report_pairs = set()
        self._refresh_hourly_profiles()

    def _refresh_hourly_profiles(self):
        """Rebuild prior hourly-only estimates once from the original recorded cycles."""
        from .evidence import HOURLY_PROFILE_POLICY, refine

        candidate = {**self.state, "devices": self.state["devices"].copy()}
        for entity, settings in self.state["devices"].items():
            power_entity = settings.get("learning_source")
            if (
                not power_entity
                or settings.get("profile", {}).get("evidence") != "hourly_estimate"
                or settings.get("hourly_profile_policy") == HOURLY_PROFILE_POLICY
            ):
                continue
            try:
                records, _, _ = self.collect_cycles(entity, power_entity, (), False, hourly=True)
                rebuilt = deepcopy(settings)
                refine(rebuilt, list(records.values()))
            except ValueError:
                # An incomplete archive cannot safely replace a retained estimate.
                continue
            candidate["devices"][entity] = rebuilt
        self.commit(candidate)

    @property
    def revision(self):
        """Version the appliance state and observations exposed by the appliance API."""
        return self.read_view().revision(include_observation_progress=True)

    @property
    def planning_revision(self):
        """Version tasks and settings without counting observation progress or learned cycle profiles."""
        return self.read_view().revision(include_observation_progress=False)

    def commit(self, candidate, *, extra=()):
        """Commit cycles, changed task/model state and mutable progress atomically before publishing live state.

        Progress-only refreshes update one small document without creating full
        immutable state versions or rewriting unchanged task/model pointers.
        Startup combines that document with the authoritative current state.
        """
        if candidate == self.state and not extra:
            return
        archived, progress = separate_progress(candidate)
        previous, previous_progress = separate_progress(self.state)
        with self.documents.transaction():
            for key, value in extra:
                self.documents.write(key, value)
            if progress != previous_progress:
                self.documents.write(PROGRESS_KEY, progress)
            if archived != previous:
                self._write_task_archives(archived["tasks"], previous["tasks"])
                self.documents.write_appliance_snapshot(STATE_KEY, archived)
        self.state = candidate

    def _write_task_archives(self, tasks, previous):
        """Persist changed tasks and verify the canonical archives of unchanged tasks."""
        unchanged = {}
        for entity, task in tasks.items():
            key = f"appliance-task-{task['id']}.json"
            if task == previous.get(entity):
                unchanged[key] = task
            else:
                self.documents.write(key, task)
        self.documents.ensure_unchanged(unchanged)

    def member(self, entity):
        """Require a selected, still Energy-owned, disjoint measured device."""
        self.read_view().member(entity)

    def configure(self, entity, enabled, expected_version=None):
        """Grant explicit shift permission without changing Energy membership or measurement links."""
        self.member(entity)
        if expected_version is not None and expected_version != self.revision:
            raise ValueError("Appliance settings changed. Reload before saving")
        if type(enabled) is not bool:
            raise ValueError("Shift permission must be boolean")
        task = self.state["tasks"].get(entity)
        if task and task["status"] in OPEN_STATUSES:
            raise ValueError("Resolve the open task before changing shift permission")
        data = deepcopy(self.state)
        data["devices"].setdefault(entity, {})["shiftable"] = enabled
        self.commit(data)

    def island_start_entities(self):
        """Return opted-in cycle meters for the frozen island planning policy."""
        return {
            entity
            for entity, settings in self.state["devices"].items()
            if settings.get("allow_island_start") is True and settings.get("shiftable") is True
        }

    def configure_island_start(self, entity, enabled, expected_version):
        """Persist island permission on the existing appliance configuration."""
        self.member(entity)
        if expected_version != self.revision:
            raise ValueError("Appliance settings changed. Reload before saving")
        if type(enabled) is not bool:
            raise ValueError("Island mode start permission must be boolean")
        current = self.state["devices"].get(entity, {}).get("allow_island_start") is True
        if enabled == current:
            return
        data = deepcopy(self.state)
        data["devices"].setdefault(entity, {})["allow_island_start"] = enabled
        self.commit(data)

    def configure_additional_profile(self, entity, enabled, expected_version):
        """Persist a per-device opt-in and rebuild it from the existing source-bound archive."""
        from .evidence import refine

        self.member(entity)
        if expected_version != self.revision:
            raise ValueError("Appliance settings changed. Reload before saving")
        if type(enabled) is not bool:
            raise ValueError("Additional profile learning must be boolean")
        data = deepcopy(self.state)
        settings = data["devices"].setdefault(entity, {})
        previously_enabled = settings.get("learn_additional_profile", False)
        if enabled == previously_enabled:
            return
        settings["learn_additional_profile"] = enabled
        power_entity = self.source(entity)
        if power_entity:
            records, _, _ = self.collect_cycles(entity, power_entity, (), False)
            if records:
                refine(settings, list(records.values()))
        self.commit(data)

    def source(self, entity):
        """Bind learning to the authoritative Energy energy/power pair."""
        return appliance_source(self.consumers.options, entity)

    def sync_sources(self):
        """Withdraw learned profiles after a sensor change, retaining manual estimates and archives."""
        data = deepcopy(self.state)
        withdrawn = set()
        for entity, settings in data["devices"].items():
            power_entity = self.source(entity)
            self._discard_stale_source_progress(settings, power_entity)
            if settings.get("learning_source") and settings["learning_source"] != power_entity:
                self._withdraw_learned_source(entity, settings)
                withdrawn.add(entity)
        self.commit(data)
        for pair in tuple(self._cycle_records):
            if pair[0] in withdrawn:
                self._cycle_records.pop(pair)
        active_pairs = {(entity, self.source(entity)) for entity in data["devices"]}
        for pair in self._pause_histories.keys() - active_pairs:
            self._pause_histories.pop(pair)
        self._report_pairs.intersection_update(active_pairs)

    @staticmethod
    def _discard_hourly_evidence(settings):
        """Clear hourly-derived state without disturbing manual or fine evidence."""
        for field in tuple(settings):
            if field.startswith("hourly_"):
                settings.pop(field)

    def _discard_stale_source_progress(self, settings, power_entity):
        """Clear progress and provisional estimates from an obsolete sensor."""
        fields = ("fine_import", "observed_run", "raw_history", "report_coverage", "daily_learning")
        for field in fields:
            if settings.get(field, {}).get("power_entity") not in (None, power_entity):
                settings.pop(field)
        progress = settings.get("history_import")
        if progress and progress.get("power_entity") != power_entity:
            settings.pop("history_import", None)
            self._discard_hourly_evidence(settings)
            if settings.get("profile", {}).get("evidence") == "hourly_estimate":
                settings.pop("profile")
        history = settings.get("learning_history")
        if history and history.get("power_entity") != power_entity:
            settings.pop("learning_history", None)

    def _withdraw_learned_source(self, entity, settings):
        """Replace stale learned state with source-independent estimates and completions."""
        from .evidence import completion, refine

        self._discard_hourly_evidence(settings)
        for field in (
            "learned_profile",
            "learning_source",
            "recent_cycles",
            "profile_sources",
            "profile_basis",
            "hourly_profile_policy",
            "additional_profile",
            "last_detected_end",
            "learning_weight",
            "first_detected_start",
            "profile",
        ):
            settings.pop(field, None)
        if settings.get("manual_profile"):
            settings["profile"] = asdict(manual_profile(**settings["manual_profile"]))
        explicit = [
            completion(record)
            for record in self.documents.iter_prefix("appliance-cycle-")
            if record["entity_id"] == entity
        ]
        if explicit:
            refine(settings, explicit)

    def set_manual_profile(self, entity, duration_minutes, energy_kwh, expected_version):
        """Retain an explicit estimate without replacing a ready learned profile or accepted task."""
        self.member(entity)
        if expected_version != self.revision:
            raise ValueError("Appliance settings changed. Reload before saving")
        estimate = manual_profile(duration_minutes, energy_kwh)
        data = deepcopy(self.state)
        settings = data["devices"].setdefault(entity, {"shiftable": False})
        settings["manual_profile"] = {
            "duration_minutes": duration_minutes,
            "energy_kwh": energy_kwh,
        }
        if (
            not settings.get("learned_profile")
            or settings["learned_profile"]["samples"] < MIN_COMPLETE_CYCLES
        ):
            settings["profile"] = asdict(estimate)
        self.commit(data)

    def collect_cycles(self, entity, power_entity, cycles, synthetic, *, hourly=False, rows=None):
        """Prepare immutable evidence without publishing cache or state before a successful commit.

        Archives are read once for each sensor pair. Fine and hourly observations
        retain their original counters. The cache contains derived profiles only
        in memory and is updated by the caller after its durable transaction.
        """
        pair = (entity, power_entity)
        if pair not in self._cycle_records:
            records = self._restore_cycle_records(entity, power_entity)
        else:
            records = dict(self._cycle_records[pair])
        extra = []
        archive = cycle_archive.SampledArchive(pair, rows, hourly, synthetic)
        for cycle in cycles:
            staged = self._stage_sampled_cycle(archive, cycle, records)
            if staged is not None:
                record_key, cached, body = staged
                records[record_key] = cached
                extra.append((record_key + ".json", body))
        changed = bool(extra) or pair not in self._cycle_records
        return records, extra, changed

    def _restore_cycle_records(self, entity, power_entity):
        """Hydrate training-usable records from the current pair and unbound explicit evidence."""
        from .evidence import completion

        restored = {
            prefix + record["id"]: record
            for prefix in ("appliance-detected-", "appliance-hourly-", "appliance-raw-")
            for record in self.documents.iter_prefix(prefix)
            if record["entity_id"] == entity
            and record["power_entity"] == power_entity
            and record.get("training_usable", True)
        }
        for record in self.documents.iter_prefix("appliance-cycle-"):
            if record["entity_id"] == entity:
                explicit = completion(record)
                restored["appliance-cycle-" + explicit["id"]] = explicit
        self._validate_restored_cycle_records(self.state["devices"].get(entity, {}), restored)
        return restored

    @staticmethod
    def _validate_restored_cycle_records(settings, restored):
        """Reject incomplete archives before replacing a saved profile or its resolution counts."""
        saved = settings.get("profile", {})
        if saved.get("evidence") != "manual" and saved.get("samples", 0) > len(restored):
            raise ValueError("Archived cycle evidence is incomplete. Retained profile is unchanged")
        for field, is_hourly in (("learned_profile", False), ("hourly_profile", True)):
            available = sum(
                (record.get("quality") == "hourly_estimate") == is_hourly
                for record in restored.values()
            )
            if settings.get(field, {}).get("samples", 0) > available:
                raise ValueError(
                    "Archived cycle evidence is incomplete. Retained profile is unchanged"
                )

    def _stage_sampled_cycle(self, archive, cycle, records):
        """Prepare one valid, distinct sample before writing or changing the cache."""
        try:
            statistics = archive.statistics(cycle)
        except ValueError:
            return None
        record_key, identity = archive.identity(cycle, statistics)
        if record_key in records or self.documents.exists(record_key + ".json"):
            return None
        body = archive.document(cycle, identity, statistics)
        try:
            cached = archive.cached(body)
        except ValueError:
            return None
        return record_key, cached, body

    def _require_sampled_history_source(self, entity, power_entity, synthetic):
        """Require sampled measurements from the appliance's currently linked power sensor."""
        self.member(entity)
        if type(synthetic) is not bool or not power_entity or power_entity != self.source(entity):
            raise ValueError("History must use the current Home Assistant Energy power sensor")

    def _commit_sampled_history(self, data, pair, records, extra):
        """Commit the archive and state before allowing the associated cache to advance."""
        self.commit(data, extra=extra)
        self._cycle_records[pair] = records

    def learn_history(
        self,
        entity,
        power_entity,
        rows,
        synthetic,
        now,
        *,
        sample_seconds=SAMPLE_SECONDS,
        processing_started=None,
    ):
        """Keep legacy sampled learning and its recent-observation behavior."""
        reading = SampledLearning((entity, power_entity), rows, synthetic, sample_seconds)
        self.learn_sampled(reading, now, processing_started=processing_started)

    def learn_sampled(self, reading, now, *, processing_started=None):
        """Use the first complete cycle and refine all distinct source-bound observations.

        Fine observations replace overlapping hourly estimates. Both raw views
        stay archived, and accepted tasks keep their frozen profile. Historical
        evidence never grants readiness or reports a physical execution outcome.

        now is the explicit UTC operation-entry time. processing_started is its
        process-local monotonic timestamp, captured before HTTP executor dispatch
        or at direct-call entry. Only observation admission adds elapsed work.
        """
        from .evidence import refine
        from .observed import HistoryObservation

        processing_started = monotonic() if processing_started is None else processing_started
        entity, power_entity = reading.pair
        rows, sample_seconds = reading.rows, reading.sample_seconds
        self._require_sampled_history_source(entity, power_entity, reading.synthetic)
        self._validate_daily_boundary(reading, now)
        activity = {}
        cycles = detect_cycles(rows, now, sample_seconds=sample_seconds, activity=activity)
        self.sync_sources()
        records, extra, changed = self.collect_cycles(
            entity,
            power_entity,
            cycles,
            reading.synthetic,
            hourly=sample_seconds == HOURLY_SAMPLE_SECONDS,
            rows=rows if sample_seconds == SAMPLE_SECONDS else None,
        )
        data = deepcopy(self.state)
        settings = data["devices"].setdefault(entity, {"shiftable": False})
        if reading.daily_until is not None:
            self._apply_daily_learning(data, reading, records)
            settings = data["devices"][entity]
        elif changed:
            refine(settings, list(records.values()))
        if reading.daily_until is None and sample_seconds == SAMPLE_SECONDS:
            self.observe_history(
                data,
                HistoryObservation((entity, power_entity), rows, cycles, activity),
                now,
                processing_started=processing_started,
            )
        summary = self._record_sampled_evidence(settings, reading, len(cycles))
        self._commit_sampled_history(data, (entity, power_entity), records, extra)
        if reading.daily_until is not None:
            return summary["usable_intervals"] > 0

    @staticmethod
    def _record_sampled_evidence(settings, reading, cycle_count):
        """Store the source-bound coverage for the received statistic resolution."""
        summary = history_evidence(reading.rows, cycle_count, sample_seconds=reading.sample_seconds)
        summary.update(power_entity=reading.pair[1], synthetic=reading.synthetic)
        field = (
            "hourly_history"
            if reading.sample_seconds == HOURLY_SAMPLE_SECONDS
            else "learning_history"
        )
        settings[field] = summary
        return summary

    @staticmethod
    def _validate_daily_boundary(reading, now):
        """Require a recently completed daily query."""
        deadline = reading.daily_until
        if deadline is not None and not now - timedelta(days=1) <= deadline <= now:
            raise ValueError("Invalid daily appliance history boundary")

    def _apply_daily_learning(self, data, reading, records):
        """Refit both archived and newly sampled cycles and advance the queried boundary."""
        entity, power_entity = reading.pair
        deadline = reading.daily_until
        settings = data["devices"][entity]
        progress = settings.get("daily_learning", {"power_entity": power_entity})
        key = str(reading.sample_seconds)
        if key in progress and instant(progress[key]) >= deadline:
            return
        candidate = self._raw_profile_candidate(data, entity, settings, records)
        if candidate is not None:
            data["devices"][entity] = candidate
        data["devices"][entity]["daily_learning"] = {**progress, key: deadline.isoformat()}

    def observe_history(self, data, evidence, now, *, processing_started=None):
        """Admit recent running evidence and refine its remaining curve without changing accepted work."""
        from .observed import observe

        entity, _power_entity = evidence.pair
        settings, task = data["devices"][entity], data["tasks"].get(entity)
        if processing_started is not None:
            now += timedelta(seconds=max(0, monotonic() - processing_started))
        previous_run = settings.get("observed_run")
        if not observe(settings, evidence, now):
            return
        run = settings["observed_run"]
        self._observed_profile(settings, task, run, previous_run)
        self._recognize_observed_profile(settings, run, evidence.rows, evidence.raw_power)

        self._intercept_unconfirmed_task(task)

    @staticmethod
    def _intercept_unconfirmed_task(task):
        """Block another start for observed work without fabricating authenticated feedback."""
        if not task or task["status"] not in OPEN_STATUSES:
            return
        if task["status"] != "execution_observed":
            attempt = task.get("attempt")
            if attempt and attempt["status"] in ("started", "completed"):
                return
        task.update(status="execution_observed", scheduled_start=None, plan_id=None)

    def _same_observed_run(self, settings, run, previous_run):
        """Accept a bounded timestamp correction only during additional-profile learning."""
        return previous_run and (
            run["started_at"] == previous_run["started_at"]
            or (
                settings.get("learn_additional_profile")
                and previous_run["status"] == "observed"
                and abs(instant(run["started_at"]) - instant(previous_run["started_at"]))
                <= timedelta(seconds=SAMPLE_SECONDS)
            )
        )

    def _observed_profile(self, settings, task, run, previous_run):
        """Carry a frozen profile forward only for the same observed run."""
        frozen_task = self._frozen_observed_task(settings, task)
        if self._same_observed_run(settings, run, previous_run):
            self._carry_observed_profile(run, previous_run, frozen_task)
        else:
            self._seed_observed_profile(run, settings, frozen_task)

    @staticmethod
    def _frozen_observed_task(settings, task):
        """Use frozen profiles only when a task's program or execution evidence makes them authoritative."""
        if not task or task["status"] not in OPEN_STATUSES:
            return None
        if (
            settings.get("learn_additional_profile")
            or task.get("program")
            or task.get("additional_profile")
        ):
            return task
        attempt = task.get("attempt")
        return task if attempt and attempt["status"] != "not_started" else None

    @staticmethod
    def _carry_observed_profile(run, previous_run, frozen_task):
        """Keep the recognized program during a continuation of the same measured run."""
        for key in ("profile", "additional_profile", "program"):
            if key in previous_run:
                run[key] = previous_run[key]
        if frozen_task and not run.get("program"):
            run["profile"] = deepcopy(frozen_task["profile"])

    @staticmethod
    def _seed_observed_profile(run, settings, frozen_task):
        """Start from exact accepted work when available, otherwise use the current learned settings."""
        source = frozen_task if frozen_task is not None else settings
        if frozen_task:
            run["profile"] = deepcopy(frozen_task["profile"])
        if source.get("program"):
            run["program"] = source["program"]
        elif source.get("additional_profile") and run.get("profile"):
            run["additional_profile"] = deepcopy(source["additional_profile"])

    def _recognize_observed_profile(self, settings, run, rows, raw_power):
        """Install a recognized program only when additional-profile learning is enabled."""
        from .programs import CycleProgram, recognize

        if settings.get("learn_additional_profile") and run.get("additional_profile"):
            program = recognize(run, rows, raw_power)
            if program:
                run["program"] = program
                additional = run.pop("additional_profile")
                if program == CycleProgram.ADDITIONAL:
                    run["profile"] = additional

    @staticmethod
    def _irregular_profile_phases(*profiles):
        """Count variable phases only for profiles included in the projection."""
        return sum(
            len(profile["power_w"])
            for profile in profiles
            if profile and profile.get("phase_durations_seconds") is not None
        )

    def _raw_projection_phase_count(self, projected, data):
        """Count retained and frozen irregular phases against the same active-device budget."""
        active = {row["entity_id"] for row in self.consumers.selected}
        return sum(
            self._irregular_profile_phases(
                device.get("profile"),
                device.get("learned_profile"),
                device.get("additional_profile"),
                device.get("observed_run", {}).get("profile"),
                device.get("observed_run", {}).get("additional_profile"),
            )
            for identity, device in projected.items()
            if identity in active
        ) + sum(
            self._irregular_profile_phases(task["profile"], task.get("additional_profile"))
            for identity, task in data["tasks"].items()
            if identity in active
        )

    def _validate_raw_profile_projection(self, data, entity, candidate):
        """Check the refined profile against phase and encoded projection limits before installation."""
        import json

        from .model import MAX_PROFILE_STEPS, MAX_VARIABLE_PROFILE_STEPS

        projected = {**data["devices"], entity: candidate}
        projected_phases = self._raw_projection_phase_count(projected, data)
        if projected_phases > MAX_PROJECTED_IRREGULAR_PHASES:
            raise ValueError("Cycle profile exceeds bounded phase complexity")
        projected_bytes = len(
            json.dumps(self._projection({**data, "devices": projected}), allow_nan=False).encode()
        )
        if projected_bytes > MAX_APPLIANCE_PROJECTION_BYTES - RAW_PROJECTION_RESERVE_BYTES:
            raise ValueError("Cycle profile exceeds bounded phase complexity")
        if (
            len(candidate.get("learned_profile", {}).get("power_w", ()))
            > MAX_VARIABLE_PROFILE_STEPS - MAX_PROFILE_STEPS
        ):
            raise ValueError("Cycle profile exceeds bounded phase complexity")

    def _raw_profile_candidate(self, data, entity, settings, records):
        """Refine a draft without installing it until the phase budget passes."""
        from .evidence import refine

        candidate = deepcopy(settings)
        try:
            refine(candidate, list(records.values()))
            self._validate_raw_profile_projection(data, entity, candidate)
        except ValueError as error:
            if str(error) != "Cycle profile exceeds bounded phase complexity":
                raise
            return None
        return candidate

    def _admit_raw_cycle(self, data, records, record):
        """Install the refined profile only if its projected phases and bytes fit."""
        if not record["training_usable"]:
            return records
        candidate_records = {**records, "appliance-raw-" + record["id"]: dict(record)}
        entity = record["entity_id"]
        candidate = self._raw_profile_candidate(
            data, entity, data["devices"][entity], candidate_records
        )
        if candidate is None:
            record.update(training_usable=False, rejection="complexity_limited")
            return records
        data["devices"][entity] = candidate
        return candidate_records

    def _collect_raw_records(self, data, records, archive, result):
        """Stage original frames and admit conserved runs before one atomic commit."""
        body = archive.source
        extra = []
        visible = []
        for cycle in result["runs"]:
            records, record, key = self._retain_raw_cycle(data, records, archive, cycle)
            if key is not None:
                extra.append((key, record))
            result["status"] = _raw_record_status(record, archived=key is None) or result["status"]
            parts = (
                cycle.get("ordinary_parts", ())
                if record.get("rejection") == "complexity_limited"
                else ()
            )
            records, admitted, writes = self._retain_ordinary_parts(data, records, archive, parts)
            extra.extend(writes)
            visible.extend(admitted or [cycle])
        result["runs"] = visible
        if extra:
            extra.insert(0, (archive.frame, body))
        return records, extra

    def _retain_ordinary_parts(self, data, records, archive, parts):
        """Keep independently admitted ordinary boundaries and their staged writes."""
        admitted, writes = [], []
        for part in parts:
            records, record, key = self._retain_raw_cycle(data, records, archive, part)
            if key is not None:
                writes.append((key, record))
            if record["training_usable"]:
                admitted.append(part)
        return records, admitted, writes

    def _retain_raw_cycle(self, data, records, archive, cycle):
        """Return the record and a write key only for a newly evaluated identity."""
        identity, followed = archive.cycle_identity(cycle)
        key = "appliance-raw-" + identity + ".json"
        if self.documents.exists(key):
            return records, self.documents.read(key), None
        record = archive.record(cycle, identity, followed)
        return self._admit_raw_cycle(data, records, record), record, key

    def _filter_raw_observations(self, result, coverage):
        """Require continuous reports before interpreting recent running or completed motion."""
        from .report_coverage import covers, covers_cycle

        if result["running"] and not covers(
            coverage,
            instant(result["running"]["started_at"]) - timedelta(minutes=30),
            instant(result["running"]["observed_until"]),
        ):
            result["running"] = None
            result["status"] = "not_observed"
        result["observed_cycles"] = [
            cycle
            for cycle in result["observed_cycles"]
            if covers_cycle(coverage, instant(cycle["started_at"]), instant(cycle["completed_at"]))
        ]

    def _project_raw_history(self, settings, power_entity, body, result):
        """Retain visible original curves and their exact admitted run boundaries."""
        settings["raw_history"] = {
            "power_entity": power_entity,
            "start": body["start"],
            "end": body["end"],
            "limited": body["limited"],
            "synthetic": body["synthetic"],
            "status": result["status"],
            "power_curve": result["power_curve"],
            "energy_curve": result["energy_curve"],
            "cycle_started_at": result["running"]["started_at"]
            if result["running"]
            else result["runs"][-1]["started_at"]
            if result["runs"]
            else None,
            "cycle_completed_at": result["runs"][-1]["completed_at"] if result["runs"] else None,
        }
        if result["running"]:
            settings["raw_history"]["cycle_completed_at"] = None
        settings["raw_history"]["curve_revision"] = digest(settings["raw_history"])

    def _validate_raw_history_capture(self, body, now):
        """Require a bounded, fresh Recorder response from the current power sensor."""
        import json

        from .raw import MAX_RAW_BODY_BYTES

        entity, power_entity = body["entity_id"], body["power_entity"]
        self.member(entity)
        if not power_entity or power_entity != self.source(entity):
            raise ValueError("History must use the current Home Assistant Energy power sensor")
        if len(json.dumps(body, allow_nan=False).encode()) > MAX_RAW_BODY_BYTES:
            raise ValueError("Raw appliance history exceeds bounded response size")
        end = instant(body["end"])
        if not end <= now or now - end > timedelta(seconds=2 * SAMPLE_SECONDS):
            raise ValueError("Raw appliance history capture is stale or future dated")
        return entity, power_entity, end

    def _pause_history(self, pair, records, synthetic):
        """Reuse chronological evidence through duplicate captures for this exact meter."""
        from .pauses import PauseHistory

        existing = self._pause_histories.get(pair)
        if existing and existing[0].keys() == records.keys() and existing[1].synthetic == synthetic:
            return existing[1]
        history = PauseHistory(tuple(records.values()), synthetic)
        self._pause_histories[pair] = records, history
        return history

    def learn_raw_history(self, body, now, *, processing_started=None):
        """Atomically retain original Recorder frames, conserved cycles and bounded current curves.

        Capture-age validation uses the explicit UTC operation-entry now. Running
        observation admission additionally includes monotonic elapsed executor,
        archive and refinement work. Expiring running evidence cannot discard
        the accepted curve or conserved training history. Direct callers start
        timing here unless the HTTP owner supplied processing_started.
        """
        from .evidence import refine
        from .observed import HistoryObservation
        from .raw import analyze
        from .report_coverage import advance

        processing_started = monotonic() if processing_started is None else processing_started
        entity, power_entity, end = self._validate_raw_history_capture(body, now)
        records, _, changed = self.collect_cycles(entity, power_entity, (), body["synthetic"])
        pair = (entity, power_entity)
        pause_history = self._pause_history(pair, records, body["synthetic"])
        self.sync_sources()
        data = deepcopy(self.state)
        settings = data["devices"].setdefault(entity, {"shiftable": False})
        previous_capture = settings.get("report_coverage", {}).get("captured_at")
        coverage = advance(
            settings.get("report_coverage"), body, continuous=pair in self._report_pairs
        )
        settings["report_coverage"] = coverage
        result = analyze(body, pause_history=pause_history, coverage=coverage)
        if changed and not body.get("observation_only"):
            refine(settings, list(records.values()))
        archive = cycle_archive.RecorderArchive.from_capture(body, result, coverage)
        records, extra = self._collect_raw_records(data, records, archive, result)
        if body.get("observation_only"):
            # Admit and archive the evidence now. The daily task installs the new model.
            data["devices"][entity] = settings
        settings = data["devices"][entity]
        self._filter_raw_observations(result, coverage)
        self._project_raw_history(settings, power_entity, body, result)
        observed_until = instant(
            result["running"]["observed_until"] if result["running"] else result["observed_until"]
        )
        cycles = [
            (instant(cycle["started_at"]), instant(cycle["completed_at"]), ())
            for cycle in result["observed_cycles"]
        ]
        evidence = HistoryObservation(
            pair,
            [],
            cycles,
            {"running": result["running"], "quiet": result["quiet"]},
            observed_until=observed_until,
            raw_power=result["power_curve"],
        )
        self.observe_history(data, evidence, now, processing_started=processing_started)
        self.commit(data, extra=extra)
        if previous_capture is None or end > instant(previous_capture):
            self._report_pairs.add(pair)
        self._cycle_records[(entity, power_entity)] = records

    def observed(self, entity):
        """Return unresolved source-bound measurement evidence."""
        return observed_run(self.state, self.consumers.options, entity)

    def set_deadline(self, entity, deadline, now):
        """Persist a dashboard's draft deadline without submitting or changing an accepted task."""
        self.member(entity)
        settings = self.state["devices"].get(entity, {})
        if not settings.get("shiftable"):
            raise ValueError("Enable shifting first")
        task = self.state["tasks"].get(entity)
        if task and task["status"] in OPEN_STATUSES:
            raise ValueError("Resolve the open task before changing its deadline")
        if deadline.utcoffset() is None or not now < deadline <= now + timedelta(
            days=MAX_TASK_WINDOW_DAYS
        ):
            raise ValueError("Finish-before deadline must be in the next seven days")
        data = deepcopy(self.state)
        data["devices"][entity]["finish_before"] = deadline.isoformat()
        for key in ("finish_date", "finish_time", "finish_time_zone"):
            data["devices"][entity].pop(key, None)
        self.commit(data)

    def set_deadline_field(self, entity, field, value, time_zone, now):
        """Persist independent local date/time input. Only a complete valid future draft enables readiness."""
        self.member(entity)
        settings = self.state["devices"].get(entity, {})
        task = self.state["tasks"].get(entity)
        if not settings.get("shiftable") or (task and task["status"] in OPEN_STATUSES):
            raise ValueError("Enable shifting and resolve the open task before editing")
        parsed, zone = self._parse_deadline_field(field, value, time_zone)
        data = deepcopy(self.state)
        changed = data["devices"][entity]
        if settings.get("finish_before"):
            previous = instant(settings["finish_before"]).astimezone(zone)
            changed.setdefault("finish_date", previous.date().isoformat())
            changed.setdefault("finish_time", previous.time().isoformat())
        changed["finish_" + field] = parsed.isoformat()
        changed["finish_time_zone"] = time_zone
        changed["finish_before"] = self._resolve_deadline_fields(changed, zone, now)
        self.commit(data)

    @staticmethod
    def _parse_deadline_field(field, value, time_zone):
        """Decode local input without guessing an offset or accepting an unknown zone."""
        if (
            field not in ("date", "time")
            or not isinstance(value, str)
            or not isinstance(time_zone, str)
        ):
            raise ValueError("Invalid deadline field")
        try:
            zone = ZoneInfo(time_zone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Invalid deadline timezone") from None
        parsed = date.fromisoformat(value) if field == "date" else time.fromisoformat(value)
        if field == "time" and parsed.tzinfo is not None:
            raise ValueError("Use local time without an offset")
        return parsed, zone

    @staticmethod
    def _resolve_deadline_fields(settings, zone, now):
        """Select the first in-range occurrence of a complete local date and time."""
        if not settings.get("finish_date") or not settings.get("finish_time"):
            return None
        local = datetime.combine(
            date.fromisoformat(settings["finish_date"]),
            time.fromisoformat(settings["finish_time"]),
            zone,
        )
        # Repeated hours may have two candidates. Spring gaps have no round-tripping candidate.
        for fold in (0, 1):
            candidate = local.replace(fold=fold).astimezone(UTC)
            if candidate.astimezone(zone).replace(tzinfo=None) == local.replace(
                tzinfo=None
            ) and now < candidate <= now + timedelta(days=MAX_TASK_WINDOW_DAYS):
                return candidate.isoformat()
        return None

    def record_cycle(self, entity, cycle_id, started_at, completed_at, points, *, synthetic=False):
        """Learn one explicitly completed measured cycle once. Never treat an idle pause as completion."""
        self.member(entity)
        if not _correlation_id(cycle_id):
            raise ValueError("A stable completed cycle identity is required")
        if not isinstance(points, list) or len(points) > MAX_CYCLE_OBSERVATIONS:
            raise ValueError("Too many cycle observations")
        key = "appliance-cycle-" + digest([entity, cycle_id]) + ".json"
        body = {
            "entity_id": entity,
            "cycle_id": cycle_id,
            "started_at": started_at.isoformat(),
            "completed_at": completed_at.isoformat(),
            "points": points,
            "synthetic": synthetic,
        }
        if self._known_completed_cycle(key, body):
            return
        learned = learn_cycle(points, started_at, completed_at, synthetic=synthetic)
        self._install_completed_cycle(key, body, learned)

    def _known_completed_cycle(self, key, body):
        """Permit exact retries without replacing original evidence."""
        if not self.documents.exists(key):
            return False
        if self.documents.read(key) != body:
            raise ValueError("Completed cycle identity reused with different evidence")
        return True

    def _install_completed_cycle(self, key, body, learned):
        """Commit explicit evidence and its model before refreshing the source cache."""
        from .evidence import completion, refine

        self.sync_sources()
        entity = body["entity_id"]
        power_entity = self.source(entity)
        records, _, _ = self.collect_cycles(entity, power_entity, (), body["synthetic"])
        explicit = completion(body)
        explicit["_profile"] = learned
        records["appliance-cycle-" + explicit["id"]] = explicit
        data = deepcopy(self.state)
        settings = data["devices"].setdefault(entity, {"shiftable": False})
        refine(settings, list(records.values()))
        self.commit(data, extra=((key, body),))
        for pair in tuple(self._cycle_records):
            if pair[0] == entity:
                self._cycle_records.pop(pair)
        self._cycle_records[(entity, power_entity)] = records

    def submit(self, entity, request_id, ready_at, deadline, now, *, program=None):
        """Accept explicit readiness and freeze the selected or initial default profile."""
        from .programs import CycleProgram

        self.member(entity)
        request_key, request = self._readiness_request(
            entity, request_id, (ready_at, deadline), program
        )
        program = request.get("program")
        if self.documents.exists(request_key):
            saved = self.documents.read(request_key)
            if saved["request"] != request:
                raise ValueError("Readiness identity reused with different times or program")
            return self.documents.read("appliance-task-" + saved["task_id"] + ".json")
        settings = self._validate_new_readiness(entity, ready_at, deadline, now)
        additional = settings.get("additional_profile")
        if program == CycleProgram.ADDITIONAL and not additional:
            raise ValueError("No additional program has been learned for this appliance")
        task = {
            **request,
            "id": str(uuid4()),
            "status": "pending",
            "profile": additional if program == CycleProgram.ADDITIONAL else settings["profile"],
            **({"additional_profile": additional} if additional and program is None else {}),
            "attempt": None,
            "events": [],
            "scheduled_start": None,
            "plan_id": None,
        }
        ApplianceWork(task["id"], entity, ready_at, deadline, profile(task["profile"]))
        data = deepcopy(self.state)
        data["tasks"][entity] = task
        self.commit(data, extra=((request_key, {"request": request, "task_id": task["id"]}),))
        return task

    @staticmethod
    def _readiness_request(entity, request_id, window, program):
        """Normalize the caller's request before checking the durable idempotency identity."""
        from .programs import CycleProgram

        if program is not None:
            try:
                program = CycleProgram(program)
            except ValueError as error:
                raise ValueError("Choose the default or additional program") from error
        if not _correlation_id(request_id):
            raise ValueError("A stable readiness request identity is required")
        request_key = "appliance-request-" + digest([entity, request_id]) + ".json"
        ready_at, deadline = window
        request = {
            "entity_id": entity,
            "request_id": request_id,
            "ready_at": ready_at.isoformat(),
            "deadline": deadline.isoformat(),
            **({"program": program} if program else {}),
        }
        return request_key, request

    def _validate_new_readiness(self, entity, ready_at, deadline, now):
        """Check a new request against current permissions, activity and unresolved work."""
        settings = self.state["devices"].get(entity, {})
        if not settings.get("shiftable") or not settings.get("profile"):
            raise ValueError(
                "Enable shifting and wait for automatic learning or save a manual cycle profile first"
            )
        if ready_at > deadline or not _available_deadline(deadline, now):
            raise ValueError("Finish-before deadline must be in the next seven days")
        if self.observed(entity):
            raise ValueError(
                "Appliance activity is unresolved. Wait for quiet measurements before submitting readiness"
            )
        old = self.state["tasks"].get(entity)
        if old and old["status"] in OPEN_STATUSES:
            raise ValueError("This appliance already has an unresolved task")
        return settings

    def _planning_member(self, entity):
        """Keep a removed Energy source from read-only planning and scheduled starts."""
        try:
            self.member(entity)
        except ValueError:
            return False
        return True

    def _pending_work(self, now, island_start_entities=None):
        """Yield admitted task work with unresolved activity already represented elsewhere."""
        for entity, task in self.state["tasks"].items():
            if task["status"] == "execution_observed":
                continue
            if self.observed(entity) and not task["attempt"]:
                continue
            if task["status"] not in OPEN_STATUSES:
                continue
            if self._planning_member(entity) and self._cycle_admitted(
                entity, island_start_entities
            ):
                yield self._task_work(entity, task, now)

    def _collect_planning_work(self, snapshot, now, excluded_entities):
        """Collect admitted pending tasks and preserve the energy of observed cycles."""
        intervals = snapshot.problem.intervals
        permissions = snapshot.island_start_entities if snapshot.island_mode else None
        windows, entities = [], set(excluded_entities)
        for work in self._pending_work(now, permissions):
            starts = candidates(work, intervals)
            if starts:
                last = max(starts) + timedelta(seconds=work.profile.duration_seconds)
                windows.append(phase_grid.PhaseWindow(work, min(starts), last, starts))
                entities.add(work.entity_id)
        for observed in self._unrepresented_observed_work(entities, now):
            origins = (observed.fixed_start,)
            windows.append(
                phase_grid.PhaseWindow(observed, observed.fixed_start, observed.deadline, origins)
            )
            entities.add(observed.entity_id)
        return windows, entities

    def _cycle_admitted(self, entity, island_start_entities):
        """Admit any on-grid work, restricting island mode to opted-in or running devices."""
        return (
            island_start_entities is None
            or entity in island_start_entities
            or self._confirmed_cycle_start(entity)
        )

    def _confirmed_cycle_start(self, entity):
        """Keep measured or explicitly confirmed runs, never a claim for a future start."""
        observed = self.observed(entity)
        attempt = self.state["tasks"].get(entity, {}).get("attempt") or {}
        return bool(attempt.get("started_at") or (observed and observed["status"] == "observed"))

    def _task_work(self, entity, task, now):
        """Freeze eligible task work and prefer the confirmed start and program evidence."""
        from .observed import work as observed_work
        from .programs import CycleProgram

        run = self.observed(entity)
        observed = observed_work(entity, run, now) if run and run["status"] == "observed" else None
        fixed = _task_start(task["attempt"], observed)
        detected_additional = (
            observed and not task.get("program") and run.get("program") == CycleProgram.ADDITIONAL
        )
        return ApplianceWork(
            task["id"],
            entity,
            instant(task["ready_at"]),
            instant(task["deadline"]),
            observed.profile if detected_additional else profile(task["profile"]),
            fixed,
        )

    def _unrepresented_observed_work(self, entities, now):
        """Yield active observed cycles whose meter is not already represented."""
        from .observed import work as observed_work

        for entity in self.state["devices"]:
            if entity in entities:
                continue
            run = self.observed(entity)
            if not run or run["status"] != "observed":
                continue
            if not self._planning_member(entity):
                continue
            observed = observed_work(entity, run, now)
            if observed:
                yield observed

    def _record_unavailable_forecasts(self, boundary, demand, shared_entities):
        """Record a shared failure unless only specialist forecast evidence is missing."""
        self.issue_reason = None
        result = self.consumers.result or {}
        shared_forecasts = planning_load.current_forecasts(result, shared_entities, self.consumers)
        if shared_forecasts is None:
            if shared_entities:
                self.issue_reason = APPLIANCE_FORECAST_BOUNDARY_UNAVAILABLE
                return
            if (
                result.get("devices")
                or result.get("separated_entities")
                or result.get("configuration_version", self.consumers.version)
                != self.consumers.version
            ):
                self.issue_reason = APPLIANCE_FORECAST_BOUNDARY_UNAVAILABLE
                return
            shared_forecasts = {}
        try:
            replacement = planning_load.Replacement.from_work(shared_entities, (), ())
            planning_load.components(
                result,
                boundary,
                replacement,
                live=planning_load.use_live_components(demand),
                unseparated_entities=tuple(
                    sorted(
                        {row["entity_id"] for row in self.consumers.selected}
                        - shared_forecasts.keys()
                    )
                ),
            )
        except (ValueError, KeyError):
            self.issue_reason = APPLIANCE_FORECAST_BOUNDARY_UNAVAILABLE

    def _prepare_forecast_components(self, boundary, demand, replacement, excluded_entities):
        """Require complete coverage and classify missing specialist evidence separately."""
        result = self.consumers.result or {}
        forecasts = planning_load.current_forecasts(result, replacement.entities, self.consumers)
        issue = "Appliance forecasts not ready. Retaining household forecast"
        if forecasts is not None:
            unseparated = tuple(
                sorted({row["entity_id"] for row in self.consumers.selected} - forecasts.keys())
            )
            try:
                return planning_load.components(
                    result,
                    boundary,
                    replacement,
                    live=planning_load.use_live_components(demand),
                    unseparated_entities=unseparated,
                )
            except (ValueError, KeyError):
                issue = "Appliance forecast boundary unavailable. Retaining household forecast"

        self._record_unavailable_forecasts(
            boundary, demand, replacement.entities - set(excluded_entities)
        )
        self.issue = issue
        return None

    def prepare(self, snapshot, demand, now, *, excluded_entities=(), replacement_windows=()):
        """Replace controlled baselines and refine task windows for physical peaks.

        Args:
            snapshot: Frozen installation inputs with AC interval energy in kWh.
            demand: Current demand model used to choose matching component forecasts.
            now: Aware calculation time used to check forecast freshness.
            excluded_entities: Meters replaced by separately modeled service even
                without an appliance task.
            replacement_windows: Tuples of (entity_id, left, right), with aware
                datetimes delimiting service replacement. Excluded meters without
                a task use these windows, defaulting to the full planning horizon.

        Returns:
            A copied snapshot with refined task intervals and load_components
            retaining original and remaining AC kWh. A task replaces a proportional
            expected share within its ready/deadline window, capped by remaining
            cycle energy. Other expectation remains. Original demand_evidence is
            retained and matching forecasts are copied into appliance_evidence.

        Side Effects:
            Clears self.issue on valid preparation. Missing or incompatible device
            forecasts set a not-ready issue. Expired, incomplete or invalid coverage
            sets a boundary-unavailable issue. Both retain the original household
            problem and update only the appliance revision. Unsupported problem
            types return unchanged. No task is started or persisted here.
        """
        if not isinstance(snapshot.problem, InstallationProblem):
            return snapshot
        problem = snapshot.problem
        self.issue = None
        self.issue_reason = None
        self._phase_limited_entities = set()
        task_windows, entities = self._collect_planning_work(snapshot, now, excluded_entities)
        if not task_windows and not entities and not self.consumers.selected:
            return replace(snapshot, appliance_revision=self.planning_revision)
        task_windows, uniform_boundaries, self._phase_limited_entities = phase_grid.admit_windows(
            problem.intervals, task_windows
        )
        entities.difference_update(self._phase_limited_entities.difference(excluded_entities))
        works = [window.work for window in task_windows]
        boundary = planning_load.ForecastBoundary.from_intervals(
            problem.intervals, now, getattr(self.consumers, "checked_at", None)
        )
        replacement = planning_load.Replacement.from_work(entities, works, replacement_windows)
        load = self._prepare_forecast_components(boundary, demand, replacement, excluded_entities)
        if load is None:
            return replace(snapshot, appliance_revision=self.planning_revision)

        components, baseline_parts = load
        try:
            grid = phase_grid.refine_intervals(
                problem.intervals, components, uniform_boundaries, task_windows
            )
            refined = phase_grid.compose_problem(problem, grid, works, components)
        except (ValueError, KeyError):
            self.issue = "Appliance forecast boundary unavailable. Retaining household forecast"
            self.issue_reason = APPLIANCE_FORECAST_BOUNDARY_UNAVAILABLE
            return replace(snapshot, appliance_revision=self.planning_revision)
        self.issue = None
        self.issue_reason = None
        # appliance_evidence copies baseline inputs. Keep the original demand archive references.
        return replace(
            snapshot,
            problem=refined,
            appliance_revision=self.planning_revision,
            appliance_evidence=tuple(deepcopy(baseline_parts)),
            load_components=tuple(components),
        )

    def accept_plan(self, document):
        """Retain a validated schedule. No start attempt is authorized just by calculating it."""
        data = deepcopy(self.state)
        rows = {row["task_id"]: row for row in document.get("appliance_schedule", [])}
        for task in data["tasks"].values():
            if task["status"] == "execution_observed" or self.observed(task["entity_id"]):
                continue
            if task["status"] not in OPEN_STATUSES:
                continue
            self._apply_schedule(task, rows.get(task["id"]), document)
        self.commit(data)

    def _apply_schedule(self, task, row, document):
        """Carry active attempts unchanged and update only the validated plan association."""
        if task["attempt"] and task["attempt"]["status"] != "not_started":
            if row:
                task["plan_id"] = document["plan_id"]
            return
        if row:
            task.update(
                status="scheduled", scheduled_start=row["start"], plan_id=document["plan_id"]
            )
        else:
            task.update(
                status="forecast_not_ready"
                if self.issue or task["entity_id"] in self._phase_limited_entities
                else "deadline_not_achievable",
                scheduled_start=None,
                plan_id=None,
            )

    @staticmethod
    def _expire_start_attempt(task, now):
        """Mark an expired requested or claimed start uncertain and retain observed execution."""
        attempt = task["attempt"]
        if (
            attempt
            and attempt["status"] in ("requested", "claimed")
            and now >= instant(attempt["expires_at"])
        ):
            attempt["status"] = "unknown"
            if task["status"] != "execution_observed":
                task["status"] = "start_not_confirmed"

    def tick(self, now, enabled, plan):
        """Expire unconfirmed attempts durably and issue only still-valid scheduled requests."""
        data = deepcopy(self.state)
        authority = start_authority.StartAuthority(now, enabled, plan)
        for entity, task in data["tasks"].items():
            if task["status"] == "cancelled":
                continue
            self._expire_start_attempt(task, now)
            schedule = self._due_start(entity, task, authority)
            if schedule is not None:
                self._issue_start_attempt(task, now, *schedule)
        self.commit(data)

    def _due_start(self, entity, task, authority):
        """Admit a due schedule from the current plan and eligible sensor binding."""
        if self.observed(entity) or task["status"] != "scheduled":
            return None
        if not authority.enabled or not authority.plan or self.issue:
            return None
        if not self._planning_member(entity):
            return None
        return authority.due_window(task, instant(task["scheduled_start"]))

    @staticmethod
    def _issue_start_attempt(task, now, start, plan_valid_until):
        """Respect the physical finish deadline and cap the lease by plan validity."""
        latest = instant(task["deadline"]) - timedelta(
            seconds=profile(task["profile"]).duration_seconds + DURATION_ALLOWANCE_SECONDS
        )
        expires = min(now + timedelta(seconds=CONFIRMATION_SECONDS), latest, plan_valid_until)
        if now >= expires:
            task.update(status="deadline_not_achievable", scheduled_start=None)
            return
        attempt = {
            "id": str(uuid4()),
            "status": "requested",
            "start": start.isoformat(),
            "expires_at": expires.isoformat(),
            "issued_at": now.isoformat(),
        }
        task.update(attempt=attempt, status="requested")

    def claim(self, entity, task_id, attempt_id, authority: start_authority.StartAuthority):
        """Claim once and return the effective lease deadline for admission after response delivery."""
        task = self.match(entity, task_id, attempt_id)
        self.member(entity)
        expires_at = self._claim_deadline(entity, task, authority)
        data = deepcopy(self.state)
        data["tasks"][entity]["attempt"]["status"] = "claimed"
        self.commit(data)
        return {
            "authorized": True,
            "task_id": task_id,
            "attempt_id": attempt_id,
            "expires_at": expires_at.isoformat(),
        }

    def _claim_deadline(self, entity, task, authority):
        """Validate the single-use command against both leases without mutating its authority."""
        error = "Start request expired, superseded, paused or already claimed"
        if not authority.plan:
            raise ValueError(error)
        attempt = task["attempt"]
        expires_at = authority.expires(attempt)
        if task["status"] in ("cancelled", "execution_observed"):
            raise ValueError(error)
        if self.observed(entity) or self.issue or not authority.enabled:
            raise ValueError(error)
        if self._attempt_expired(task, authority, expires_at):
            raise ValueError(error)
        return expires_at

    @staticmethod
    def _attempt_expired(task, authority, expires_at):
        """Reject an already consumed lease even when its plan remains current."""
        return (
            not authority.owns(task)
            or authority.now >= expires_at
            or task["attempt"]["status"] != "requested"
        )

    def cancel_task(self, entity, task_id):
        """Withdraw planning at any stage. Retain physical evidence and leave equipment decisions to HA."""
        task = self.state["tasks"].get(entity)
        if not task or task["id"] != task_id:
            raise ValueError("Unknown appliance task")
        if task["status"] == "cancelled":
            return task
        if task["status"] == "completed":
            raise ValueError("Completed work cannot be cancelled")
        data = deepcopy(self.state)
        data["tasks"][entity].update(status="cancelled", scheduled_start=None, plan_id=None)
        self.commit(data)
        return data["tasks"][entity]

    def match(self, entity, task_id, attempt_id, *, archived=False):
        """Return exactly correlated current work or an explicitly allowed cancelled archive.

        Args:
            entity: Energy entity that owns the task.
            task_id: Exact task identity supplied with the observation or claim.
            attempt_id: Exact physical start-attempt identity.
            archived: Allow a cancelled task's durable record when current work
                has a different identity. The returned record may be historical.
                It must never be treated as the current planning task. Claims
                deliberately use the default current-task-only lookup.

        Raises:
            ValueError: An identity is malformed or no exact source/task/attempt matches.
        """
        if not all(_correlation_id(value) for value in (task_id, attempt_id)):
            raise ValueError("Invalid task/attempt identity")
        task = self.state["tasks"].get(entity)
        if archived and not _matches_task(task, task_id):
            task = self._cancelled_task_archive(entity, task_id)
        if not _matches_attempt(task, task_id, attempt_id):
            raise ValueError("Unknown or stale appliance task/attempt")
        return task

    def _cancelled_task_archive(self, entity, task_id):
        """Return a superseded task only when the exact owner and cancelled status match."""
        key = "appliance-task-" + task_id + ".json"
        task = self.documents.read(key) if self.documents.exists(key) else None
        if task and (task.get("entity_id") != entity or task.get("status") != "cancelled"):
            task = None
        return task

    def feedback(self, entity, task_id, attempt_id, event, at, now, *, cancelled=False):
        """Accept physical outcomes idempotently without reopening cancelled planning.

        An automatic retry still requires confirmed nonexecution. Exact feedback
        for superseded cancelled work updates only its canonical historical task
        and an immutable feedback snapshot in one transaction. It does not change
        self.state or the replacement task's planner revision. The returned task
        may therefore differ from current planning work.
        """
        task = self.match(entity, task_id, attempt_id, archived=True)
        evidence = {
            "attempt_id": attempt_id,
            "event": event,
            "at": at.isoformat(),
            "cancelled": cancelled,
        }
        if evidence in task["events"]:
            return task
        self._validate_feedback(task, evidence, at, now)
        data = deepcopy(self.state)
        historical = self.state["tasks"].get(entity, {}).get("id") != task_id
        changed = deepcopy(task) if historical else data["tasks"][entity]
        self._apply_feedback(changed, evidence, task["status"])
        if historical:
            self._commit_archived_feedback(task_id, evidence, changed)
        else:
            self.commit(data)
        return changed

    @staticmethod
    def _validate_feedback(task, evidence, at, now):
        """Allow only chronological, bounded and compatible physical transitions."""
        attempt = task["attempt"]
        event, cancelled = evidence["event"], evidence["cancelled"]
        if event not in ("started", "not_started", "completed") or type(cancelled) is not bool:
            raise ValueError("Unsupported execution feedback")
        if at > now + timedelta(seconds=1) or at < instant(attempt["issued_at"]):
            raise ValueError("Execution feedback has an invalid event time")
        if len(task["events"]) >= MAX_FEEDBACK_EVENTS:
            raise ValueError("Too many execution events")
        status = attempt["status"]
        if event == "started" and status not in ("requested", "claimed", "unknown"):
            raise ValueError("Start feedback contradicts execution state")
        if event == "not_started" and (
            not cancelled or status not in ("requested", "claimed", "unknown")
        ):
            raise ValueError("Confirm that this attempt cannot execute later")
        if event == "completed" and (status != "started" or at < instant(attempt["started_at"])):
            raise ValueError("Completion requires confirmed actual start")

    @staticmethod
    def _apply_feedback(changed, evidence, previous_status):
        """Record accepted outcomes while retaining an existing observation or cancellation fence."""
        event = evidence["event"]
        changed["events"].append(evidence)
        changed["attempt"]["status"] = event
        if event == "started":
            changed["attempt"]["started_at"] = evidence["at"]
            changed["status"] = "running"
        elif event == "completed":
            changed["attempt"]["completed_at"] = evidence["at"]
            changed["status"] = "completed"
        else:
            changed.update(status="pending", scheduled_start=None, plan_id=None)
        if previous_status in ("cancelled", "execution_observed"):
            changed["status"] = previous_status

    def _commit_archived_feedback(self, task_id, evidence, changed):
        """Commit the historical projection and immutable evidence in the same transaction."""
        with self.documents.transaction():
            self.documents.write(
                "appliance-feedback-" + digest([task_id, evidence]) + ".json", changed
            )
            self.documents.write("appliance-task-" + task_id + ".json", changed)

    def document(self, now=None, enabled=False, plan=None, *, raw_entity=None):
        """Expose current work and learned profile evidence. Archived transitions remain in the database."""
        return self._projection(self.state, now, enabled, plan, raw_entity=raw_entity)

    def _projection(self, state, now=None, enabled=False, plan=None, *, raw_entity=None):
        """Project a candidate while retaining the current version and source admission."""
        return self.read_view().document(
            now, enabled, plan, raw_entity=raw_entity, projection=state
        )

    def initial_history_progress(self, excluded):
        """Count the initial hourly and fine scans of eligible measured cycle devices."""
        from .history import HistoryPhase

        view = self.read_view()
        entities = tuple(
            row["entity_id"]
            for row in view.selected
            if row["entity_id"] not in excluded
            and not row.get("weather_sensitive")
            and appliance_source(view.options, row["entity_id"])
        )
        completed = 0
        for entity in entities:
            settings = view.state["devices"].get(entity, {})
            hourly = settings.get("history_import", {}).get("phase")
            fine = settings.get("fine_import", {}).get("phase")
            completed += (
                2
                if hourly == HistoryPhase.UNAVAILABLE
                else int(hourly == HistoryPhase.COMPLETE)
                + int(fine in (HistoryPhase.COMPLETE, HistoryPhase.UNAVAILABLE))
            )
        return completed, len(entities) * 2

    def read_view(self):
        """Borrow committed copy-on-write state and the current consumer source binding."""
        return ApplianceView(
            self.state,
            self.consumers.selected,
            self.consumers.options,
            self.issue,
            frozenset(self._phase_limited_entities),
        )


def appliance_source(options, entity):
    """Bind learning to the authoritative Energy energy/power pair."""
    option = next((row for row in options if row["entity_id"] == entity), {})
    return option.get("power_entity")


def observed_run(state, options, entity):
    """Return unresolved source-bound measured running evidence, independently of task feedback."""
    run = state["devices"].get(entity, {}).get("observed_run")
    return (
        run
        if run
        and run["status"] not in ("complete", "idle")
        and run["power_entity"] == appliance_source(options, entity)
        else None
    )


def _history_evidence(settings, history_request):
    """Project Recorder work and the age weighting shown with retained profiles."""
    half_life = (
        RECENCY_HALF_LIFE_DAYS
        if "learning_weight" in settings or "hourly_weight" in settings
        else None
    )
    return {
        "history_request": history_request(settings),
        "fine_history_request": history_request(settings, resolution="5minute"),
        "learning_half_life_days": half_life,
    }


@dataclass(frozen=True, eq=False)
class ApplianceView:
    """Read-only projection inputs. The service replaces accepted state instead of editing it."""

    state: dict
    selected: tuple
    options: tuple
    issue: str | None
    phase_limited_entities: frozenset

    def same_inputs(self, current):
        """Check copy-on-write inputs without traversing tasks or raw measurements."""
        return (
            self.state is current.state
            and self.selected is current.selected
            and self.options is current.options
            and self.issue == current.issue
            and self.phase_limited_entities == current.phase_limited_entities
        )

    def revision(self, *, include_observation_progress):
        """Keep observation progress and learned cycle profiles out of frozen planning identity."""
        devices = {
            entity: _fingerprint_settings(settings, include_observation_progress)
            for entity, settings in self.state["devices"].items()
        }
        tasks = [_fingerprint_task(task) for task in self.state["tasks"].values()]
        return digest([devices, tasks])

    def member(self, entity):
        """Require a selected, still Energy-owned, disjoint measured device."""
        EnergyTerm(entity, 1)
        selected = self.selected
        validate_membership(selected, self.options)
        if entity not in {item["entity_id"] for item in selected}:
            raise ValueError("Select this consumer in Appliances settings first")

    def document(self, now=None, enabled=False, plan=None, *, raw_entity=None, projection=None):
        """Keep ordinary all-device reads small and bind full raw detail to one explicitly selected entity."""
        from .history import request as history_request

        state = self.state if projection is None else projection
        names = {row["entity_id"]: row["name"] for row in self.options}
        active = {row["entity_id"] for row in self.selected}
        if raw_entity is not None:
            active.intersection_update((raw_entity,))
        authority = start_authority.StartAuthority(now, enabled, plan)
        devices = []
        for entity, settings in state["devices"].items():
            if entity not in active:
                continue
            power_entity = appliance_source(self.options, entity)
            settings_projection = _raw_history_projection(
                settings, power_entity, include_curves=entity == raw_entity
            )
            task = state["tasks"].get(entity)
            request = self._start_request(entity, task, authority)
            profile_kind, learning_status = _learning_labels(settings, power_entity)
            devices.append(
                {
                    "entity_id": entity,
                    "name": names.get(entity, entity),
                    **settings_projection,
                    "power_entity": power_entity,
                    "planning_issue": "This cycle cannot currently be scheduled. Its measured curve is retained and ordinary consumption forecasts remain in use."
                    if entity in self.phase_limited_entities
                    else None,
                    **_history_evidence(settings, history_request),
                    "profile_kind": profile_kind,
                    "learning_status": learning_status,
                    "task": task,
                    "request": request,
                }
            )
        return {
            "revision": self.revision(include_observation_progress=True),
            "issue": self.issue,
            "devices": devices,
        }

    def _start_request(self, entity, task, authority):
        """Fence published attempts when the view has observed activity or a planning issue."""
        if self.issue or observed_run(self.state, self.options, entity):
            return None
        return start_authority.published_request(task, authority)


def _raw_record_status(record, *, archived):
    """Report refusal without overriding stronger evidence for a new unprofiled candidate."""
    if record["training_usable"]:
        return None
    if archived or record.get("profile") is not None:
        return record.get("rejection", "unverified")
    return None


def _available_deadline(deadline, now):
    """Use the original interval duration even near the limits of datetime."""
    return now < deadline and deadline - now <= timedelta(days=MAX_TASK_WINDOW_DAYS)


def _task_start(attempt, observed):
    """Prefer the confirmed start, then compatible observed timing, then the authorized start."""
    if not attempt or attempt["status"] == "not_started":
        return None
    started_at = attempt.get("started_at")
    if started_at:
        return instant(started_at)
    scheduled = instant(attempt["start"])
    return observed.fixed_start if observed else scheduled


def _correlation_id(value):
    """Require an exact bounded identifier before probing historical documents."""
    return isinstance(value, str) and 1 <= len(value) <= MAX_CORRELATION_LENGTH


def _matches_task(task, identity):
    """Check that the requested task is the actual owner of a stored record."""
    return bool(task and task["id"] == identity)


def _matches_attempt(task, task_id, attempt_id):
    """Check that the existing attempt belongs to the exact identified task."""
    if not _matches_task(task, task_id):
        return False
    attempt = task["attempt"]
    return bool(attempt and attempt["id"] == attempt_id)


def _fingerprint_settings(settings, include_observation_progress):
    """Normalize device settings for API and planner identities without raw progress."""
    relevant = {}
    for key, value in settings.items():
        if key in (
            "finish_before",
            "finish_date",
            "finish_time",
            "finish_time_zone",
            *PROGRESS_FIELDS,
        ) or key.startswith("hourly_"):
            continue
        if not include_observation_progress and key in LEARNING_PROFILE_FIELDS:
            continue
        if key == "observed_run" and not include_observation_progress and isinstance(value, dict):
            value = {
                field: detail
                for field, detail in value.items()
                if field not in ("observed_until", "energy_kwh")
            }
        relevant[key] = value
    return relevant


def _fingerprint_task(task):
    """Keep waiting schedule updates equivalent until an attempt or terminal state changes."""
    return {key: task[key] for key in ("id", "entity_id", "ready_at", "deadline", "profile")} | {
        "status": task["status"]
        if task["attempt"] or task["status"] not in OPEN_STATUSES
        else "waiting",
        "attempt": task["attempt"],
    }


def _raw_history_projection(settings, power_entity, *, include_curves):
    """Show current-source raw evidence with full curves only for the selected detail."""
    history = settings.get("raw_history", {})
    if history.get("power_entity") not in (None, power_entity):
        return {key: value for key, value in settings.items() if key != "raw_history"}
    if include_curves or not history:
        return settings
    return {
        **settings,
        "raw_history": {
            key: value
            for key, value in history.items()
            if key not in ("power_curve", "energy_curve")
        },
    }


def _learning_labels(settings, power_entity):
    """Describe the effective cycle profile and separately report automatic learning readiness."""
    effective = settings.get("profile", {})
    evidence = effective.get("evidence")
    if evidence == "manual":
        kind = "Manual"
    elif evidence == "hourly_estimate":
        kind = "Historical estimate"
    else:
        kind = "Learned" if effective else None

    if not power_entity:
        status = "missing_power_sensor"
    elif settings.get("learned_profile", {}).get("samples", 0) >= MIN_COMPLETE_CYCLES:
        status = "ready"
    elif evidence == "hourly_estimate":
        status = "provisional"
    else:
        status = "waiting_for_complete_cycles"
    return kind, status
