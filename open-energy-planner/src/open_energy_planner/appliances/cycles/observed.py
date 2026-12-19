"""Keep measured running evidence distinct from authenticated physical execution feedback."""

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta

from open_energy_planner.demand.calculation.model import digest

from .learning import SAMPLE_SECONDS
from .model import ApplianceWork, instant, restore_profile

OBSERVATION_MAX_AGE_SECONDS = 2 * SAMPLE_SECONDS


@dataclass(frozen=True)
class HistoryObservation:
    """One measured observation from the current Recorder energy and power pair."""

    pair: tuple[str, str]
    rows: list
    cycles: list
    activity: dict
    observed_until: datetime | None = None
    raw_power: tuple | list = ()


def _new_recent_observation(previous, observed_until, now):
    """Admit only forward-moving evidence within the live observation window."""
    if previous and observed_until <= instant(previous["observed_until"]):
        return False
    return timedelta(0) <= now - observed_until <= timedelta(seconds=OBSERVATION_MAX_AGE_SECONDS)


def _keep_running_observation(current, previous, power_entity, learned_profile):
    """Freeze a copy of the profile at the observed start and retain it on later updates."""
    same_start = previous and previous["started_at"] == current["started_at"]
    retained = {
        **current,
        "power_entity": power_entity,
        "profile": deepcopy(previous.get("profile") if same_start else learned_profile),
    }
    if same_start and previous.get("remaining_profile_uncertain"):
        retained["remaining_profile_uncertain"] = True
    return retained


def observe(settings, evidence, now):
    """Persist recent evidence and return whether a new running observation was accepted.

    Historical batches never overwrite a newer observation. Unknown data never
    confirms completion. A learned profile is frozen when a new run is observed.
    This record cannot authorize starts or synthesize task feedback.
    """
    if not evidence.rows and evidence.observed_until is None:
        return False
    observed_until = evidence.observed_until or instant(evidence.rows[-1]["at"]) + timedelta(
        seconds=SAMPLE_SECONDS
    )
    previous = settings.get("observed_run")
    if not _new_recent_observation(previous, observed_until, now):
        return False
    if evidence.activity.get("running"):
        settings["observed_run"] = _keep_running_observation(
            evidence.activity["running"], previous, evidence.pair[1], settings.get("profile")
        )
        return True
    if previous and previous["status"] not in ("complete", "idle"):
        settings["observed_run"] = _finish_observation(
            previous, evidence.cycles, evidence.activity, observed_until
        )
    return False


def _finish_observation(previous, cycles, activity, observed_until):
    """Close the prior observation with a matching completed cycle or quiet evidence.

    The saved start must be a timezone-aware ISO timestamp and cycle endpoints
    must be comparable to it. Invalid timestamps or incompatible endpoints may
    raise. Without a matching cycle or quiet evidence, the observation is uncertain.
    """
    closed = any(start <= instant(previous["started_at"]) < end for start, end, _ in cycles)
    return {
        **previous,
        "observed_until": observed_until.isoformat(),
        "status": "complete" if closed else "idle" if activity.get("quiet") else "uncertain",
    }


def work(entity, run, now):
    """Return a fixed remaining profile only while recent observed evidence supports its timing.

    Retain the measured start and frozen shape. Elapsed phases are integrated
    out by the existing fixed-work solver. Exhausted profiles and stale evidence
    retain ordinary forecasts, while unresolved observations still block starts.
    """
    if run.get("remaining_profile_uncertain"):
        return None
    value = run.get("profile")
    if not value or now - instant(run["observed_until"]) > timedelta(
        seconds=OBSERVATION_MAX_AGE_SECONDS
    ):
        return None
    cycle = restore_profile(value)
    start = instant(run["started_at"])
    end = start + timedelta(seconds=cycle.duration_seconds)
    if end <= now:
        return None
    return ApplianceWork(
        "observed-" + digest([entity, run["started_at"]])[:40], entity, start, end, cycle, start
    )
