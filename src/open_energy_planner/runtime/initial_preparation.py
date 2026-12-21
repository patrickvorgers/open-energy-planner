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
_WEATHER_TRAINING = "Solar model weather data"
_WEATHER_DOWNLOADS = "Original weather downloads"
_WEATHER_RETRIES = "Original weather retries"
_HISTORICAL_TEMPERATURES = "Historical outdoor temperatures"


def _forecast_progress(demand, solar, now):
    """Count usable predictions independently of a scheduled evidence refresh."""
    demand_ready = demand_usable(demand.configuration, demand.forecast, now)
    solar_needed = bool(solar.configuration.sources)
    solar_ready = solar_needed and solar_usable(
        solar.configuration, solar.forecast, solar.location, now
    )
    return WorkProgress(int(demand_ready) + int(solar_ready), 1 + int(solar_needed))


def _progress_text(label, progress):
    """Describe measured counts without manufacturing a denominator during discovery."""
    if label == _WEATHER_DOWNLOADS:
        if progress.total is None:
            return f"{_WEATHER_TRAINING}: checking stored weather data."
        return f"{_WEATHER_TRAINING}: {progress.total} to retrieve."
    if label == _WEATHER_RETRIES:
        if progress.total is None:
            return f"{_WEATHER_TRAINING}: checking retry status."
        return f"{_WEATHER_TRAINING}: {progress.total} awaiting retry."
    if progress.total is None:
        return f"{label}: determining workload."
    return f"{label}: {progress.completed} of {progress.total} complete."


def preparation_notice(rows, *, first_install=True):
    """Build the active notice from actual domain counters and skip empty domains."""
    title, explanation = (
        (
            "Preparing your installation",
            "Open Energy Planner is preparing historical data and forecast models. Planning may temporarily take longer. Background work resumes when planning has capacity.",
        )
        if first_install
        else (
            "Checking history and forecasts",
            "Open Energy Planner checks retained measurements and forecasts and reuses available data. Missing or newer history is processed in the background. Planning is prioritized and may temporarily take longer.",
        )
    )
    content = [explanation]
    for label, progress in rows:
        if progress.total == 0:
            continue
        content.append(_progress_text(label, progress))
    return Notification(
        "initial-preparation",
        "initial_preparation",
        NoticeText(
            title,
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
        self.first_install = (
            repository.created_on_open
            and not self.marked
            and not self.previous_plan
            and not live.configuration
        )
        self.finished = False
        self.rows = ()

    def notices(self):
        """Read cached progress only. The notification collector performs no database work."""
        return (
            ()
            if self.finished or not self.rows
            else (preparation_notice(self.rows, first_install=self.first_install),)
        )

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
                display: self.live.background_work.progress_for(owner)
                for owner, display in (
                    ("Historical temperatures", _HISTORICAL_TEMPERATURES),
                    ("Device model comparisons", "Device model comparisons"),
                )
            }
        )
        if self.first_install:
            stages[_WEATHER_TRAINING] = self.live.background_work.progress_for(
                "Original weather runs"
            )
            published = self.live.planner.first_plan_published
            if not published:
                stages["First usable forecasts"] = _forecast_progress(demand, solar, now)
            stages[_FIRST_PLAN] = WorkProgress(int(published), 1)
        else:
            for owner in (_WEATHER_DOWNLOADS, _WEATHER_RETRIES):
                stages[owner] = self.live.background_work.progress_for(owner)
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
            if not self.marked or (complete and not self.complete):
                cancellation = await complete_write(
                    self.documents.write, _INITIAL_DOCUMENT, {"complete": complete}
                )
                self.marked = True
                self.complete = self.complete or complete
                if cancellation is not None:
                    raise cancellation
            self.finished = complete

    async def lifecycle(self, _app):
        """Keep the initial notice current without starting a second set of domain tasks."""

        async def watch():
            """Poll every five seconds until durable completion, retrying transient status errors."""
            while not self.finished:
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
