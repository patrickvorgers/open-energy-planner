"""Persist one source-bound daily learning result independently of live forecast issuance."""

from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from importlib.metadata import version as distribution_version
from itertools import batched
from re import fullmatch
from zoneinfo import ZoneInfo

from open_energy_planner.installation.location import SiteLocation
from open_energy_planner.storage.document_reference import (
    solar_training_references,
    solar_training_report_references,
)
from open_energy_planner.weather.run import FORECAST_WEATHER_POLICY

from .boosting import (
    MODEL_ID,
    TRAINING_POLICY,
    SolarBoostedModel,
    TrainingResult,
    TrainingStatus,
    TrainingSummary,
)
from .calculation.model import SolarInverter, SolarSource, version
from .wire import document

RETRYABLE_TRAINING = frozenset(
    {
        TrainingStatus.FAILED,
        TrainingStatus.BLOCKED,
        TrainingStatus.INSUFFICIENT_HISTORY,
        TrainingStatus.INSUFFICIENT_VALIDATION,
    }
)
MAX_CACHED_TRAINING_RESULTS = 16
EVIDENCE_REVISIONS_PER_QUERY = 128


@dataclass(frozen=True)
class EvidenceRevisions:
    """Optional committed meter and weather run generations from the worker snapshot."""

    meter: int | None = None
    weather_runs: int | None = None


@dataclass(frozen=True)
class TrainingEvidence:
    """Captured history, weather, curtailment and evidence generations for one source."""

    history: object
    weather: tuple
    runs: tuple
    feedback: object
    revisions: EvidenceRevisions = EvidenceRevisions()


@dataclass(frozen=True)
class SolarTrainingContext:
    """Configuration and evidence revisions that bind one Solar training fit."""

    source: SolarSource
    inverter: SolarInverter
    location: SiteLocation
    revisions: EvidenceRevisions
    now: datetime


def restore_result(store, reference, binding):
    """Verify immutable report identity and restore checked weights and typed admission evidence."""
    record = store.documents.read("ml-training-" + reference + ".json")
    if version(record) != reference or record.get("binding") != binding:
        raise ValueError("Solar training report checksum mismatch")

    def model(metadata):
        """Resolve shared native JSON through the existing strict model restoration boundary."""
        if metadata is None:
            return None
        body = dict(metadata)
        weights = store.documents.read("ml-weights-" + body.pop("weights_reference") + ".json")
        return SolarBoostedModel.restore({**body, "model_json": weights["model_json"]})

    return TrainingResult(
        model(record["model"]),
        TrainingSummary.restore(record["summary"]),
        reference,
        model(record.get("challenger")),
    )


class DailySolarTraining:
    """Keep a durable daily attempt and last usable result for each physical source definition."""

    def __init__(self, store):
        """Borrow the domain store so pointers and immutable reports share its transaction."""
        self.store = store
        self.results = {}

    def revision(self, entity):
        """Read one compact durable evidence generation without scanning retained source history."""
        name = self._revision_name(entity)
        if not self.store.documents.exists(name):
            return 0
        return self._validated_revision(entity, self.store.documents.read(name))

    @staticmethod
    def _revision_name(entity):
        """Bind generation storage to one physical measurement entity."""
        return "training-evidence-" + version(entity) + ".json"

    @staticmethod
    def _validated_revision(entity, value):
        """Accept only the exact generation record for this measurement entity."""
        if (
            not isinstance(value, dict)
            or set(value) != {"entity_id", "revision"}
            or value["entity_id"] != entity
            or type(value["revision"]) is not int
            or value["revision"] < 0
        ):
            raise ValueError("Invalid solar training evidence revision")
        return value["revision"]

    def site_revision(self, site):
        """Read the site's run-evidence generation independently of currently configured source entities."""
        name = "training-site-evidence-" + site + ".json"
        if not self.store.documents.exists(name):
            return 0
        value = self.store.documents.read(name)
        if (
            not isinstance(value, dict)
            or set(value) != {"site", "revision"}
            or value["site"] != site
            or type(value["revision"]) is not int
            or value["revision"] < 0
        ):
            raise ValueError("Invalid solar training site revision")
        return value["revision"]

    def revisions(self, entities):
        """Snapshot configured entity generations while their caller still owns the write transaction."""
        revisions = {}
        for batch in batched(sorted(set(entities)), EVIDENCE_REVISIONS_PER_QUERY):
            names = {entity: self._revision_name(entity) for entity in batch}
            saved = self.store.documents.read_many(names.values())
            revisions.update(
                {
                    entity: self._validated_revision(entity, saved[name]) if name in saved else 0
                    for entity, name in names.items()
                }
            )
        return revisions

    def invalidate(self, entities):
        """Revoke both current weights and usable fallback after destructive evidence changes."""
        with self.store.transaction():
            for entity in sorted(set(entities)):
                self.store.documents.write(
                    self._revision_name(entity),
                    {"entity_id": entity, "revision": self.revision(entity) + 1},
                )

    def accept_runs(self, site, runs, entities, *, authoritative=True):
        """Merge partial admissions or reconcile an explicit authoritative snapshot using only run identities."""
        name = "training-runs-" + site + ".json"
        incoming = {run.initialized_at.isoformat(): run.version for run in runs}
        with self.store.transaction():
            previous = self._read_run_cohort(name)
            withdrawn = any(
                (authoritative or at in incoming) and incoming.get(at) != reference
                for at, reference in previous.items()
            )
            if not authoritative:
                incoming = {**previous, **incoming}
            if withdrawn:
                self.store.documents.write(
                    "training-site-evidence-" + site + ".json",
                    {"site": site, "revision": self.site_revision(site) + 1},
                )
            if previous != incoming:
                self.store.documents.write(name, incoming)
            revisions = self.revisions(entities)
            site_revision = self.site_revision(site)
        return withdrawn, revisions, site_revision

    def _read_run_cohort(self, name):
        """Accept only a mapping from serialized issue identities to immutable references."""
        previous = self.store.documents.read(name) if self.store.documents.exists(name) else {}
        if not self._valid_run_cohort(previous):
            raise ValueError("Invalid solar training forecast-run cohort")
        return previous

    def _valid_run_cohort(self, cohort):
        """Check the persisted collection and each of its exact run identities."""
        return isinstance(cohort, dict) and all(
            isinstance(at, str) and self._stored_digest(ref) for at, ref in cohort.items()
        )

    @staticmethod
    def _stored_digest(value):
        """Identify a canonical hash-addressed archive reference."""
        return isinstance(value, str) and fullmatch("[0-9a-f]{64}", value) is not None

    @classmethod
    def _validate_pointer(cls, pointer, binding, day, boundary):
        """Validate the retained report, bindings and completed local-day evidence."""
        if pointer is None:
            return
        if (
            not isinstance(pointer, dict)
            or set(pointer) != {"binding", "day", "inputs", "report", "usable", "validation_end"}
            or pointer["binding"] != binding
            or not isinstance(pointer["day"], str)
            or pointer["day"] > day
        ):
            raise ValueError("Invalid solar training pointer")
        cls._validate_pointer_report(pointer)
        cls._validate_pointer_window(pointer, boundary)

    @classmethod
    def _validate_pointer_report(cls, pointer):
        """Verify the immutable report references and the serialized cutoff type."""
        references = [pointer["report"], pointer["inputs"]]
        if pointer["usable"] is not None:
            references.append(pointer["usable"])
        if not all(map(cls._stored_digest, references)) or not isinstance(
            pointer["validation_end"], str
        ):
            raise ValueError("Invalid solar training pointer")

    @staticmethod
    def _validate_pointer_window(pointer, boundary):
        """Require a local calendar day and canonical, completed UTC evidence cutoff."""
        try:
            validation_end = datetime.fromisoformat(pointer["validation_end"])
            if (
                date.fromisoformat(pointer["day"]).isoformat() != pointer["day"]
                or validation_end.tzinfo is None
                or validation_end.utcoffset() != boundary.utcoffset()
                or validation_end
                != validation_end.replace(hour=0, minute=0, second=0, microsecond=0)
                or validation_end > boundary
                or validation_end.isoformat() != pointer["validation_end"]
            ):
                raise ValueError("Invalid solar training pointer")
        except ValueError:
            raise ValueError("Invalid solar training pointer") from None

    def prepare(
        self,
        source: SolarSource,
        inverter: SolarInverter,
        location: SiteLocation,
        evidence: TrainingEvidence,
        now: datetime,
    ):
        """Reuse today's completed result, retry changed incomplete inputs and skip unchanged new days.

        Live weather and newly issued forecasts are deliberately absent from the
        binding. Only completed historical inputs enter the daily input identity.
        Configuration, measurement boundary and model policy changes bind a new fit.
        """
        previous, token, boundary = self._training_checkpoint(
            SolarTrainingContext(source, inverter, location, evidence.revisions, now)
        )
        pointer, day = token["previous"], token["day"]
        if pointer and pointer["day"] == day and previous.summary.status not in RETRYABLE_TRAINING:
            return self.usable(pointer, previous), token
        token["inputs"] = self._completed_input_version(evidence, boundary)
        if self._same_training_inputs(pointer, previous, token):
            if pointer["day"] != day:
                self._write_pointer(token["name"], {**pointer, "day": day})
            return self.usable(pointer, previous), token
        return None, token

    def recover(self, context):
        """Reuse the last same-binding fit while full Recorder inputs are unavailable."""
        previous, token, _ = self._training_checkpoint(context)
        return self.usable(token["previous"], previous) if previous is not None else None

    def _write_pointer(self, name, pointer):
        """Point to the latest report and the usable report without indexing other fields."""
        self.store.documents.write(name, pointer, references=solar_training_references(pointer))

    def _training_checkpoint(self, context):
        """Read and validate the admitted model independently of current meter rows."""
        local = context.now.astimezone(ZoneInfo(context.location.timezone))
        boundary = context.now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        binding = self._training_binding(
            context.source, context.inverter, context.location, context.revisions
        )
        name = "training-current-" + binding + ".json"
        pointer = self.store.documents.read(name) if self.store.documents.exists(name) else None
        day = local.date().isoformat()
        self._validate_pointer(pointer, binding, day, boundary)
        previous = self.read(pointer["report"], binding) if pointer else None
        token = {
            "name": name,
            "binding": binding,
            "day": day,
            "previous": pointer,
            "validation_end": boundary.isoformat(),
        }
        return previous, token, boundary

    @staticmethod
    def _same_training_inputs(pointer, previous, token):
        """Retry incomplete training when the held-out boundary or completed inputs change."""
        if not pointer or pointer["inputs"] != token["inputs"]:
            return False
        return (
            previous.summary.status not in RETRYABLE_TRAINING
            or pointer["validation_end"] == token["validation_end"]
        )

    def _training_binding(self, source, inverter, location, revisions):
        """Bind training to current physical settings and durable evidence epochs."""
        return version(
            {
                "source": document(source),
                "evidence_revision": self.revision(source.entity_id)
                if revisions.meter is None
                else revisions.meter,
                "run_evidence_revision": self.site_revision(version(document(location)))
                if revisions.weather_runs is None
                else revisions.weather_runs,
                "inverter": document(inverter),
                "location": document(location),
                "model": MODEL_ID,
                "training_policy": TRAINING_POLICY,
                "weather_policy": FORECAST_WEATHER_POLICY,
                "library_version": distribution_version("xgboost-cpu"),
            }
        )

    @staticmethod
    def _completed_input_version(evidence, boundary):
        """Version the same admissible historical inputs without current-day leakage."""
        feedback = evidence.feedback
        return version(
            {
                "hours": [document(row) for row in evidence.history.hours if row.start <= boundary],
                "weather": [document(row) for row in evidence.weather if row.start < boundary],
                "runs": [run.version for run in evidence.runs if run.initialized_at < boundary],
                "feedback": {
                    "checked_until": min(feedback.checked_until, boundary),
                    "readings": [row for row in feedback.readings if row[0] < boundary],
                }
                if feedback
                else None,
            }
        )

    def read(self, reference, binding):
        """Cache a validated immutable result without changing its original creation time."""
        key = binding, reference
        if key not in self.results:
            if len(self.results) >= MAX_CACHED_TRAINING_RESULTS:
                self.results.pop(next(iter(self.results)))
            self.results[key] = restore_result(self.store, reference, binding)
        return self.results[key]

    def usable(self, pointer, latest):
        """Preserve a previously admitted same-binding model when today's data is insufficient."""
        reference = pointer.get("usable")
        if latest.model is not None or not reference:
            return latest
        return replace(
            self.read(reference, pointer["binding"]), attempt_status=latest.summary.status
        )

    def save(self, token, result, record):
        """Atomically publish one original attempt and a reference to the latest usable model."""
        record = {
            **record,
            "binding": token["binding"],
            "challenger": self.store.archive_model(result.challenger)
            if result.challenger is not None
            else None,
        }
        reference = version(record)
        previous = token["previous"]
        pointer = {
            "binding": token["binding"],
            "day": token["day"],
            "inputs": token["inputs"],
            "validation_end": token["validation_end"],
            "report": reference,
            "usable": reference
            if result.model is not None
            else previous.get("usable")
            if previous
            else None,
        }
        with self.store.transaction():
            self.store.archive(
                "ml-training",
                reference,
                record,
                references=solar_training_report_references(record),
            )
            self._write_pointer(token["name"], pointer)
        result = replace(result, archive_reference=reference)
        if len(self.results) >= MAX_CACHED_TRAINING_RESULTS:
            self.results.pop(next(iter(self.results)))
        self.results[token["binding"], reference] = result
        return self.usable(pointer, result)

    def fallback(self, token):
        """Read an earlier usable same-binding model after a transient training failure."""
        pointer = token.get("previous")
        return (
            replace(
                self.read(pointer["usable"], pointer["binding"]),
                attempt_status=TrainingStatus.FAILED,
            )
            if pointer and pointer.get("usable")
            else None
        )
