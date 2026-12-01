"""Durable application authority for appliance tasks, attempts, feedback and cycle evidence."""

from bisect import bisect_left, bisect_right
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from itertools import pairwise
from math import fsum
from time import monotonic
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from open_energy_planner.appliances.cycles.learning import (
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
from open_energy_planner.appliances.sources import validate_membership
from open_energy_planner.demand.calculation.model import EnergyTerm, digest
from open_energy_planner.installation.model import InstallationProblem, slice_interval

STATE_KEY = "appliance-state.json"
PROGRESS_KEY = "appliance-progress.json"
PROGRESS_FIELDS = (
    "learning_history",
    "history_import",
    "fine_import",
    "raw_history",
    "report_coverage",
)
MAX_CORRELATION_LENGTH = 64
MAX_CYCLE_OBSERVATIONS = 2048
MAX_FEEDBACK_EVENTS = 1024
MAX_TASK_WINDOW_DAYS = 7
COMPONENT_FORECAST_MAX_AGE_MINUTES = 30
MAX_REFINED_PLAN_INTERVALS = 8192
MAX_PHASE_BOUNDARY_CHECKS = 8 * MAX_REFINED_PLAN_INTERVALS
MAX_PROJECTED_IRREGULAR_PHASES = MAX_REFINED_PLAN_INTERVALS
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


def _uniform_phase_boundaries(work, step):
    """Yield the existing absolute grid plus actual fixed or partial phase edges within one parent interval."""
    end = step.start + timedelta(hours=step.duration_h)
    phase_seconds = work.profile.phase_seconds
    boundary = (int(step.start.timestamp()) // phase_seconds + 1) * phase_seconds
    while boundary < end.timestamp():
        yield datetime.fromtimestamp(boundary, step.start.tzinfo)
        boundary += phase_seconds
    if work.fixed_start:
        for offset in work.profile.phase_boundaries:
            boundary = work.fixed_start + timedelta(seconds=offset)
            if step.start < boundary < end:
                yield boundary
    elif work.profile.duration_seconds % phase_seconds:
        remainder = work.profile.duration_seconds % phase_seconds
        boundary = int(step.start.timestamp()) // phase_seconds * phase_seconds + remainder
        if boundary <= step.start.timestamp():
            boundary += phase_seconds
        while boundary < end.timestamp():
            yield datetime.fromtimestamp(boundary, step.start.tzinfo)
            boundary += phase_seconds


def _uniform_window_edges(
    work, window, intervals, admitted, parent_boundaries, remaining_edges, remaining_checks
):
    """Count checks and new off-grid edges, stopping as soon as the budget is exceeded."""
    first, last = window
    additions, checks, extra_edges = set(), 0, 0
    for step in intervals:
        if step.start >= last or step.start + timedelta(hours=step.duration_h) <= first:
            continue
        for boundary in _uniform_phase_boundaries(work, step):
            checks += 1
            if checks > remaining_checks:
                return None, checks, extra_edges
            if boundary in admitted or boundary in additions:
                continue
            additions.add(boundary)
            if boundary not in parent_boundaries and boundary.timestamp() % SAMPLE_SECONDS:
                extra_edges += 1
            if (
                extra_edges > remaining_edges
                or len(admitted) + len(additions) > MAX_REFINED_PLAN_INTERVALS
            ):
                return None, checks, extra_edges
    return additions, checks, extra_edges


def _variable_phase_boundaries(work, origins, start, end):
    """Yield admitted explicit phase edges strictly within their parent interval."""
    for origin in origins:
        for offset in work.profile.phase_boundaries:
            boundary = origin + timedelta(seconds=offset)
            if start < boundary < end:
                yield boundary


def _variable_window_cost(work, first, last, intervals, origins):
    """Count explicit phase edges across candidate origins and overlapping parent intervals."""
    extra_edges = (len(work.profile.power_w) + 1) * len(origins)
    checks = extra_edges * sum(
        step.start < last and step.start + timedelta(hours=step.duration_h) > first
        for step in intervals
    )
    return extra_edges, checks


def _within_parent(boundaries, start, end):
    """Select only the sorted candidate boundaries strictly inside one parent."""
    return boundaries[bisect_right(boundaries, start) : bisect_left(boundaries, end)]


def _refine_appliance_intervals(intervals, components, uniform_boundaries, task_windows, origins):
    """Split forecast and admitted device edges while retaining original parent indices."""
    component_boundaries = sorted(
        {part.start for component in components for part in component.steps}
    )
    refined, parents = [], []
    for parent_index, step in enumerate(intervals):
        end = step.start + timedelta(hours=step.duration_h)
        boundaries = {step.start, end}
        boundaries.update(_within_parent(component_boundaries, step.start, end))
        boundaries.update(_within_parent(uniform_boundaries, step.start, end))
        for work, first, last in task_windows:
            if end <= first or step.start >= last:
                continue
            if work.profile.phase_durations_seconds is not None:
                boundaries.update(
                    _variable_phase_boundaries(work, origins[work.entity_id], step.start, end)
                )
        for left, right in pairwise(sorted(boundaries)):
            # Preserve forecast means while retaining the device's physical phase peaks.
            refined.append(
                step if left == step.start and right == end else slice_interval(step, left, right)
            )
            parents.append(parent_index)
            if len(refined) > MAX_REFINED_PLAN_INTERVALS:
                raise ValueError("Appliance phase refinement exceeds bounded planning complexity")
    return refined, parents


def _refined_problem(problem, intervals, parents, works, components):
    """Integrate active components into the local interval list and retain original tariff rules."""
    from open_energy_planner.appliances.cycles.model import ENERGY_TOLERANCE_KWH
    from open_energy_planner.demand.calculation.composition import integrals, validate_components

    windows = tuple(
        (part.start, part.start + timedelta(hours=part.duration_h)) for part in intervals
    )
    contributions = [integrals(component.steps, windows) for component in components]
    for index, part in enumerate(intervals):
        residual = fsum(series[index] for series in contributions)
        if residual < -ENERGY_TOLERANCE_KWH:
            raise ValueError("Appliance forecast exceeds household boundary")
        intervals[index] = replace(part, load_kwh=max(0, residual))
    refined = replace(
        problem,
        intervals=tuple(intervals),
        appliances=tuple(works),
        export_bonuses=tuple(
            replace(
                rule,
                rates=tuple(rule.rates[index] for index in parents),
                caps_kwh=tuple(rule.caps_kwh[index] for index in parents),
                periods=tuple(rule.periods[index] for index in parents),
                prevent_battery_export=tuple(
                    rule.prevent_battery_export[index] for index in parents
                )
                if rule.prevent_battery_export
                else (),
            )
            for rule in problem.export_bonuses
        ),
    )
    validate_components(refined, components)
    return refined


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
        self._cycle_records = {}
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
        """Version task and program changes without counting progress in the same observed run."""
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
                self.documents.write("appliance-state-" + digest(archived) + ".json", archived)
                self.documents.write(STATE_KEY, archived)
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
        self._report_pairs.intersection_update(
            (entity, self.source(entity)) for entity in data["devices"]
        )

    @staticmethod
    def _discard_hourly_evidence(settings):
        """Clear hourly-derived state without disturbing manual or fine evidence."""
        for field in tuple(settings):
            if field.startswith("hourly_"):
                settings.pop(field)

    def _discard_stale_source_progress(self, settings, power_entity):
        """Clear progress and provisional estimates from an obsolete sensor."""
        for field in ("fine_import", "observed_run", "raw_history", "report_coverage"):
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
        for cycle in cycles:
            staged = self._stage_sampled_cycle(pair, cycle, records, rows, hourly, synthetic)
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

    def _stage_sampled_cycle(self, pair, cycle, records, rows, hourly, synthetic):
        """Prepare one valid, distinct sampled cycle without writing or changing the cache."""
        entity, power_entity = pair
        started, completed, points = cycle
        statistics = None
        if not hourly and rows is not None:
            from .learning import statistics_profile

            try:
                profile = statistics_profile(rows, started, completed, points, synthetic=synthetic)
            except ValueError:
                return None
            statistics = asdict(profile)
        parts = [entity, power_entity, started.isoformat(), completed.isoformat()]
        if statistics is not None:
            parts.append(statistics)
        identity = digest(parts)
        # Resolution is part of archive identity even when both time ranges agree.
        prefix = "appliance-hourly-" if hourly else "appliance-detected-"
        record_key = prefix + identity
        if record_key in records or self.documents.exists(record_key + ".json"):
            return None
        body = {
            "id": identity,
            "entity_id": entity,
            "power_entity": power_entity,
            "started_at": started.isoformat(),
            "completed_at": completed.isoformat(),
            "points": points,
            "synthetic": synthetic,
            **self._sampled_archive_metadata(cycle, hourly, rows, statistics),
        }
        cached = self._cache_sampled_profile(body, hourly)
        return (record_key, cached, body) if cached is not None else None

    @staticmethod
    def _sampled_archive_metadata(cycle, hourly, rows, statistics):
        """Keep the original resolution and bounded statistics with the sampled archive."""
        if hourly:
            return {"quality": "hourly_estimate"}
        if statistics is None:
            return {}
        started, completed, _points = cycle
        return {
            "quality": "five_minute_statistics",
            "profile": statistics,
            "mean_power": [row for row in rows if started <= instant(row["at"]) < completed],
        }

    @staticmethod
    def _cache_sampled_profile(body, hourly):
        """Keep the decoded profile in memory and write only the archive's original evidence."""
        from .evidence import measured

        cached = dict(body)
        try:
            learned = measured(cached)
        except ValueError:
            return None
        if not hourly:
            body["energy_kwh"] = learned.energy_kwh
        return cached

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
        """Use the first complete cycle and refine all distinct source-bound observations.

        Fine observations replace overlapping hourly estimates. Both raw views
        stay archived, and accepted tasks keep their frozen profile. Historical
        evidence never grants readiness or reports a physical execution outcome.

        now is the explicit UTC operation-entry time. processing_started is its
        process-local monotonic timestamp, captured before HTTP executor dispatch
        or at direct-call entry. Only observation admission adds elapsed work.
        """
        from .evidence import refine
        from .learning import HOURLY_SAMPLE_SECONDS

        processing_started = monotonic() if processing_started is None else processing_started
        self._require_sampled_history_source(entity, power_entity, synthetic)
        activity = {}
        cycles = detect_cycles(rows, now, sample_seconds=sample_seconds, activity=activity)
        self.sync_sources()
        records, extra, changed = self.collect_cycles(
            entity,
            power_entity,
            cycles,
            synthetic,
            hourly=sample_seconds == HOURLY_SAMPLE_SECONDS,
            rows=rows if sample_seconds == SAMPLE_SECONDS else None,
        )
        data = deepcopy(self.state)
        settings = data["devices"].setdefault(entity, {"shiftable": False})
        if changed:
            refine(settings, list(records.values()))
        if sample_seconds == SAMPLE_SECONDS:
            self.observe_history(
                data,
                entity,
                rows,
                cycles,
                activity,
                power_entity,
                now,
                processing_started=processing_started,
            )
        summary = history_evidence(rows, len(cycles), sample_seconds=sample_seconds)
        summary["power_entity"], summary["synthetic"] = power_entity, synthetic
        settings[
            "hourly_history" if sample_seconds == HOURLY_SAMPLE_SECONDS else "learning_history"
        ] = summary
        self._commit_sampled_history(data, (entity, power_entity), records, extra)

    def observe_history(
        self,
        data,
        entity,
        rows,
        cycles,
        activity,
        power_entity,
        now,
        *,
        observed_until=None,
        processing_started=None,
        raw_power=(),
    ):
        """Admit recent running evidence and refine its remaining curve without changing accepted work."""
        from .observed import observe

        settings, task = data["devices"][entity], data["tasks"].get(entity)
        if processing_started is not None:
            now += timedelta(seconds=max(0, monotonic() - processing_started))
        previous_run = settings.get("observed_run")
        accepted_running = observe(
            settings, rows, cycles, activity, power_entity, now, observed_until=observed_until
        )
        if not accepted_running:
            return
        run = settings["observed_run"]
        self._observed_profile(settings, task, run, previous_run, rows, raw_power)

        self._intercept_unconfirmed_task(task)

    @staticmethod
    def _intercept_unconfirmed_task(task):
        """Block another start for observed work without fabricating authenticated feedback."""
        if (
            task
            and task["status"] in OPEN_STATUSES
            and (
                task["status"] == "execution_observed"
                or not task.get("attempt")
                or task["attempt"]["status"] not in ("started", "completed")
            )
        ):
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

    def _observed_profile(self, settings, task, run, previous_run, rows, raw_power):
        """Keep accepted profiles frozen and refine only the current observed program."""
        frozen_task = self._frozen_observed_task(settings, task)
        if self._same_observed_run(settings, run, previous_run):
            self._carry_observed_profile(run, previous_run, frozen_task)
        else:
            self._seed_observed_profile(run, settings, frozen_task)
        self._recognize_observed_profile(settings, run, rows, raw_power)

    @staticmethod
    def _frozen_observed_task(settings, task):
        """Use frozen profiles only when a task's program or execution evidence makes them authoritative."""
        if not task or task["status"] not in OPEN_STATUSES:
            return None
        if (
            settings.get("learn_additional_profile")
            or task.get("program")
            or task.get("additional_profile")
            or (task.get("attempt") and task["attempt"]["status"] != "not_started")
        ):
            return task
        return None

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

    @staticmethod
    def _raw_cycle_identity(entity, power_entity, cycle, coverage):
        """Bind retained evidence to the exact cycle and whether it was continuously observed."""
        from .report_coverage import covers

        followed = covers(
            coverage,
            instant(cycle["started_at"]) - timedelta(minutes=30),
            instant(cycle["completed_at"]) + timedelta(minutes=30),
        )
        identity = digest(
            [
                entity,
                power_entity,
                cycle["started_at"],
                cycle["completed_at"],
                asdict(cycle["profile"]) if cycle["profile"] else None,
                followed,
            ]
        )
        return identity, followed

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

    def _collect_raw_records(self, data, records, body, result, coverage):
        """Stage original frames and admit conserved runs before one atomic commit."""
        entity, power_entity = body["entity_id"], body["power_entity"]
        extra = []
        frame = "appliance-state-history-" + digest(body) + ".json"
        for cycle in result["runs"]:
            identity, followed = self._raw_cycle_identity(entity, power_entity, cycle, coverage)
            if cycle["profile"] is not None and not followed:
                result["status"] = "not_observed"
            key = "appliance-raw-" + identity + ".json"
            if self.documents.exists(key):
                retained = self.documents.read(key)
                if not retained["training_usable"]:
                    result["status"] = retained.get("rejection", "unverified")
                continue
            record = self._raw_cycle_record(
                body, cycle, result["power_curve"], frame, identity, followed
            )
            records = self._admit_raw_cycle(data, records, record)
            if record.get("rejection") == "complexity_limited":
                result["status"] = "complexity_limited"
            extra.append((key, record))
        if extra:
            extra.insert(0, (frame, body))
        return records, extra

    @staticmethod
    def _raw_cycle_record(body, cycle, power_curve, frame, identity, followed):
        """Attach bounded original samples and coverage to one decoded Recorder cycle."""
        record = {
            "id": identity,
            "entity_id": body["entity_id"],
            "power_entity": body["power_entity"],
            "started_at": cycle["started_at"],
            "completed_at": cycle["completed_at"],
            "quality": "recorder_state",
            "synthetic": body["synthetic"],
            "history_ref": frame,
            "training_usable": cycle["profile"] is not None and followed,
            "observation_coverage": followed,
            "profile": asdict(cycle["profile"]) if cycle["profile"] else None,
            "points": [
                row
                for row in power_curve
                if instant(cycle["started_at"])
                <= instant(row["at"])
                <= instant(cycle["completed_at"])
            ],
        }
        if cycle["profile"] is not None and not followed:
            record["rejection"] = "not_observed"
        return record

    def _filter_raw_observations(self, result, coverage):
        """Require continuous reports before interpreting recent running or completed motion."""
        from .report_coverage import covers

        if result["running"] and not covers(
            coverage,
            instant(result["running"]["started_at"]) - timedelta(minutes=30),
            instant(result["running"]["observed_until"]),
        ):
            result["running"] = None
            result["status"] = "not_observed"
        result["cycles"] = [
            cycle
            for cycle in result["cycles"]
            if covers(
                coverage,
                instant(cycle["started_at"]) - timedelta(minutes=30),
                instant(cycle["completed_at"]) + timedelta(minutes=30),
            )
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

    def learn_raw_history(self, body, now, *, processing_started=None):
        """Atomically retain original Recorder frames, conserved cycles and bounded current curves.

        Capture-age validation uses the explicit UTC operation-entry now. Running
        observation admission additionally includes monotonic elapsed executor,
        archive and refinement work. Expiring running evidence cannot discard
        the accepted curve or conserved training history. Direct callers start
        timing here unless the HTTP owner supplied processing_started.
        """
        from .evidence import refine
        from .raw import analyze
        from .report_coverage import advance

        processing_started = monotonic() if processing_started is None else processing_started
        entity, power_entity, end = self._validate_raw_history_capture(body, now)
        result = analyze(body)
        self.sync_sources()
        records, _, changed = self.collect_cycles(entity, power_entity, (), body["synthetic"])
        data = deepcopy(self.state)
        settings = data["devices"].setdefault(entity, {"shiftable": False})
        pair = (entity, power_entity)
        previous_capture = settings.get("report_coverage", {}).get("captured_at")
        coverage = advance(
            settings.get("report_coverage"), body, continuous=pair in self._report_pairs
        )
        settings["report_coverage"] = coverage
        if changed:
            refine(settings, list(records.values()))
        records, extra = self._collect_raw_records(data, records, body, result, coverage)
        settings = data["devices"][entity]
        self._filter_raw_observations(result, coverage)
        self._project_raw_history(settings, power_entity, body, result)
        observed_until = instant(
            result["running"]["observed_until"] if result["running"] else result["observed_until"]
        )
        self.observe_history(
            data,
            entity,
            [],
            [
                (instant(cycle["started_at"]), instant(cycle["completed_at"]), ())
                for cycle in result["cycles"]
            ],
            {"running": result["running"], "quiet": result["quiet"]},
            power_entity,
            now,
            observed_until=observed_until,
            processing_started=processing_started,
            raw_power=result["power_curve"],
        )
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
        if not isinstance(cycle_id, str) or not 1 <= len(cycle_id) <= MAX_CORRELATION_LENGTH:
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
        if self.documents.exists(key):
            if self.documents.read(key) != body:
                raise ValueError("Completed cycle identity reused with different evidence")
            return
        from .evidence import completion, refine

        learned = learn_cycle(points, started_at, completed_at, synthetic=synthetic)
        self.sync_sources()
        power_entity = self.source(entity)
        records, _, _ = self.collect_cycles(entity, power_entity, (), synthetic)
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
            entity, request_id, ready_at, deadline, program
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
    def _readiness_request(entity, request_id, ready_at, deadline, program):
        """Normalize the caller's request before checking the durable idempotency identity."""
        from .programs import CycleProgram

        if program is not None:
            try:
                program = CycleProgram(program)
            except ValueError as error:
                raise ValueError("Choose the default or additional program") from error
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= MAX_CORRELATION_LENGTH:
            raise ValueError("A stable readiness request identity is required")
        request_key = "appliance-request-" + digest([entity, request_id]) + ".json"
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
        if (
            ready_at > deadline
            or deadline <= now
            or deadline - now > timedelta(days=MAX_TASK_WINDOW_DAYS)
        ):
            raise ValueError("Finish-before deadline must be in the next seven days")
        if self.observed(entity):
            raise ValueError(
                "Appliance activity is unresolved. Wait for quiet measurements before submitting readiness"
            )
        old = self.state["tasks"].get(entity)
        if old and old["status"] in OPEN_STATUSES:
            raise ValueError("This appliance already has an unresolved task")
        return settings

    def _collect_planning_work(self, intervals, now, excluded_entities):
        """Collect open tasks and observed cycles with feasible origins in planning order."""
        works, task_windows, entities = [], [], set(excluded_entities)
        origins_by_entity = {}
        for entity, task in self.state["tasks"].items():
            if task["status"] == "execution_observed" or (
                self.observed(entity) and not task["attempt"]
            ):
                continue
            if task["status"] not in OPEN_STATUSES:
                continue
            try:
                self.member(entity)
            except ValueError:
                continue
            work = self._task_work(entity, task, now)
            starts = candidates(work, intervals)
            if starts:
                origins_by_entity[entity] = starts
                works.append(work)
                entities.add(entity)
                task_windows.append(
                    (
                        work,
                        min(starts),
                        max(starts) + timedelta(seconds=work.profile.duration_seconds),
                    )
                )
        for observed in self._unrepresented_observed_work(entities, now):
            origins_by_entity[observed.entity_id] = (observed.fixed_start,)
            works.append(observed)
            entities.add(observed.entity_id)
            task_windows.append((observed, observed.fixed_start, observed.deadline))
        return works, task_windows, entities, origins_by_entity

    def _task_work(self, entity, task, now):
        """Freeze eligible task work and prefer the confirmed start and program evidence."""
        from .observed import work as observed_work
        from .programs import CycleProgram

        attempt = task["attempt"]
        run = self.observed(entity)
        observed = observed_work(entity, run, now) if run and run["status"] == "observed" else None
        fixed = None
        if attempt and attempt["status"] != "not_started":
            fixed = instant(attempt.get("started_at") or attempt["start"])
            if not attempt.get("started_at") and observed:
                fixed = observed.fixed_start
        detected_additional = (
            observed and not task.get("program") and (run.get("program") == CycleProgram.ADDITIONAL)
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
            try:
                self.member(entity)
            except ValueError:
                continue
            observed = observed_work(entity, run, now)
            if observed:
                yield observed

    def _admit_phase_windows(
        self, intervals, task_windows, origins_by_entity, entities, excluded_entities
    ):
        """Apply the phase refinement budget in task order.

        Args:
            intervals: Original planning intervals that provide parent boundaries.
            task_windows: Candidate (work, first, last) tuples in admission order.
            origins_by_entity: Candidate start times for each task's entity.
            entities: Caller-owned set of meters whose expected loads are replaced.
            excluded_entities: Meters still replaced by a separately modeled service.

        Returns:
            Admitted (work, first, last) tuples in task order, and sorted uniform
            phase boundaries. The budget counts extra boundary edges and limits
            boundary checks to MAX_PHASE_BOUNDARY_CHECKS.

        Side Effects:
            Adds rejected entity IDs to self._phase_limited_entities.
            Removes their meters from entities unless another service replaces them.
        """
        horizon_seconds = sum(step.duration_h for step in intervals) * 3600
        remaining_edges = (
            MAX_REFINED_PLAN_INTERVALS - len(intervals) - int(horizon_seconds / SAMPLE_SECONDS)
        )
        remaining_checks = MAX_PHASE_BOUNDARY_CHECKS
        admitted = []
        uniform_boundaries = set()
        parent_boundaries = {
            boundary
            for step in intervals
            for boundary in (step.start, step.start + timedelta(hours=step.duration_h))
        }

        for work, first, last in task_windows:
            if work.profile.phase_durations_seconds is not None:
                extra_edges, checks = _variable_window_cost(
                    work, first, last, intervals, origins_by_entity[work.entity_id]
                )
                additions = ()
                if extra_edges > remaining_edges or checks > remaining_checks:
                    # Rejected irregular windows only estimate their cost. Uniform
                    # admission below can consume checks while searching for edges.
                    additions, checks = None, 0
            else:
                additions, checks, extra_edges = _uniform_window_edges(
                    work,
                    (first, last),
                    intervals,
                    uniform_boundaries,
                    parent_boundaries,
                    remaining_edges,
                    remaining_checks,
                )
            remaining_checks -= min(checks, remaining_checks)
            if additions is None:
                self._phase_limited_entities.add(work.entity_id)
                if work.entity_id not in excluded_entities:
                    entities.discard(work.entity_id)
                continue
            remaining_edges -= extra_edges
            uniform_boundaries.update(additions)
            admitted.append((work, first, last))
        return admitted, sorted(uniform_boundaries)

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
        self._phase_limited_entities = set()
        works, task_windows, entities, origins_by_entity = self._collect_planning_work(
            problem.intervals, now, excluded_entities
        )
        if not works and not entities and not self.consumers.selected:
            return replace(snapshot, appliance_revision=self.planning_revision)
        task_windows, uniform_boundaries = self._admit_phase_windows(
            problem.intervals, task_windows, origins_by_entity, entities, excluded_entities
        )
        works = [work for work in works if work.entity_id not in self._phase_limited_entities]
        result = self.consumers.result or {}
        forecasts = {row["entity_id"]: row["forecast"] for row in result.get("devices", [])}
        if (
            not forecasts
            or not entities <= set(forecasts)
            or (
                "separated_entities" in result
                and set(result["separated_entities"]) != set(forecasts)
            )
            or (
                "configuration_version" in result
                and result["configuration_version"] != self.consumers.version
            )
        ):
            self.issue = "Appliance forecasts not ready. Retaining household forecast"
            return replace(snapshot, appliance_revision=self.planning_revision)

        try:
            components, baseline_parts = self._planning_components(
                result,
                forecasts,
                entities,
                works,
                problem.intervals,
                replacement_windows,
                demand,
                now,
            )
            intervals, parents = _refine_appliance_intervals(
                problem.intervals, components, uniform_boundaries, task_windows, origins_by_entity
            )
            refined = _refined_problem(problem, intervals, parents, works, components)
        except (ValueError, KeyError):
            self.issue = "Appliance forecast boundary unavailable. Retaining household forecast"
            return replace(snapshot, appliance_revision=self.planning_revision)
        self.issue = None
        # appliance_evidence copies baseline inputs. Keep the original demand archive references.
        return replace(
            snapshot,
            problem=refined,
            appliance_revision=self.planning_revision,
            appliance_evidence=tuple(deepcopy(baseline_parts)),
            load_components=tuple(components),
        )

    def _covered_component_series(self, forecast, windows, now):
        """Require fresh complete evidence, then clip it to the planning horizon."""
        from open_energy_planner.demand.calculation.composition import LoadStep, integrals

        issued_at = instant(forecast["issued_at"])
        checked_at = getattr(self.consumers, "checked_at", None) or issued_at
        if (
            not issued_at
            <= checked_at
            <= now
            < checked_at + timedelta(minutes=COMPONENT_FORECAST_MAX_AGE_MINUTES)
        ):
            raise ValueError("Appliance forecast expired")
        energy = tuple(
            LoadStep(
                start=instant(row["start"]),
                duration_h=row["duration_h"],
                kwh=row["kwh"],
            )
            for row in forecast["steps"]
        )
        integrals(energy, windows)
        start, end = windows[0][0], windows[-1][1]
        clipped = []
        for step in energy:
            left = max(start, step.start)
            right = min(end, step.start + timedelta(hours=step.duration_h))
            if left < right:
                duration = (right - left) / timedelta(hours=1)
                clipped.append(LoadStep(left, duration, step.kwh * duration / step.duration_h))
        return tuple(clipped)

    def _planning_components(
        self, result, forecasts, entities, works, intervals, replacement_windows, demand, now
    ):
        """Compose retained expectation with only the admitted services removed."""
        from open_energy_planner.demand.calculation.composition import (
            LoadComponent,
            replace_cycle,
            scale_window,
        )

        horizon_start = intervals[0].start
        horizon_end = intervals[-1].start + timedelta(hours=intervals[-1].duration_h)
        windows = tuple(
            (step.start, step.start + timedelta(hours=step.duration_h)) for step in intervals
        )
        composite = (
            demand is not None
            and getattr(getattr(demand, "forecast", None), "model", None) == "consumer-composite-v1"
        )
        residual = result["residual" if composite else "residual_baseline"]
        baseline_parts = [residual]
        base = self._covered_component_series(residual, windows, now)
        components = [
            LoadComponent(
                None,
                residual.get("version") or digest(residual),
                base,
                base,
                tuple(
                    sorted({row["entity_id"] for row in self.consumers.selected} - set(forecasts))
                ),
            )
        ]
        work_by_entity = {work.entity_id: work for work in works}
        replacement_by_entity = {
            entity: (left, right) for entity, left, right in replacement_windows
        }
        for row in result["devices"]:
            entity = row["entity_id"]
            if entity in entities:
                # Keep both measurement boundaries valid even when this meter is replaced.
                self._covered_component_series(row["forecast"], windows, now)
                self._covered_component_series(row["baseline_forecast"], windows, now)
            forecast = row["forecast" if composite else "baseline_forecast"]
            expected = self._covered_component_series(forecast, windows, now)
            if entity in work_by_entity:
                remaining = replace_cycle(
                    expected, work_by_entity[entity], horizon_start, horizon_end
                )
            elif entity in entities:
                remaining = scale_window(
                    expected, *replacement_by_entity.get(entity, (horizon_start, horizon_end)), 1
                )
            else:
                remaining = expected
                baseline_parts.append(forecast)
            components.append(
                LoadComponent(
                    entity, forecast.get("version") or digest(forecast), expected, remaining
                )
            )
        return components, baseline_parts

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
        for entity, task in data["tasks"].items():
            if task["status"] == "cancelled":
                continue
            self._expire_start_attempt(task, now)
            schedule = self._due_start(entity, task, now, enabled, plan)
            if schedule is not None:
                self._issue_start_attempt(task, now, *schedule)
        self.commit(data)

    def _due_start(self, entity, task, now, enabled, plan):
        """Admit a due schedule only from the current valid plan and eligible sensor binding."""
        if (
            self.observed(entity)
            or task["status"] != "scheduled"
            or not enabled
            or not plan
            or self.issue
        ):
            return None
        try:
            self.member(entity)
        except ValueError:
            return None
        start = instant(task["scheduled_start"])
        if task["plan_id"] != plan["plan_id"]:
            return None
        valid_until = instant(plan["valid_until"])
        if now >= valid_until or now < start:
            return None
        return start, valid_until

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

    def claim(self, entity, task_id, attempt_id, now, enabled, plan):
        """Claim once and return the effective lease deadline for admission after response delivery."""
        task = self.match(entity, task_id, attempt_id)
        self.member(entity)
        expires_at = self._claim_deadline(entity, task, now, enabled, plan)
        data = deepcopy(self.state)
        data["tasks"][entity]["attempt"]["status"] = "claimed"
        self.commit(data)
        return {
            "authorized": True,
            "task_id": task_id,
            "attempt_id": attempt_id,
            "expires_at": expires_at.isoformat(),
        }

    def _claim_deadline(self, entity, task, now, enabled, plan):
        """Validate the single-use command against both leases without mutating its authority."""
        attempt = task["attempt"]
        if not plan:
            raise ValueError("Start request expired, superseded, paused or already claimed")
        expires_at = min(instant(plan["valid_until"]), instant(attempt["expires_at"]))
        if (
            task["status"] in ("cancelled", "execution_observed")
            or self.observed(entity)
            or self.issue
            or not enabled
            or task["plan_id"] != plan["plan_id"]
            or now >= expires_at
            or attempt["status"] != "requested"
        ):
            raise ValueError("Start request expired, superseded, paused or already claimed")
        return expires_at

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
        if not all(
            isinstance(value, str) and 1 <= len(value) <= MAX_CORRELATION_LENGTH
            for value in (task_id, attempt_id)
        ):
            raise ValueError("Invalid task/attempt identity")
        task = self.state["tasks"].get(entity)
        if archived and (not task or task["id"] != task_id):
            task = self._cancelled_task_archive(entity, task_id)
        if (
            not task
            or task["id"] != task_id
            or not task["attempt"]
            or task["attempt"]["id"] != attempt_id
        ):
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
        self._validate_feedback(task, event, at, now, cancelled)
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
    def _validate_feedback(task, event, at, now, cancelled):
        """Allow only chronological, bounded and compatible physical transitions."""
        attempt = task["attempt"]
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
        """Keep observation progress out of frozen planning identity."""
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
        devices = []
        for entity, settings in state["devices"].items():
            if entity not in active:
                continue
            power_entity = appliance_source(self.options, entity)
            settings_projection = _raw_history_projection(
                settings, power_entity, include_curves=entity == raw_entity
            )
            task = state["tasks"].get(entity)
            request = self._start_request(entity, task, now, enabled, plan)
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

    def _start_request(self, entity, task, now, enabled, plan):
        """Expose the original request only while both the plan and attempt authorize it."""
        attempt = task["attempt"] if task else None
        if (
            not self.issue
            and not observed_run(self.state, self.options, entity)
            and now
            and enabled
            and plan
            and attempt
            and attempt["status"] == "requested"
            and task["status"] != "execution_observed"
            and task["plan_id"] == plan["plan_id"]
            and now < min(instant(attempt["expires_at"]), instant(plan["valid_until"]))
        ):
            return {
                "task_id": task["id"],
                "attempt_id": attempt["id"],
                "expires_at": attempt["expires_at"],
            }
        return None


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
