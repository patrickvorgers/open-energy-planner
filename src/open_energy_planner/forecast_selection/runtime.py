"""App-owned automatic model preferences backed by nonoverlapping shadow decisions."""

import logging
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from threading import Event

from open_energy_planner.forecast_selection.calculation.decision import learned_is_better
from open_energy_planner.optimization.adapters.process.worker import run_child
from open_energy_planner.solar.calculation.model import version

from ..savings.model import SETTLEMENT_INTERVAL
from ..savings.runtime import quarter
from .policy import (
    COMPARISON_SCENARIOS,
    MAX_REALIZATION_FRAMES,
    MIN_DECISION_EVALUATION_WINDOWS,
    MIN_DECISION_WINDOW_HOURS,
    SELECTION_POLICY,
)
from .worker import (
    SHADOW_CAPTURE_TIMEOUT_SECONDS,
    SHADOW_EVALUATION_TIMEOUT_SECONDS,
    calculate_in_child,
)

EVIDENCE_WAIT_HOURS = 24
FAILED_CAPTURE_RETRY_MINUTES = 5
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class FamilyRevisions:
    """Keep the installation and financial identities bound to each candidate family."""

    installation: str
    contract: str
    strategy: str
    counters: str | None = None


def variants(demand, solar, revisions):
    """Describe each existing challenger without adding user-facing ML configuration."""
    context = {
        "policy": SELECTION_POLICY,
        "installation": revisions.installation,
        "demand": demand.configuration.version,
        "solar": solar.configuration.version,
        "contract": revisions.contract,
        "counters": revisions.counters,
        "strategy": str(revisions.strategy),
        "location": asdict(solar.location) if solar.location else None,
    }
    rows = [
        {
            "scope": "demand",
            "label": "Household consumption",
            "kind": "demand",
            "baseline": demand.baseline,
            "candidate": demand.candidate,
            "forecast_scope": demand.candidate.scope if demand.candidate else None,
            "algorithm": (demand.candidate.model if demand.candidate else "ridge-v2")
            + ":"
            + getattr(demand, "candidate_features", "time"),
        }
    ]
    calibrated = {row.source_id for row in solar.calibrations}
    for source in solar.configuration.sources:
        rows.append(
            {
                "scope": "solar:" + source.source_id,
                "label": "Solar: " + source.source_id,
                "kind": "solar",
                "source_id": source.source_id,
                "baseline": solar.baseline,
                "candidate": solar.candidate if source.source_id in calibrated else None,
                "algorithm": solar.candidate.model if solar.candidate else "pvwatts-calibrated-v2",
            }
        )
    blocker = _comparison_eligibility(demand.candidate, solar.configuration)
    return [
        {
            **row,
            "eligibility_issue": blocker,
            "family_id": version(
                {
                    **context,
                    "scope": row["scope"],
                    "algorithm": row["algorithm"],
                    "forecast_scope": row.get("forecast_scope"),
                }
            ),
        }
        for row in rows
    ]


def _comparison_eligibility(demand_candidate, solar_configuration):
    """Require evidence that separates household demand and independently observable PV."""
    inverters = {row.inverter_id: row for row in solar_configuration.inverters}
    blocker = (
        "Available PV needs uncurtailed, independent production evidence"
        if any(
            source.can_curtail or inverters[source.inverter_id].hybrid
            for source in solar_configuration.sources
        )
        else None
    )
    if demand_candidate and demand_candidate.excluded_devices:
        blocker = "Controlled-load realization is required for model comparison"
    return blocker


def _comparison_ready(choice):
    """Require both forecast variants and evidence eligibility before starting native work."""
    return (
        not choice["eligibility_issue"]
        and choice["candidate"] is not None
        and choice["baseline"] is not None
    )


def _comparison_status(choice, preferred, completed):
    """Present retained progress for one forecast family."""
    if choice["candidate"] is None:
        return "training_history_required"
    if preferred:
        return "learned_preferred"
    if completed < MIN_DECISION_EVALUATION_WINDOWS:
        return "collecting_decision_evidence"
    return "no_consistent_decision_benefit"


def _comparison_window(window):
    """Project the retained measures shown for each scenario in a completed window."""
    return {
        "start": window["start"],
        "end": window["end"],
        "evaluated_at": window["evaluated_at"],
        **{
            scenario: {
                key: window[scenario][key] for key in ("economic_cost", "corrected_import_kwh")
            }
            for scenario in COMPARISON_SCENARIOS
        },
    }


class ModelSelection:
    """Own SQL evidence and cached UI status independently of command publication.

    One app worker invokes process off the event loop. Native work is isolated in
    bounded spawned children. Capture/evaluation failures never revoke a usable
    real plan or block its publication. Learned preferences require checked evidence.
    """

    def __init__(self, store, plans, settlements, contracts, counters):
        """Restore durable comparisons while keeping active model preference a checked derived value."""
        self.store, self.plans, self.settlements, self.contracts = (
            store,
            plans,
            settlements,
            contracts,
        )
        self.counters = counters
        self.stop = Event()
        self.rows = []
        self.preferences = {}
        self.issue = store.issue
        self.events = None

    def process(self, original, choices, now):
        """Advance at most one expensive capture/evaluation per poll and refresh all current statuses."""
        if self.store.issue:
            self.preferences = {}
            self.issue = self.store.issue
            return
        worked = False
        rows, preferences = [], {}
        for choice in choices:
            identity = choice["family_id"]
            family = deepcopy(
                self.store.state["families"].get(identity, {"windows": [], "pending": None})
            )
            if not worked and _comparison_ready(choice):
                worked = self._advance(original, choice, family, now)
                family = self.store.state["families"].get(identity, family)
            row, preferred = self._comparison_row(original, choice, family)
            preferences[identity] = preferred
            rows.append(row)
        previous_preferences = self.preferences
        self.rows, self.preferences, self.issue = rows, preferences, None
        self._log_preference_changes(previous_preferences)

    def _log_preference_changes(self, previous_preferences):
        """Report a preference only when the comparison's effective decision changes."""
        for row in self.rows:
            identity = row["family_id"]
            if previous_preferences.get(identity) is not self.preferences[identity]:
                _LOGGER.info(
                    "Forecast model selection for %s: %s model. Completed decision evidence windows: %d.",
                    row["scope"],
                    row["preferred"],
                    row["completed_windows"],
                )
                _LOGGER.debug("Forecast model family: %s.", identity)

    def _comparison_row(self, original, choice, family):
        """Derive a current preference and its display from the same retained evidence."""
        windows = [self.store.read("evaluation", reference) for reference in family["windows"]]
        preferred = not choice["eligibility_issue"] and learned_is_better(
            windows, original["strategy"]
        )
        pending = self.store.read("capture", family["pending"]) if family.get("pending") else None
        completed = len(windows)
        status = _comparison_status(choice, preferred, completed)
        row = {
            "family_id": choice["family_id"],
            "scope": choice["scope"],
            "label": original.get("comparison_names", {}).get(
                choice.get("source_id"), choice["label"]
            ),
            "currency": original["currency"],
            "preferred": "learned" if preferred else "baseline",
            "completed_windows": completed,
            "required_windows": MIN_DECISION_EVALUATION_WINDOWS,
            "pending_until": pending["end"] if pending else None,
            "status": status,
            "issue": choice["eligibility_issue"] or family.get("issue"),
            "evaluated_at": windows[-1]["evaluated_at"] if windows else None,
            "windows": [_comparison_window(window) for window in windows],
        }
        return row, preferred

    def _advance(self, original, choice, family, now):
        """Retain successful comparisons, retry incomplete evidence and bound failed-window waiting."""
        identity = choice["family_id"]
        if family.get("retry_after") and now < datetime.fromisoformat(family["retry_after"]):
            return False
        if family.get("pending"):
            return self._evaluate_pending(original, identity, family, now)
        return self._capture_next(original, choice, family, now)

    def _evaluate_pending(self, original, identity, family, now):
        """Settle one retained comparison or schedule a retry for unfinished evidence."""
        pending = family["pending"]
        capture = self.store.read("capture", pending)
        start, end = (datetime.fromisoformat(capture[key]) for key in ("start", "end"))
        if now < end:
            return False
        archived = self.plans.get_plan(capture["original_plan_id"])
        counter_versions = {
            row["counter_version"] for row in archived["input_snapshot"].get("bonus_evidence", ())
        }
        if len(counter_versions) > 1:
            raise ValueError("Opening bonus evidence has inconsistent versions")
        seeds = self.counters.load(next(iter(counter_versions))).seeds if counter_versions else ()
        with self._comparison(
            {
                "operation": "evaluate",
                "capture": capture,
                "original": archived,
                "records": self.settlements.frames(
                    start, end=end, limit=MAX_REALIZATION_FRAMES + 1
                ),
                "market_rows": self.settlements.published(
                    start, end, original["market_area"], original["currency"]
                ),
                "contract": self.contracts.load(capture["contract_version"]),
                "seeds": seeds,
            }
        ) as result:
            if result["status"] == "pending" and now < end + timedelta(hours=EVIDENCE_WAIT_HOURS):
                return self._defer_comparison(identity, family, now, result["issue"])
            evaluation = {
                "capture": pending,
                "evaluated_at": now.isoformat(),
                "family_id": identity,
            }
            if result["status"] == "ok":
                evaluation.update(result["value"])
                family["windows"] = (family["windows"] + [version(evaluation)])[
                    -MIN_DECISION_EVALUATION_WINDOWS:
                ]
                family["issue"] = None
            else:
                result["status"] = "failed"
                evaluation["issue"] = result["issue"]
                family["issue"] = result["issue"]
                family["last_failure"] = version(evaluation)
            family["pending"] = None
            family["retry_after"] = None
            self.store.commit(identity, family, evaluation=evaluation)
            return True

    def _capture_next(self, original, choice, family, now):
        """Retain a new matched capture only for an eligible full planning window."""
        identity = choice["family_id"]
        controlled = original.get("input_snapshot", {}).get("problem", {})
        if (
            controlled.get("ev_work")
            or controlled.get("appliances")
            or controlled.get("thermal_work")
        ):
            return self._defer_comparison(
                identity,
                family,
                now,
                "Controlled-load realization is required for new model comparisons",
            )
        if now >= datetime.fromisoformat(original["valid_until"]):
            return False
        last = original["input_snapshot"]["problem"]["intervals"][-1]
        end = datetime.fromisoformat(last["start"]) + timedelta(hours=last["duration_h"])
        start = quarter(now) + SETTLEMENT_INTERVAL
        if end - start < timedelta(hours=MIN_DECISION_WINDOW_HOURS):
            return self._defer_comparison(
                identity, family, now, "A full-horizon plan is required for model comparison"
            )
        with self._comparison(
            {"operation": "capture", "original": original, "variant": choice, "now": now}
        ) as result:
            if result["status"] != "ok":
                return self._defer_comparison(identity, family, now, result["issue"])
            capture = result["value"]
            family.update(pending=version(capture), issue=None, retry_after=None)
            self.store.commit(identity, family, capture=capture)
            return True

    def _defer_comparison(self, identity, family, now, issue):
        """Keep the current family evidence and persist the next retry."""
        family["issue"] = issue
        family["retry_after"] = (now + timedelta(minutes=FAILED_CAPTURE_RETRY_MINUTES)).isoformat()
        self.store.commit(identity, family)
        return True

    @contextmanager
    def _comparison(self, payload):
        """Publish real comparisons only after their owning store accepts the result.

        The caller commits capture/evaluation evidence inside this context.
        Evidence still awaiting retry is skipped, not a failure or recovery.
        The caller marks an abandoned evaluation failed at its evidence deadline.
        Calculation or commit exceptions retain the failure episode and baseline
        availability.
        """
        if self.events is None:
            yield self._execute(payload)
            return
        from ..activities.events import Health

        subject = payload.get("variant") or payload.get("capture") or {}
        names = payload["original"].get("comparison_names", {})
        if subject.get("kind") == "demand":
            label, app_owned = "Household consumption", True
        else:
            captured = names.get(subject.get("source_id"))
            label, app_owned = (
                (captured, False) if captured is not None else ("Solar production", True)
            )
        context = {"label": label, **({"app_owned": True} if app_owned else {})}
        with self.events.thread_attempt(
            "models",
            "training",
            "Compare forecast models",
            failure="Model comparison failed. Baseline models remain active.",
            context=context,
        ) as identity:
            try:
                result = self._execute(payload)
                yield result
            except Exception:
                self.events.availability_thread(
                    "models",
                    Health.DEGRADED,
                    "Comparison evidence could not be accepted. Baseline models remain active.",
                )
                raise
            self._report_comparison_result(identity, result["status"])

    def _report_comparison_result(self, identity, status):
        """Publish the final outcome after the caller has finished retaining evidence."""
        from ..activities.events import Health, Outcome

        if self.stop.is_set():
            outcome = Outcome.INTERRUPTED
        else:
            outcome = {"ok": Outcome.COMPLETED, "pending": Outcome.SKIPPED}.get(
                status, Outcome.FAILED
            )
        if outcome == Outcome.COMPLETED:
            detail = "Forecast comparison evidence is available."
            health = Health.AVAILABLE
            availability = "Comparison evidence is available."
        elif outcome == Outcome.SKIPPED:
            detail = "Comparison evidence is pending. Baseline models remain active."
            health = Health.UNKNOWN
            availability = "Waiting for comparison evidence. Baseline models remain active."
        else:
            detail = "No new usable comparison evidence. Baseline models remain active."
            if outcome == Outcome.INTERRUPTED:
                health = Health.UNKNOWN
                availability = "Waiting for comparison evidence. Baseline models remain active."
            else:
                health = Health.DEGRADED
                availability = "Baseline models remain active without new comparison evidence."
        self.events.finish_thread(identity, outcome, detail, usable=outcome == Outcome.COMPLETED)
        self.events.availability_thread("models", health, availability)

    def _execute(self, payload):
        """Translate bounded process failure into explicit absent selection evidence, never a fabricated score."""
        try:
            timeout = (
                SHADOW_EVALUATION_TIMEOUT_SECONDS
                if payload["operation"] == "evaluate"
                else SHADOW_CAPTURE_TIMEOUT_SECONDS
            )
            result = run_child(calculate_in_child, payload, timeout, cancel=self.stop)
            if not isinstance(result, dict) or result.get("status") not in (
                "ok",
                "pending",
                "failed",
            ):
                raise ValueError("Invalid shadow worker result")
            return result
        except TimeoutError:
            return {"status": "pending", "issue": "Shadow worker timed out. Retained for retry"}
        except (OSError, RuntimeError, ValueError):
            if self.stop.is_set():
                return {
                    "status": "pending",
                    "issue": "Comparison interrupted for shutdown. Retained for retry",
                }
            return {
                "status": "failed",
                "issue": "Shadow worker unavailable. No new preference evidence",
            }

    def document(self, active):
        """Separate validated preference from the model actually used by the current forecast."""
        return {
            "policy": SELECTION_POLICY,
            "issue": self.issue,
            "explanation": "Household and appliance model selection uses original matched local-day forecast accuracy. Old HA history trains models but cannot invent uncaptured forecasts. Retained financial shadow costs are research evidence, not measured EMS savings. Solar retains its physical eligibility and source selection policy.",
            "models": [{**row, "active_model": active.get(row["scope"])} for row in self.rows],
        }
