"""Persist complete frozen forecast runs and their original retrieval receipts in the active solar store."""

from dataclasses import asdict
from datetime import datetime

from open_energy_planner.core.units import HOURS_PER_DAY
from open_energy_planner.weather.run import (
    FORECAST_RUN_RESPONSE_HOURS,
    HOUR,
    MAX_FORECAST_RUN_HOURS,
    SINGLE_RUNS_URL,
    ForecastWeatherRun,
)

from .model import WeatherHour, version

MAX_RUN_BLOCKS = MAX_FORECAST_RUN_HOURS // HOURS_PER_DAY + 1
RECEIPT_FIELDS = {
    "query",
    "data_reference",
    "model",
    "initialized_at",
    "received_at",
    "available_at",
    "location_version",
    "policy_version",
}


class ForecastWeatherCache:
    """Retain immutable request/run/site evidence without advancing incomplete or corrupt pointers."""

    def __init__(self, store):
        """Borrow the app-owned solar namespace and shared active database engine."""
        self.store = store

    @staticmethod
    def _index(query):
        """Bind a cache pointer to the entire normalized provider request and simulation origin."""
        return "forecast-weather-index-" + version(query) + ".json"

    def present(self, queries):
        """Find exact retained pointers in one bounded query before validating original values."""
        names = {identity: self._index(query) for identity, query in queries.items()}
        try:
            retained = self.store.documents.read_many(names.values())
        except (ValueError, KeyError, TypeError):
            # Isolate a corrupt pointer so other originals can still be restored individually.
            retained = {name for name in names.values() if self.store.documents.exists(name)}
        return {identity for identity, name in names.items() if name in retained}

    @staticmethod
    def _values(run):
        """Keep immutable physical values separate from their one actual retrieval receipt."""
        values = []
        for row in run.hours:
            value = asdict(row)
            value["start"] = row.start.isoformat()
            value.pop("received_at")
            values.append(value)
        return values

    def read(self, query, origin=None):
        """Restore complete original values and clocks, failing closed on any retained corruption."""
        pointer = self._index(query)
        if not self.store.documents.exists(pointer):
            return None
        try:
            receipt = self._read_receipt(pointer, query)
            values = self._read_values(query, receipt["data_reference"])
            received = datetime.fromisoformat(receipt["received_at"])
            rows = tuple(
                WeatherHour(
                    **{**value, "start": datetime.fromisoformat(value["start"])},
                    received_at=received,
                )
                for value in values
            )
            run = ForecastWeatherRun(
                **{
                    field: receipt[field]
                    for field in ("model", "location_version", "policy_version")
                },
                initialized_at=datetime.fromisoformat(receipt["initialized_at"]),
                forecast_origin=origin,
                received_at=received,
                available_at=datetime.fromisoformat(receipt["available_at"])
                if receipt["available_at"] is not None
                else None,
                hours=rows,
            )
            self._matches(query, run)
            return run
        except (KeyError, TypeError, IndexError, OverflowError, AttributeError) as error:
            raise ValueError("Invalid retained frozen solar forecast") from error

    def _read_receipt(self, pointer, query):
        """Verify the pointer, receipt hash and exact normalized query before loading values."""
        reference = self.store.documents.read(pointer)
        if not isinstance(reference, str) or len(reference) != 64:
            raise ValueError("Invalid frozen solar forecast pointer")
        receipt = self.store.documents.read("forecast-weather-receipt-" + reference + ".json")
        if not isinstance(receipt, dict) or set(receipt) != RECEIPT_FIELDS:
            raise ValueError("Invalid frozen solar forecast receipt")
        if version(receipt) != reference or receipt["query"] != query:
            raise ValueError("Invalid frozen solar forecast receipt")
        return receipt

    def _read_values(self, query, data_reference):
        """Verify the bounded manifest and the digest of all stored hours in their original order."""
        blocks = self._read_manifest_blocks(data_reference)
        values = []
        bodies = self.store.read_block_batch(block["block"] for block in blocks)
        for block, body in zip(blocks, bodies, strict=True):
            values.extend(self._checked_block_hours(block, body))
            if len(values) > MAX_FORECAST_RUN_HOURS:
                raise ValueError("Frozen solar forecast cache is too large")
        if version({"query": query, "hours": values}) != data_reference:
            raise ValueError("Frozen solar forecast values changed")
        return values

    def _read_manifest_blocks(self, data_reference):
        """Admit only a bounded manifest of original unowned weather blocks."""
        manifest = self.store.documents.read("forecast-weather-data-" + data_reference + ".json")
        if not isinstance(manifest, dict) or set(manifest) != {"entity_id", "blocks"}:
            raise ValueError("Invalid frozen solar forecast manifest")
        if manifest["entity_id"] is not None:
            raise ValueError("Invalid frozen solar forecast manifest")
        blocks = manifest["blocks"]
        if not isinstance(blocks, list) or not 1 <= len(blocks) <= MAX_RUN_BLOCKS:
            raise ValueError("Invalid frozen solar forecast manifest")
        return blocks

    @staticmethod
    def _checked_block_hours(block, body):
        """Require an immutable value block without entity ownership or observation receipts."""
        if not isinstance(body, dict) or set(body) != {"entity_id", "hours"}:
            raise ValueError("Invalid frozen solar forecast block")
        if version(body) != block["block"]:
            raise ValueError("Invalid frozen solar forecast block")
        if (
            body["entity_id"] is not None
            or block["receipts"]
            or not isinstance(body["hours"], list)
        ):
            raise ValueError("Invalid frozen solar forecast block")
        return body["hours"]

    @staticmethod
    def _matches(query, run):
        """Reject source/model/time substitution even when its physical values happen to match."""
        if (
            query["url"] != SINGLE_RUNS_URL
            or not ForecastWeatherCache._matches_provider_parameters(query["params"], run)
            or query["model"] != run.model
            or query["initialized_at"] != run.initialized_at.isoformat()
            or query["location_version"] != run.location_version
            or query["policy"] != run.policy_version
        ):
            raise ValueError("Frozen solar forecast request mismatch")
        ForecastWeatherCache._require_original_hours(run)

    @staticmethod
    def _matches_provider_parameters(parameters, run):
        """Bind the provider's original request parameters to the frozen run."""
        return (
            parameters["models"] == run.model
            and parameters["run"] == run.initialized_at.strftime("%Y-%m-%dT%H:%M")
            and parameters["forecast_hours"] == FORECAST_RUN_RESPONSE_HOURS
        )

    @staticmethod
    def _require_original_hours(run):
        """Require the entire original timeline, beyond the requested simulation horizon."""
        if len(run.hours) != FORECAST_RUN_RESPONSE_HOURS - 1:
            raise ValueError("Frozen solar forecast request mismatch")
        if any(
            row.start != run.initialized_at + index * HOUR for index, row in enumerate(run.hours)
        ):
            raise ValueError("Frozen solar forecast request mismatch")

    def write(self, query, run):
        """Install a fully validated first receipt atomically while preserving original retained evidence."""
        if not isinstance(run, ForecastWeatherRun):
            raise TypeError("Invalid frozen solar forecast run")
        self._matches(query, run)
        values = self._values(run)
        data_reference = version({"query": query, "hours": values})
        receipt = {
            "query": query,
            "data_reference": data_reference,
            "model": run.model,
            "initialized_at": run.initialized_at.isoformat(),
            "received_at": run.received_at.isoformat(),
            "available_at": run.available_at.isoformat() if run.available_at is not None else None,
            "location_version": run.location_version,
            "policy_version": run.policy_version,
        }
        reference = version(receipt)
        with self.store.transaction():
            previous = self.read(query, run.forecast_origin)
            if previous is not None:
                if self._values(previous) != values or previous.available_at != run.available_at:
                    raise ValueError("Frozen solar forecast changed")
                return previous
            self.store.archive_series("forecast-weather-data", data_reference, values)
            self.store.archive("forecast-weather-receipt", reference, receipt)
            self.store.documents.write(self._index(query), reference)
        return run
