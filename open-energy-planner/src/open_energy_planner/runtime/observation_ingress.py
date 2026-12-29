"""Connect authenticated measurement writes to app-owned live state."""

from __future__ import annotations

import logging
from asyncio import CancelledError
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from aiohttp import web

from open_energy_planner.home_assistant.observation_wire import (
    observation_status,
    parse_configuration,
    parse_report,
)
from open_energy_planner.storage.writes import complete_write

_LOGGER = logging.getLogger(__name__)

if TYPE_CHECKING:
    from open_energy_planner.demand.runtime import DemandRuntime
    from open_energy_planner.home_assistant.observations import ObservationReport
    from open_energy_planner.installation.storage import InstallationStore
    from open_energy_planner.live_inputs import LiveInputs
    from open_energy_planner.runtime.settings_reads import ApplicationStateLock
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository


@dataclass(frozen=True, kw_only=True)
class ObservationIngress:
    """Bind the settings writer and report admission to the same live state owner."""

    live: LiveInputs
    installation: InstallationStore
    repository: SqlPlanRepository
    demand: DemandRuntime
    lock: ApplicationStateLock
    persist: Callable[..., Awaitable[None]]
    snapshot: Callable[[web.Request], Awaitable[web.StreamResponse]]
    record_calibration: Callable[
        [InstallationStore, LiveInputs, ObservationReport], Awaitable[CancelledError | None]
    ]

    record_outages: Callable[[ObservationReport, object], None] | None = None

    def register(self, app):
        """Expose the current versioned measurement and source mutation routes."""
        app.router.add_put("/v1/sources", self.configure_sources)
        app.router.add_post("/v1/observations", self.observations)

    async def configure_sources(self, request):
        """Commit a source replacement when the editor still has the expected revision."""
        try:
            body = await request.json()
            candidate = parse_configuration(body)
        except (ValueError, TypeError, KeyError):
            raise web.HTTPBadRequest(text="Invalid source configuration") from None
        async with self.lock:
            if self.installation.current is not None:
                raise web.HTTPConflict(text="Edit measurement roles through installation settings")
            current = self.live.configuration
            if body.get("expected_revision") != (current.revision if current else None):
                raise web.HTTPConflict(text="Source configuration changed. Reload before saving")
            await self.persist(
                self.repository.store_sources,
                candidate,
                self.live.install_configuration,
                contract_input=False,
            )
        return await self.snapshot(request)

    async def observations(self, request):
        """Validate a complete report before preparing a new live snapshot."""
        async with self.lock:
            if self.live.configuration is None:
                raise web.HTTPConflict(text="Configure measurement sources first")
            try:
                body = await request.json()
                is_peer = request.headers.get("X-OEP-View") == "commands"
                report = self._accepted_report(body, is_peer)
                await self._install_report(
                    report, body.get("measurement_health") if is_peer else None
                )
            except (ValueError, TypeError, KeyError):
                raise web.HTTPBadRequest(text="Invalid observation report") from None
            if is_peer:
                return self._receipt()
        return await self.snapshot(request)

    def _accepted_report(self, body, is_peer):
        """Reject conflicting peer revisions and stale reports before writes."""
        configuration = self.live.configuration
        if (
            is_peer
            and isinstance(body, dict)
            and body.get("config_revision") != configuration.revision
        ):
            raise web.HTTPConflict(text="The measurement configuration changed")
        report = parse_report(body, configuration, datetime.now(UTC))
        if self.live.report is not None and report.captured_at <= self.live.report.captured_at:
            raise ValueError("Observation reports must advance capture time")
        return report

    async def _install_report(self, report, health=None):
        """Preserve deferred calibration cancellation until the accepted capture is installed."""
        cancellation = await self.record_calibration(self.installation, self.live, report)
        peak_cancellation = await self._retain_monthly_peak(report)
        self.demand.set_weather_location(report.location)
        try:
            await self.live.receive_async(report)
        finally:
            if self.record_outages is not None and self.live.report is report:
                self.record_outages(report, health)
        if deferred := cancellation or peak_cancellation:
            raise deferred

    async def _retain_monthly_peak(self, report):
        """An optional historical write must not reject otherwise usable meter inputs."""
        settings = self.installation.current
        if (
            settings is None
            or settings.monthly_peak_target_kw is None
            or not settings.monthly_peak_entity
        ):
            return None
        return await complete_write(self._write_optional_peak, report)

    def _write_optional_peak(self, report):
        """Keep storage failure local so the thread preserves deferred cancellation."""
        try:
            self.installation.observe_monthly_peak(report)
        except OSError:
            _LOGGER.warning(
                "Monthly peak history could not be saved. Live readings remain available."
            )

    def _receipt(self):
        """Return the acknowledged measurements without projecting the dashboard."""
        return web.json_response(
            {
                "accepted": True,
                "instance_id": self.repository.state["instance_id"],
                "config_revision": self.live.configuration.revision,
                "observations": observation_status(self.live.configuration, self.live.report),
            }
        )
