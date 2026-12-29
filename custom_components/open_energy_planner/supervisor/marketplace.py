"""Follow an installed Marketplace release through Core's authenticated Supervisor client."""

import asyncio
import re
from datetime import timedelta

from homeassistant.components import persistent_notification
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store

from ..const import DOMAIN, RELEASE, release_number

MARKETPLACE_ID = "1444075572"
OFFICIAL_SOURCE = re.compile(
    r"(?i:https://github\.com/patrickvorgers/open-energy-planner(?:\.git)?/?)#ha-app-store"
)
APP_SLUG = re.compile(rf"/app/([0-9a-f]{{8}}_{DOMAIN})")
RECHECK = timedelta(minutes=1)


def paired_app_slug(entry):
    """Read the repository-specific app slug from the authenticated pairing."""
    url = entry.data.get("ui_url")
    if entry.data.get("supervisor") and isinstance(url, str):
        match = APP_SLUG.fullmatch(url)
        if match:
            return match.group(1)
    return None


def start(hass, entry):
    """Watch renamed Marketplace entities and reconcile persisted attempts after Core starts."""
    if not (app_slug := paired_app_slug(entry)):
        return
    repository_slug = app_slug.split("_", 1)[0]
    coordinator = entry.runtime_data
    registry = er.async_get(hass)
    store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.marketplace")
    lock = asyncio.Lock()
    notice_id = f"{DOMAIN}.{entry.entry_id}.marketplace"

    def target():
        """Read the currently installed version only from the registered repository entity."""
        entity_id = registry.async_get_entity_id("update", "marketplace", MARKETPLACE_ID)
        state = hass.states.get(entity_id) if entity_id else None
        if state and state.state in ("on", "off") and not state.attributes.get("in_progress"):
            value = state.attributes.get("installed_version")
            if release_number(value):
                return value.removeprefix("v")
        return None

    def enabled():
        """Recheck Supervisor availability and connection identity across every awaited store operation."""
        return (
            not coordinator.closed
            and entry.runtime_data is coordinator
            and paired_app_slug(entry) == app_slug
            and "hassio" in hass.config.components
        )

    last_notice = None

    def notice(message, *, app_version=None):
        """Keep one visible message for the joint update."""
        nonlocal last_notice
        coordinator.show_marketplace_update_for(app_version)
        if message == last_notice:
            return
        last_notice = message
        persistent_notification.async_create(
            hass, message, title="Open Energy Planner update", notification_id=notice_id
        )

    def clear_notice():
        """Release update guidance after Core has loaded the expected integration."""
        coordinator.show_marketplace_update_for(None)
        persistent_notification.async_dismiss(hass, notice_id)

    async def record_baseline(version, progress):
        """Keep the original baseline or close a verified transition once Core loads it."""
        if progress.get("verified"):
            if RELEASE != version:
                coordinator.show_marketplace_update_for(version)
                return
            clear_notice()
        elif progress:
            return
        await store.async_save({"baseline": version})

    async def pending_progress(version):
        """Load a fresh target or resume its durable attempt after Core restarts."""
        progress = await store.async_load() or {}
        baseline_version = progress.get("baseline", RELEASE)
        candidate = release_number(version)
        baseline = release_number(baseline_version)
        loaded = release_number(RELEASE)
        if not baseline or not loaded:
            return None
        if candidate < max(baseline, loaded):
            return None
        if candidate == baseline:
            await record_baseline(version, progress)
            return None
        previous_target = release_number(progress.get("target")) or candidate
        if candidate < previous_target:
            return None
        if progress.get("target") == version or progress.get("requested"):
            return progress
        return {"target": version, "baseline": baseline_version}

    def paired_app(app):
        """Keep all operations tied to the installed app in the verified repository."""
        return app.slug == app_slug and app.repository == repository_slug and not app.detached

    def offers_update(app, installed, version):
        """Allow only the current matching and installable offer on the original app version."""
        return (
            paired_app(app)
            and (release_number(app.version), app.version_latest) == (installed, version)
            and app.available
            and app.update_available
        )

    async def refresh_offer(client, app, progress, current):
        """Try one store reload and read the authoritative app information again."""
        if not current():
            return app
        if (
            app.version_latest == progress["target"]
            or progress.get("requested")
            or progress.get("refreshed")
        ):
            return app
        progress["refreshed"] = True
        await store.async_save(progress)
        if current():
            await client.store.reload()
            return await client.addons.addon_info(app_slug)
        return app

    async def send_update(client, installed, progress, current):
        """Mark the request durably, then recheck the offer before sending it."""
        version = progress["target"]
        progress["requested"] = True
        await store.async_save(progress)
        try:
            app = await client.addons.addon_info(app_slug)
        except (Exception, asyncio.CancelledError):
            # This read failed before any update request could have reached Supervisor.
            progress.pop("requested")
            await store.async_save(progress)
            raise
        if current() and offers_update(app, installed, version):
            notice(
                f"Updating the planner app to {version}. Wait for confirmation before restarting Home Assistant.",
                app_version=version,
            )
            await client.store.update_addon(app_slug)
            return await client.addons.addon_info(app_slug)

        progress.pop("requested")
        await store.async_save(progress)
        if not current():
            return None
        if paired_app(app) and app.version == version:
            return app
        notice(
            f"The app store offer changed. Check the planner update to {version} in Settings > Apps."
        )
        return None

    async def request_app_update(client, app, progress, current):
        """Check the offered release after refresh and leave uncertain requests alone."""
        version = progress["target"]
        installed = release_number(app.version)
        app = await refresh_offer(client, app, progress, current)
        if not current():
            return None
        if paired_app(app) and app.version == version:
            return app
        if not offers_update(app, installed, version):
            notice(
                f"The app store does not currently offer the required update to {version}. Check the official app page. The installed release will be checked again."
            )
            return None
        if progress.get("requested"):
            notice(
                f"Check the planner app update to {version} in Settings > Apps. Automatic retry is disabled because the earlier attempt could have reached Supervisor."
            )
            return None
        return await send_update(client, installed, progress, current)

    async def official_app(client):
        """Resolve the installed app only after confirming the paired repository's source."""
        repository = await client.store.repository_info(repository_slug)
        if repository.slug == repository_slug and OFFICIAL_SOURCE.fullmatch(repository.source):
            app = await client.addons.addon_info(app_slug)
            if paired_app(app):
                return app
        return None

    async def advance_attempt(app, progress, version):
        """Keep an uncertain earlier request until its installed result is visible."""
        previous = progress["target"]
        if app.version not in (previous, version):
            notice(
                f"Check the planner app update to {previous} in Settings > Apps before continuing to {version}."
            )
            return None
        progress = {"target": version, "baseline": previous}
        await store.async_save(progress)
        return progress

    async def follow_release(client, progress, version, current):
        """Match the current official offer and verify the installed result."""
        app = await official_app(client)
        if app is None or not current():
            return
        if progress["target"] != version:
            progress = await advance_attempt(app, progress, version)
            if progress is None or not current():
                return
        installed = release_number(app.version)
        if installed not in (
            release_number(progress["baseline"]),
            release_number(version),
        ):
            notice(
                f"Check the planner app in Settings > Apps. Install integration version {app.version} from Marketplace."
                if installed
                else "Check the installed planner version in Settings > Apps before continuing."
            )
            return
        if app.version != version:
            app = await request_app_update(client, app, progress, current)
        if app is not None and current():
            await verify_installation(app, version, current)

    async def verify_installation(app, version, current):
        """Verify the installed version and retain a manual restart reminder when needed."""
        if not paired_app(app) or app.version != version:
            notice(
                f"The planner app update to {version} has not been verified. Check Settings > Apps."
            )
            return
        await store.async_save({"baseline": version, "verified": True})
        if not current():
            return
        if RELEASE != version:
            notice(
                f"Planner app {version} is installed. Planning commands are unavailable until Home Assistant loads the matching integration. "
                "Restart Home Assistant to finish the update.",
                app_version=version,
            )
        else:
            clear_notice()

    async def reconcile():
        """Serialize checks and report Supervisor failures without leaking its responses."""
        if not enabled() or lock.locked() or not (version := target()):
            return
        from aiohasupervisor import SupervisorError
        from homeassistant.components.hassio.handler import get_supervisor_client

        def current():
            """Drop superseded targets and obsolete connections."""
            return enabled() and target() == version

        async with lock:
            progress = await pending_progress(version)
            if progress is None or not current():
                return
            try:
                await follow_release(get_supervisor_client(hass), progress, version, current)
            except (SupervisorError, TimeoutError, KeyError):
                if current():
                    notice(
                        f"Supervisor could not confirm the planner app update to {version}. Check the official app in Settings > Apps."
                    )

    @callback
    def check(_now=None):
        """Own both event-driven and periodic tasks through the config entry's lifetime."""
        if enabled():
            entry.async_create_background_task(hass, reconcile(), "Check installed planner release")

    @callback
    def changed(event):
        """Handle just the official Marketplace entity even if its display name changes."""
        if event.data.get("entity_id") == registry.async_get_entity_id(
            "update", "marketplace", MARKETPLACE_ID
        ):
            check()

    entry.async_on_unload(hass.bus.async_listen("state_changed", changed))
    entry.async_on_unload(async_track_time_interval(hass, check, RECHECK))
    check()
