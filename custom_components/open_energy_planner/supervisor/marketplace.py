"""Follow an installed Marketplace release through Core's authenticated Supervisor client."""

import asyncio
from datetime import timedelta

from homeassistant.components import persistent_notification
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store

from ..const import DOMAIN, RELEASE, release_number

MARKETPLACE_ID = "1444075572"
APP = "35c3ba25_open_energy_planner"
RECHECK = timedelta(minutes=1)


def official_entry(entry):
    """Match the authenticated Supervisor pairing and its canonical ingress identity."""
    return entry.data.get("supervisor") and entry.data.get("ui_url") == f"/app/{APP}"


def start(hass, entry):
    """Watch renamed Marketplace entities and reconcile persisted attempts after Core starts."""
    if not official_entry(entry):
        return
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
        return official_entry(entry) and "hassio" in hass.config.components

    last_notice = None

    def notice(message):
        """Keep one visible message for the joint update."""
        nonlocal last_notice
        if message == last_notice:
            return
        last_notice = message
        persistent_notification.async_create(
            hass, message, title="Open Energy Planner update", notification_id=notice_id
        )

    async def reconcile(_now=None):
        """Refresh once, request at most once and verify independently of entity caching."""
        if not enabled() or lock.locked() or not (version := target()):
            return
        from aiohasupervisor import SupervisorError
        from homeassistant.components.hassio.handler import get_supervisor_client

        async with lock:
            progress = await store.async_load() or {}
            candidate = release_number(version)
            baseline = release_number(progress.get("baseline", RELEASE))
            loaded = release_number(RELEASE)
            if not baseline or not loaded or candidate < baseline or candidate < loaded:
                return
            if candidate == baseline:
                if not progress:
                    await store.async_save({"baseline": version})
                if progress.get("verified") and RELEASE == version:
                    persistent_notification.async_dismiss(hass, notice_id)
                    await store.async_save({"baseline": version})
                return
            if progress.get("target") != version:
                if release_number(progress.get("target")) and release_number(
                    version
                ) < release_number(progress["target"]):
                    return
                progress = {"target": version, "baseline": ".".join(map(str, baseline))}

            def current():
                """Drop superseded targets and obsolete connections."""
                return enabled() and target() == version

            try:
                client = get_supervisor_client(hass)
                app = await client.addons.addon_info(APP)
                installed = release_number(app.version)
                if app.slug != APP or not installed or installed not in (baseline, candidate):
                    notice(
                        f"Check the planner app in Settings > Apps. Install integration version {app.version} from Marketplace."
                        if installed
                        else "Check the installed planner version in Settings > Apps before continuing."
                    )
                    return
                if installed != candidate:
                    if (
                        app.version_latest != version
                        and not progress.get("requested")
                        and not progress.get("refreshed")
                        and current()
                    ):
                        progress["refreshed"] = True
                        await store.async_save(progress)
                        if current():
                            await client.store.reload()
                    app = await client.addons.addon_info(APP)
                    if not current():
                        return
                    if (
                        app.slug != APP
                        or release_number(app.version) != installed
                        or app.version_latest != version
                        or not app.update_available
                    ):
                        notice(
                            f"The app store does not currently offer the required update to {version}. Check the official app page. The installed release will be checked again."
                        )
                        return
                    if progress.get("requested"):
                        notice(
                            f"Check the planner app update to {version} in Settings > Apps. Automatic retry is disabled because the earlier attempt could have reached Supervisor."
                        )
                        return
                    progress["requested"] = True
                    await store.async_save(progress)
                    if not current():
                        return
                    app = await client.addons.addon_info(APP)
                    if (
                        not current()
                        or app.slug != APP
                        or app.version_latest != version
                        or release_number(app.version) != installed
                        or not app.update_available
                    ):
                        progress.pop("requested")
                        await store.async_save(progress)
                        notice(
                            f"The app store offer changed. Check the planner update to {version} in Settings > Apps."
                        )
                        return
                    notice(
                        f"Updating the planner app to {version}. Wait for confirmation before restarting Home Assistant."
                    )
                    await client.store.update_addon(APP)
                    app = await client.addons.addon_info(APP)
                if not current():
                    return
                if app.slug != APP or app.version != version:
                    notice(
                        f"The planner app update to {version} has not been verified. Check Settings > Apps."
                    )
                    return
                await store.async_save({"baseline": version, "verified": True})
                if RELEASE != version:
                    notice(
                        f"Planner app {version} is installed. Restart Home Assistant to load the matching integration."
                    )
                else:
                    persistent_notification.async_dismiss(hass, notice_id)
            except (SupervisorError, TimeoutError, KeyError):
                notice(
                    f"Supervisor could not confirm the planner app update to {version}. Check the official app in Settings > Apps."
                )

    @callback
    def changed(event):
        """Handle just the official Marketplace entity even if its display name changes."""
        if enabled() and event.data.get("entity_id") == registry.async_get_entity_id(
            "update", "marketplace", MARKETPLACE_ID
        ):
            entry.async_create_background_task(hass, reconcile(), "Check installed planner release")

    entry.async_on_unload(hass.bus.async_listen("state_changed", changed))
    entry.async_on_unload(async_track_time_interval(hass, reconcile, RECHECK))
    entry.async_create_background_task(hass, reconcile(), "Recover planner update")
