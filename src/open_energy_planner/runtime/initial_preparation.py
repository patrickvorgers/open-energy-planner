"""Project initial domain-owned work into an informational notification."""

import asyncio
import logging
from contextlib import suppress
from datetime import UTC, datetime

from open_energy_planner.background_work import WorkProgress
from open_energy_planner.demand.basis import forecast_usable as demand_usable
from open_energy_planner.notifications.model import NoticeText, Notification
from open_energy_planner.solar.basis import forecast_usable as solar_usable
from open_energy_planner.storage.adapters.documents import SqlDocuments
from open_energy_planner.storage.writes import complete_write

_LOGGER = logging.getLogger(__name__)
_INITIAL_DOCUMENT = "initial-preparation.json"
_FIRST_PLAN = "First published plan"


def _forecast_progress(demand, solar, now):
    """Count current forecasts that have consumed the latest admitted evidence."""
    demand_ready = demand_usable(demand.configuration, demand.forecast, now) and (
        demand.last_key == demand.key(now)
    )
    solar_needed = bool(solar.configuration.sources)
    solar_ready = (
        solar_needed
        and solar_usable(solar.configuration, solar.forecast, solar.location, now)
        and solar.last_key == solar.key(now)
    )
    return WorkProgress(int(demand_ready) + int(solar_ready), 1 + int(solar_needed))


def _progress_text(label, progress):
    """Describe measured counts without manufacturing a denominator during discovery."""
    if progress.total is None:
        return f"{label}: determining workload."
    return f"{label}: {progress.completed} of {progress.total} complete."


def preparation_notice(rows):
    """Build the active notice from actual domain counters and skip empty domains."""
    content = [
        "Open Energy Planner is preparing historical data and forecast models. Planning may temporarily take longer. Background work resumes when planning has capacity.",
        *(_progress_text(label, progress) for label, progress in rows if progress.total != 0),
    ]
    return Notification(
        "initial-preparation",
        "initial_preparation",
        NoticeText(
            "Preparing your installation",
            "\n\n".join(content),
            "View activity",
            "/activity",
            "info",
        ),
    )


class InitialPreparation:
    """Track an installation's initial bounded backlog independently of ongoing maintenance."""

    def __init__(self, repository, live, demand, solar, appliances, lock):
        """Restore durable completion; existing plans are only publication milestones."""
        self.documents = SqlDocuments(repository.engine, "planning")
        self.live, self.demand, self.solar, self.lock = live, demand, solar, lock
        self.appliances = appliances
        self.previous_plan = bool(repository.list_plans(limit=1))
        self.marked = self.documents.exists(_INITIAL_DOCUMENT)
        marker = self.documents.read(_INITIAL_DOCUMENT) if self.marked else None
        self.complete = marker == {"complete": True}
        self.rows = ()

    def notices(self):
        """Read cached progress only. The notification collector performs no database work."""
        return () if self.complete or not self.rows else (preparation_notice(self.rows),)

    def _capture(self, now):
        """Combine the existing domain checkpoints and current forecast readiness."""
        demand, solar = self.demand, self.solar
        if not (self.live.configuration and demand.configuration and solar.configuration):
            return ()
        stages = {
            "Household meter history": WorkProgress(*demand.initial_history_progress(now)),
            "Device meter history": WorkProgress(
                *demand.consumers.initial_history_progress(demand.configuration, now)
            ),
            "Solar meter history": WorkProgress(*solar.initial_history_progress(now)),
            "Appliance cycle scans": WorkProgress(
                *self.appliances.initial_history_progress(
                    set(self.lock.settings.charging_meters) | set(self.lock.settings.thermal_meters)
                )
            ),
        }
        stages.update(
            {
                label: self.live.background_work.progress_for(label)
                for label in (
                    "Historical temperatures",
                    "Original weather runs",
                    "Device model comparisons",
                )
            }
        )
        stages["Current forecasts"] = _forecast_progress(demand, solar, now)
        stages[_FIRST_PLAN] = WorkProgress(
            int(self.previous_plan or self.live.planner.first_plan_published), 1
        )
        return tuple(stages.items())

    async def refresh(self):
        """Persist only the initial lifecycle marker, leaving each work checkpoint with its owner."""
        async with self.lock:
            self.rows = self._capture(datetime.now(UTC))
            if not self.rows:
                return
            complete = all(
                progress.complete for label, progress in self.rows if label != _FIRST_PLAN
            )
            if not self.marked or complete:
                cancellation = await complete_write(
                    self.documents.write, _INITIAL_DOCUMENT, {"complete": complete}
                )
                self.marked = True
                self.complete = complete
                if cancellation is not None:
                    raise cancellation

    async def lifecycle(self, _app):
        """Keep the initial notice current without starting a second set of domain tasks."""

        async def watch():
            """Poll every five seconds until durable completion, retrying transient status errors."""
            while not self.complete:
                try:
                    await self.refresh()
                except (OSError, ValueError, KeyError, TypeError):
                    _LOGGER.exception("Initial preparation status could not be refreshed.")
                await asyncio.sleep(5)

        task = asyncio.create_task(watch())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


def register_initial_preparation(
    app, notification_center, repository, live, demand, solar, appliances, lock
):
    """Connect live setup progress to the existing global notification source."""
    if live is None:
        return
    preparation = InitialPreparation(repository, live, demand, solar, appliances, lock)
    notification_center.register("initial-preparation", preparation.notices)
    app.cleanup_ctx.append(preparation.lifecycle)
