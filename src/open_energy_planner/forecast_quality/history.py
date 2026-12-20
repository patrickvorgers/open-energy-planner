"""Retain bounded Recorder evidence on the app's active SQLAlchemy database."""

from datetime import UTC, datetime, timedelta
from itertools import pairwise

from open_energy_planner.demand.calculation.model import digest
from open_energy_planner.forecast_quality.policy import (
    DAY,
    HISTORY_ERRORS,
    HISTORY_LOOKBACK_DAYS,
    HISTORY_RETRY_MINUTES,
    HOUR,
    RECORDER_DELAY_MINUTES,
)
from open_energy_planner.history.wire import parse_history


def _already_requested(previous, end, now):
    """Skip completed receipts and defer a failed source's retry until it is due."""
    if previous is None:
        return False
    requested_end, retry_at = previous
    return requested_end == end and (retry_at is None or now < retry_at)


class HistoryArchive:
    """Own hourly receipt admission and immutable daily blocks, independently of model training."""

    def __init__(self, documents):
        """Borrow the app-owned document namespace. Live retry state is deliberately not restored."""
        self.documents = documents
        self.attempts = {}

    def request(self, now, sources):
        """Refresh recent completed hours once per hour and source. Missing meters cannot starve others."""
        return self.service_request(now, sources)[0]

    def service_request(self, now, sources):
        """Distinguish a completed or inactive window from requests waiting for retry."""
        retry_pending = False
        end = (now.astimezone(UTC) - timedelta(minutes=RECORDER_DELAY_MINUTES)).replace(
            minute=0, second=0, microsecond=0
        )
        for source in sources:
            previous = self.attempts.get(source["version"])
            if _already_requested(previous, end, now):
                retry_pending |= previous[1] is not None
                continue
            body = {
                "entity_id": source["entity_id"],
                "start": (end - timedelta(days=HISTORY_LOOKBACK_DAYS) - HOUR).isoformat(),
                "end": end.isoformat(),
                "configuration_version": source["version"],
            }
            return {**body, "version": digest(body)}, True
        return None, retry_pending

    def receive(self, pending, body, now):
        """Archive an exact admitted range atomically. Corrections never overwrite retained block versions."""
        start, end = (datetime.fromisoformat(pending[key]) for key in ("start", "end"))
        if body.get("request_version") != pending["version"]:
            raise ValueError("Forecast history request changed")
        if set(body) == {"request_version", "error"} and body["error"] in HISTORY_ERRORS:
            self.attempts[pending["configuration_version"]] = (
                end,
                now + timedelta(minutes=HISTORY_RETRY_MINUTES),
            )
            return
        history = parse_history(body)
        if history.entity_id != pending["entity_id"] or any(
            not start <= hour.start < end for hour in history.hours
        ):
            raise ValueError("Forecast history source or range changed")
        by_day = {}
        for hour in history.hours:
            by_day.setdefault(hour.start.date().isoformat(), []).append(
                [hour.start.isoformat(), hour.total_kwh, hour.meter_kwh]
            )
        window = start, end
        days = self._affected_days(pending["configuration_version"], window, by_day)
        receipt = {"received_at": now.isoformat(), "request": pending}
        self._store_days(days, window, receipt)
        self.attempts[pending["configuration_version"]] = end, None

    def _store_days(self, days, window, receipt):
        """Install every affected day using one consistent set of original pointers and blocks."""
        entity = receipt["request"]["entity_id"]
        with self.documents.transaction():
            previous = self.documents.read_many(days)
            references = {old["block"] for old in previous.values() if old}
            blocks = self.documents.read_many(references)
            if references.difference(blocks):
                raise FileNotFoundError("Archived document is missing")
            for name, incoming in days.items():
                old = previous.get(name)
                retained = blocks[old["block"]]["hours"] if old else []
                rows = _replacement_hours(retained, incoming, window)
                self._write_day(name, {"entity_id": entity, "hours": rows}, receipt, blocks)

    def _affected_days(self, version, window, by_day):
        """Map every UTC day touched by the request to its admitted replacement rows."""
        start, end = window
        day = start.replace(hour=0)
        days = {}
        while day < end:
            date = day.date().isoformat()
            days[self._pointer(version, date)] = by_day.get(date, [])
            day += DAY
        return days

    def _write_day(self, name, block, receipt, retained_blocks):
        """Publish the immutable replacement block and retain its receipt in the day pointer."""
        block_name = "quality-block-" + digest(block) + ".json"
        if block_name not in retained_blocks and not self.documents.exists(block_name):
            self.documents.write(block_name, block)
        self.documents.write(name, {"block": block_name, **receipt})

    def read(self, binding, start, end):
        """Read only requested days and contiguous cumulative endpoints. No interpolation or zero filling."""
        hours, receipts, pointers = {}, [], []
        day = (start - HOUR).replace(hour=0, minute=0, second=0, microsecond=0)
        while day < end:
            pointers.append(self._pointer(binding["version"], day.date().isoformat()))
            day += DAY
        # One pointer snapshot prevents a concurrent correction mixing cumulative baselines across midnight.
        for receipt in self.documents.read_many(pointers).values():
            block = self.documents.read(receipt["block"])
            if block["entity_id"] != binding["entity_id"]:
                raise ValueError("Forecast measurement binding changed")
            receipts.append(receipt["received_at"])
            for instant, total, _meter in block["hours"]:
                instant = datetime.fromisoformat(instant)
                if start - HOUR <= instant < end:
                    hours[instant] = total
        return _contiguous_deltas(hours, start), max(receipts) if receipts else None

    @staticmethod
    def _pointer(version, day):
        """Address one bounded source/day without a global archive listing or unbounded index."""
        return "quality-history-" + version + "-" + day + ".json"


def _replacement_hours(retained, incoming, window):
    """Keep retained endpoints outside the updated half-open UTC window."""
    start, end = window
    return sorted(
        [row for row in retained if not start <= datetime.fromisoformat(row[0]) < end] + incoming
    )


def _contiguous_deltas(hours, start):
    """Use adjacent cumulative endpoints without filling gaps or metering resets."""
    deltas = {}
    for left, right in pairwise(sorted(hours)):
        if right - left == HOUR and hours[right] >= hours[left] and right >= start:
            deltas[right] = hours[right] - hours[left]
    return deltas
