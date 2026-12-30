"""Own the immutable daily forecast evidence and its pending capture."""

from datetime import datetime, timedelta

from open_energy_planner.core.calendar import day_window
from open_energy_planner.demand.calculation.model import digest, quantity
from open_energy_planner.forecast_quality.calculation.metrics import integral
from open_energy_planner.forecast_selection.calculation.accuracy import (
    HOUR,
    MAX_ACCURACY_LOOKBACK_DAYS,
    comparison_hours,
)
from open_energy_planner.storage.document_reference import accuracy_capture_references


class DailyCaptureArchive:
    """Read or freeze original local-day forecasts for one evidence family."""

    def __init__(self, documents, family, timezone):
        """Bind retained evidence to its installation timezone and model family."""
        self.documents = documents
        self.family = family
        self.timezone = timezone
        self.prefix = "accuracy-day-" + family + "-"
        self.pointer = "accuracy-pending-" + family + ".json"

    def update_pending(self, forecasts, now, today):
        """Freeze elapsed evidence once, then stage the next complete local day."""
        self._freeze_pending(today)
        tomorrow = today + timedelta(days=1)
        hours, end = comparison_hours(tomorrow, self.timezone)
        predictions = _hourly_predictions(forecasts, hours, now)
        if set(predictions) != set(forecasts) or "baseline" not in predictions:
            return None
        capture = {
            "family": self.family,
            "day": tomorrow.isoformat(),
            "timezone": self.timezone,
            "issued_at": now.isoformat(),
            "hours": [hour.isoformat() for hour in hours],
            "predictions": predictions,
            "forecasts": forecasts,
        }
        self._write(self.pointer, {"capture": capture, "version": digest(capture)})
        return end.isoformat()

    def _freeze_pending(self, today):
        """Validate mutable evidence as strictly as a frozen capture before persisting it."""
        if not self.documents.exists(self.pointer):
            return
        pending = self.documents.read(self.pointer)
        day = datetime.fromisoformat(pending["capture"]["day"]).date()
        self._checked_capture(pending, day)
        if day <= today:
            target = self.prefix + day.isoformat() + ".json"
            if not self.documents.exists(target):
                self._write(target, pending)

    def _write(self, target, envelope):
        """Publish the comparison and its declared original forecasts in the same write."""
        self.documents.write(target, envelope, references=accuracy_capture_references(envelope))

    def _checked_capture(self, envelope, day):
        """Check evidence identity before admitting its forecasts to scoring."""
        record = envelope["capture"]
        if (
            envelope["version"] != digest(record)
            or record["family"] != self.family
            or record["day"] != day.isoformat()
            or record["timezone"] != self.timezone
        ):
            raise ValueError("Daily forecast evidence differs")
        _check_predictions(record, day, self.timezone)
        return record

    def _completed_dates(self, today, now):
        """Yield completed local days newest first, with exact archive keys."""
        for offset in range(MAX_ACCURACY_LOOKBACK_DAYS):
            day = today - timedelta(days=offset)
            hours, end = comparison_hours(day, self.timezone)
            if end <= now:
                yield day, hours, self.prefix + day.isoformat() + ".json"

    def retained(self, today, now, *, all_days):
        """Batch the complete device scan while preserving the lazy household early exit."""
        dates = self._completed_dates(today, now)
        if all_days:
            dates = tuple(dates)
            envelopes = self.documents.read_many(path for _, _, path in dates)
            for day, hours, path in dates:
                if path in envelopes:
                    yield day, hours, self._checked_capture(envelopes[path], day)
            return
        for day, hours, path in dates:
            if self.documents.exists(path):
                yield day, hours, self._checked_capture(self.documents.read(path), day)


def _check_predictions(record, day, timezone):
    """Require the original issue time and complete hourly energy for every model."""
    hours, _end = comparison_hours(day, timezone)
    start, _end = day_window(day.isoformat(), timezone)
    issued = datetime.fromisoformat(record["issued_at"])
    if (
        issued.utcoffset() is None
        or issued > start
        or record["hours"] != [hour.isoformat() for hour in hours]
        or "baseline" not in record["predictions"]
    ):
        raise ValueError("Daily forecast evidence differs")
    for values in record["predictions"].values():
        if len(values) != len(hours):
            raise ValueError("Daily forecast coverage differs")
        for value in values:
            quantity(value)


def _hourly_predictions(forecasts, hours, now):
    """Project complete forecast vectors without admitting future issues."""
    predictions = {}
    for name, forecast in forecasts.items():
        issued = datetime.fromisoformat(forecast["issued_at"])
        if issued.utcoffset() is None or issued > now:
            raise ValueError("Future forecast issue time")
        values = [integral(forecast["steps"], hour, hour + HOUR) for hour in hours]
        if any(value is None for value in values):
            continue
        for value in values:
            quantity(value)
        predictions[name] = values
    return predictions
