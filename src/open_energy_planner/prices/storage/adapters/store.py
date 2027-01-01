"""Validated normalized-price versions and current pointers in the active database."""

from open_energy_planner.prices.adapters._parsing import price_rows, stamp
from open_energy_planner.prices.model import (
    MAX_PRICE_SERIES,
    PriceBasis,
    PriceKind,
    PricePoint,
    PriceSeries,
)
from open_energy_planner.prices.policy import ForecastRefreshClock

ARCHIVE_HASH_LENGTH = 64


class PriceStore:
    """Normalized-price cache plus immutable source-version documents.

    The shared document adapter owns SQL transactions. No raw API secrets or
    provider payloads are retained. A failed pointer
    replacement cannot install an uncommitted in-memory source response.
    """

    def __init__(self, documents):
        """Bind the price document namespace without opening files or owning an engine."""
        self.documents = documents
        self.current_name = "current.json"

    def load(self):
        """Load and validate the normalized cache, returning empty for a missing pointer.

        Reject corrupt references or versions. For SQL-backed storage, replay
        the loaded sources into the published settlement projection in a
        transaction before returning.
        """
        try:
            references = self.documents.read(self.current_name)
        except FileNotFoundError:
            return ()
        if not isinstance(references, list) or len(references) > MAX_PRICE_SERIES:
            raise ValueError("Expected a bounded price reference list")
        series = tuple(self._read(name) for name in references)
        if hasattr(self.documents, "engine"):
            from open_energy_planner.prices.storage.adapters.published import retain

            with self.documents.transaction():
                retain(self.documents.pending.connection, series)
        return series

    def _read(self, name):
        """Validate an archive reference, its object structure and canonical content hash."""
        if (
            not isinstance(name, str)
            or len(name) != ARCHIVE_HASH_LENGTH
            or any(candidate not in "0123456789abcdef" for candidate in name)
        ):
            raise ValueError("Invalid price archive reference")
        return self._decode(name, self.documents.read(f"{name}.json"))

    def _decode(self, name, data):
        """Rebuild normalized evidence and verify its exact immutable identity."""
        if not isinstance(data, dict):
            raise TypeError("Expected a price archive object")
        points = tuple(
            PricePoint(
                stamp(price_row["start"]),
                stamp(price_row["end"]),
                price_row["value"],
                PriceKind(price_row["kind"]),
                price_row["native_resolution_minutes"],
                price_row.get("export_value"),
            )
            for price_row in price_rows(data.pop("points"))
        )
        for key in ("received_at", "issued_at", "expires_at"):
            data[key] = stamp(data[key]) if data[key] else None
        data["basis"] = PriceBasis(data.get("basis", PriceBasis.MARKET))
        value = PriceSeries(**data, points=points)
        if value.version != name:
            raise ValueError("Price archive hash mismatch")
        return value

    def load_refresh_clocks(self, market_area):
        """Read the optional durable schedule independently of immutable price evidence."""
        try:
            anchors = self.documents.read(f"refresh-anchors-{market_area}.json")
        except FileNotFoundError:
            return {}
        if not isinstance(anchors, dict) or len(anchors) > MAX_PRICE_SERIES:
            raise ValueError("Invalid price refresh anchors")
        return {
            source_id: ForecastRefreshClock(
                stamp(row["anchor"]), stamp(row["received_at"]), row["version"]
            )
            for source_id, row in anchors.items()
        }

    def save(self, series, *, refresh_clocks=None):
        """Write immutable versions before atomically advancing the current cache reference list."""
        with self.documents.transaction():
            if len(series) > MAX_PRICE_SERIES:
                raise ValueError("Too many cached price sources")
            self._retain_versions(series)
            if refresh_clocks is not None:
                market_area, clocks = refresh_clocks
                self._replace(
                    f"refresh-anchors-{market_area}.json",
                    {
                        source_id: {
                            "anchor": clock.anchor.isoformat(),
                            "received_at": clock.received_at.isoformat(),
                            "version": clock.version,
                        }
                        for source_id, clock in clocks.items()
                    },
                )
            self._replace(self.current_name, [series_item.version for series_item in series])
            if hasattr(self.documents, "engine"):
                from open_energy_planner.prices.storage.adapters.published import retain

                retain(self.documents.pending.connection, series)

    def _retain_versions(self, series):
        """Check retained documents together and write each missing identity once."""
        by_name = {}
        for source in series:
            by_name.setdefault(f"{source.version}.json", source)
        try:
            existing = self.documents.read_many(by_name)
            for name, data in existing.items():
                self._decode(by_name[name].version, data)
        except (ValueError, TypeError, KeyError) as error:
            raise OSError("Existing price archive is unusable") from error
        for name, source in by_name.items():
            if name not in existing:
                self._replace(name, source.document())

    def _replace(self, path, data):
        """Write through the configured archive, with SQL transactions owned by the store operation."""
        self.documents.write(path, data)
