"""Project completed appliance observations into their original durable archive identities."""

from dataclasses import asdict, dataclass
from datetime import timedelta

from open_energy_planner.appliances.cycles.evidence import measured
from open_energy_planner.appliances.cycles.learning import statistics_profile
from open_energy_planner.appliances.cycles.model import instant
from open_energy_planner.demand.calculation.model import digest


@dataclass(frozen=True)
class SampledArchive:
    """Original sampled readings and their source resolution for one import."""

    source: tuple[str, str | None]
    rows: list | None
    hourly: bool
    synthetic: bool

    def statistics(self, cycle):
        """Decode fine statistics only when their original sample rows are available."""
        if self.hourly or self.rows is None:
            return None
        started, completed, points = cycle
        result = statistics_profile(self.rows, started, completed, points, synthetic=self.synthetic)
        return asdict(result)

    def identity(self, cycle, statistics):
        """Keep resolution in the key even when sampled time ranges agree."""
        started, completed, _points = cycle
        parts = [*self.source, started.isoformat(), completed.isoformat()]
        if statistics is not None:
            parts.append(statistics)
        identity = digest(parts)
        prefix = "appliance-hourly-" if self.hourly else "appliance-detected-"
        return prefix + identity, identity

    def document(self, cycle, identity, statistics):
        """Retain the original samples only for new archive rows."""
        entity, power_entity = self.source
        started, completed, points = cycle
        return {
            "id": identity,
            "entity_id": entity,
            "power_entity": power_entity,
            "started_at": started.isoformat(),
            "completed_at": completed.isoformat(),
            "points": points,
            "synthetic": self.synthetic,
            **self._metadata(cycle, statistics),
        }

    def _metadata(self, cycle, statistics):
        """Include measured power only for valid fine statistics."""
        if self.hourly:
            return {"quality": "hourly_estimate"}
        if statistics is None:
            return {}
        started, completed, _points = cycle
        return {
            "quality": "five_minute_statistics",
            "profile": statistics,
            "mean_power": [row for row in self.rows if started <= instant(row["at"]) < completed],
        }

    def cached(self, body):
        """Keep the decoded profile in memory and persist only the original observation."""
        cached = dict(body)
        learned = measured(cached)
        if not self.hourly:
            body["energy_kwh"] = learned.energy_kwh
        return cached


@dataclass(frozen=True)
class RecorderArchive:
    """One original Recorder capture and decoded power curve shared by its cycle records."""

    source: dict
    power_curve: list
    frame: str
    coverage: dict

    @classmethod
    def from_capture(cls, body, result, coverage):
        """Derive the frame key from the original capture document."""
        return cls(
            body,
            result["power_curve"],
            "appliance-state-history-" + digest(body) + ".json",
            coverage,
        )

    def cycle_identity(self, cycle):
        """Bind retained evidence to the exact cycle and whether it was continuously observed."""
        from .report_coverage import covers

        followed = covers(
            self.coverage,
            instant(cycle["started_at"]) - timedelta(minutes=30),
            instant(cycle["completed_at"]) + timedelta(minutes=30),
        )
        identity = digest(
            [
                self.source["entity_id"],
                self.source["power_entity"],
                cycle["started_at"],
                cycle["completed_at"],
                asdict(cycle["profile"]) if cycle["profile"] else None,
                followed,
            ]
        )
        return identity, followed

    def record(self, cycle, identity, followed):
        """Attach original samples and coverage to an exactly identified Recorder cycle."""
        has_profile = cycle["profile"] is not None
        record = {
            "id": identity,
            "entity_id": self.source["entity_id"],
            "power_entity": self.source["power_entity"],
            "started_at": cycle["started_at"],
            "completed_at": cycle["completed_at"],
            "quality": "recorder_state",
            "synthetic": self.source["synthetic"],
            "history_ref": self.frame,
            "training_usable": has_profile and followed,
            "observation_coverage": followed,
            "profile": asdict(cycle["profile"]) if cycle["profile"] else None,
            "points": self._cycle_points(cycle),
        }
        if has_profile and not followed:
            record["rejection"] = "not_observed"
        return record

    def _cycle_points(self, cycle):
        """Keep readings that lie within the cycle's inclusive actual boundaries."""
        return [
            row
            for row in self.power_curve
            if instant(cycle["started_at"]) <= instant(row["at"]) <= instant(cycle["completed_at"])
        ]
