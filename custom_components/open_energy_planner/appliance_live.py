"""Coalesce observed HA states independently of the daily Recorder statistics reader."""

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from aiohttp import ClientError
from homeassistant.core import callback
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.util import dt as dt_util

from .appliance_history import _selected_source_pairs
from .appliance_raw_history import MAX_RAW_STATES, RAW_WINDOW_HOURS, _bounded_history, capture

SOURCE_REFRESH_INTERVAL = timedelta(minutes=1)
HEARTBEAT_INTERVAL = timedelta(minutes=5)
RECOVERY_RETRY_INTERVAL = timedelta(minutes=5)
REPORT_DELAY_SECONDS = 3
_LOGGER = logging.getLogger(__name__)


def _point(state):
    """Keep the original event boundary and unknown states without inventing a measurement."""
    return {
        "at": state.last_updated.isoformat(),
        "state": state.state,
        "unit": state.attributes.get("unit_of_measurement"),
    }


def _after_sensor_gap(previous, current):
    """Recognize a resuming sensor without interpreting unknown readings as idle."""
    if previous is None or current is None or current.state in ("unknown", "unavailable"):
        return False
    return previous.state in ("unknown", "unavailable") or (
        current.last_reported - previous.last_reported > 2 * HEARTBEAT_INTERVAL
    )


@dataclass
class SourceReports:
    """Track only the selected pair's bounded original-time live frame."""

    pair: tuple[str, str]
    rows: dict = field(default_factory=dict)
    recover: bool = True
    recovery_after: datetime | None = None
    omitted_through: str = ""
    last_sent: datetime | None = None

    def append(self, entity, point):
        """Keep latest same-instant value and bound the stream before its next upload."""
        rows = self.rows.setdefault(entity, {})
        rows[point["at"]] = point
        if len(rows) > MAX_RAW_STATES:
            omitted = min(rows)
            rows.pop(omitted)
            self.omitted_through = max(self.omitted_through, omitted)

    def merge(self, recovered):
        """Fill the initial Recorder gap while retaining newer event values."""
        if recovered is None:
            return
        if recovered["limited"]:
            self.omitted_through = max(self.omitted_through, recovered["end"])
        for entity, kind in zip(self.pair, ("energy_states", "power_states"), strict=True):
            for point in recovered[kind]:
                if point["at"] not in self.rows.get(entity, {}):
                    self.append(entity, point)

    def finish_recovery(self, recovered, recorder_available):
        """Retain a failed bounded read without clearing a new gap that arrived during it."""
        self.recovery_after = None
        if recovered is None and recorder_available:
            self.recover = True
            self.recovery_after = dt_util.utcnow() + RECOVERY_RETRY_INTERVAL

    def report(self, coordinator, synthetic):
        """Prune to the bounded wire window with one genuine carry-in per source."""
        cutoff = (dt_util.utcnow() - timedelta(hours=RAW_WINDOW_HOURS)).isoformat()
        result = {}
        for entity, rows in self.rows.items():
            older = [key for key in rows if key < cutoff]
            for key in sorted(older)[:-1]:
                rows.pop(key)
            result[entity] = list(rows.values())
        for entity in self.pair:
            result.setdefault(entity, [])
        body = _bounded_history(coordinator, self.pair, synthetic, result)
        if body is not None:
            body.update(
                observation_only=True, limited=body["limited"] or self.omitted_through >= cutoff
            )
        return body


class ApplianceLiveReports:
    """Own HA subscriptions and an independent coalesced uploader for live cycle evidence."""

    def __init__(self, coordinator):
        """Bind the existing integration session and its authenticated app client."""
        self.coordinator = coordinator
        self.hass = coordinator.hass
        self.sources = {}
        self.pending = set()
        self.listeners = None
        self.interval = None
        self.debounce = None
        self.sync_task = None
        self.upload_task = None
        self.recovery_task = None
        self.closed = False

    def start(self):
        """Refresh ownership immediately and maintain bounded idle freshness thereafter."""
        self.interval = async_track_time_interval(
            self.hass, self._schedule_sync, SOURCE_REFRESH_INTERVAL
        )
        self._schedule_sync()

    @callback
    def _schedule_sync(self, _now=None):
        """Keep start and refresh under one task owner."""
        if not self.closed and (self.sync_task is None or self.sync_task.done()):
            self.sync_task = self.hass.async_create_background_task(
                self.sync(), "OEP live appliance sources"
            )

    async def sync(self):
        """Refresh selected sources without relying on or waiting for the learning round."""
        try:
            consumers = await self.coordinator.client.request("GET", "/v1/consumers?view=settings")
        except (ClientError, OSError, ValueError, RuntimeError):
            return
        pairs = set(_selected_source_pairs(consumers))
        if self.closed:
            return
        if self.sources.keys() != pairs:
            self._bind(pairs)
        self._queue_heartbeats(dt_util.utcnow())
        self._schedule_recovery()

    def _queue_heartbeats(self, now):
        """Keep idle observations fresh without reading Recorder."""
        for pair, source in self.sources.items():
            if source.last_sent is None or now - source.last_sent >= HEARTBEAT_INTERVAL:
                self.pending.add(pair)
        self._schedule_upload()

    def _schedule_recovery(self):
        """Admit one owner for Recorder gap recovery across the selected sources."""
        if self.recovery_task is None or self.recovery_task.done():
            now = dt_util.utcnow()
            candidates = [
                source
                for source in self.sources.values()
                if source.recover
                and (source.recovery_after is None or source.recovery_after <= now)
            ]
            if candidates:
                self.recovery_task = self.hass.async_create_background_task(
                    self._recover(candidates), "OEP bounded appliance recovery"
                )

    async def _recover(self, candidates):
        """Recover one pair at a time without delaying live publication from any pair."""
        for source in candidates:
            if self.closed or self.sources.get(source.pair) is not source:
                continue
            source.recover = False
            try:
                recovered = await capture(self.coordinator, *source.pair, self._synthetic(source))
            except (ClientError, OSError, ValueError, RuntimeError):
                _LOGGER.debug("Bounded appliance history recovery unavailable")
                recovered = None
            source.finish_recovery(recovered, "recorder" in self.hass.config.components)
            if recovered is not None and self.sources.get(source.pair) is source:
                source.merge(recovered)
                self.pending.add(source.pair)
                self._schedule_upload()

    def _bind(self, pairs):
        """Replace obsolete subscriptions and seed new pairs from real current HA states."""
        if self.listeners:
            self.listeners()
        self.sources = {pair: self.sources.get(pair) or SourceReports(pair) for pair in pairs}
        entities = {entity for pair in pairs for entity in pair}
        self.listeners = (
            async_track_state_change_event(self.hass, entities, self._changed) if entities else None
        )
        for source in self.sources.values():
            self._sample_current(source)

    def _sample_current(self, source):
        """Retain actual original timestamps even when the value has not recently changed."""
        for entity in source.pair:
            if (state := self.hass.states.get(entity)) is not None:
                source.append(entity, _point(state))

    @callback
    def _changed(self, event):
        """Record both sensor streams immediately and defer their network transport."""
        entity = event.data["entity_id"]
        state = event.data.get("new_state")
        recover = _after_sensor_gap(event.data.get("old_state"), state)
        for pair, source in self.sources.items():
            if entity not in pair:
                continue
            if state is None:
                source.append(
                    entity,
                    {"at": event.time_fired.isoformat(), "state": "unavailable", "unit": None},
                )
            else:
                source.append(entity, _point(state))
                source.recover |= recover
            self.pending.add(pair)
        self._schedule_upload()

    def _schedule_upload(self):
        """Batch events within a fixed delay without postponing a busy sensor indefinitely."""
        if self.closed or not self.pending or self.debounce is not None:
            return
        if self.upload_task is None or self.upload_task.done():
            self.debounce = self.hass.loop.call_later(REPORT_DELAY_SECONDS, self._send_pending)

    @callback
    def _send_pending(self):
        """Transfer each dirty pair in the current group at most once."""
        self.debounce = None
        pairs, self.pending = self.pending, set()
        self.upload_task = self.hass.async_create_background_task(
            self.upload(pairs), "OEP live appliance reports"
        )
        self.upload_task.add_done_callback(self._upload_finished)

    def _upload_finished(self, task):
        """Drain the uploader and schedule any updates that arrived while it was sending."""
        if not task.cancelled():
            task.result()
        self.upload_task = None
        self._schedule_upload()

    async def upload(self, pairs):
        """Keep independent sources moving even when one must recover from Recorder."""
        await asyncio.gather(
            *(self._publish(self.sources[pair]) for pair in pairs if pair in self.sources)
        )

    def _synthetic(self, source):
        """Keep simulated profiles separate using the original sensor provenance."""
        states = (self.hass.states.get(entity) for entity in source.pair)
        return any(
            state is not None and state.attributes.get("synthetic") is True for state in states
        )

    async def _publish(self, source):
        """Publish the bounded memory frame. A long transport gap requests one recovery."""
        self._sample_current(source)
        body = source.report(self.coordinator, self._synthetic(source))
        if body is None:
            return
        try:
            await self.coordinator.client.request("POST", "/v1/appliances/raw_history", body)
        except (ClientError, OSError, ValueError, RuntimeError):
            _LOGGER.debug("Live appliance report unavailable. Buffered measurements are retained")
            return
        now = dt_util.utcnow()
        if source.last_sent is not None and now - source.last_sent > 2 * HEARTBEAT_INTERVAL:
            source.recover = True
        source.last_sent = now

    async def close(self):
        """Stop subscriptions, timers and requests on integration unload."""
        self.closed = True
        for cancel in (
            self.listeners,
            self.interval,
            self.debounce.cancel if self.debounce else None,
        ):
            if cancel is not None:
                cancel()
        tasks = [
            task
            for task in (self.sync_task, self.upload_task, self.recovery_task)
            if task is not None
        ]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
