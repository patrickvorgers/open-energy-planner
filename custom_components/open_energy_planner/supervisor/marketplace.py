"""Coordinate official planner and Marketplace releases through Home Assistant."""

import asyncio
import re
from datetime import timedelta

from aiohttp import ClientError
from homeassistant.components import persistent_notification
from homeassistant.components.update import UpdateEntityFeature
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store

from ..client import ReleaseMismatchError
from ..const import DOMAIN, RELEASE, release_number

MARKETPLACE_ID = "1444075572"
MARKETPLACE_REPOSITORY = "patrickvorgers/open-energy-planner"
OFFICIAL_SOURCE = re.compile(
    r"(?i:https://github\.com/patrickvorgers/open-energy-planner(?:\.git)?/?)#ha-app-store"
)
APP_SLUG = re.compile(rf"/app/([0-9a-f]{{8}}_{DOMAIN})")
NUMBERED_BUILD = re.compile(r"[1-9][0-9]*\.[1-9][0-9]*")
RECHECK = timedelta(minutes=1)


def paired_app_slug(entry):
    """Read the repository-specific app slug from the authenticated pairing."""
    url = entry.data.get("ui_url")
    if entry.data.get("supervisor") and isinstance(url, str):
        match = APP_SLUG.fullmatch(url)
        if match:
            return match.group(1)
    return None


async def _planner_release_ready(client, version):
    """Require a fresh authenticated response from the app after storage recovery."""
    try:
        await client.plan_status()
    except ReleaseMismatchError as error:
        return (
            release_number(error.app_version) == release_number(version)
            and NUMBERED_BUILD.fullmatch(error.app_build or "") is not None
        )
    except (ClientError, TimeoutError, ValueError):
        return False
    return False


async def _refresh_marketplace(hass):
    """Use the same single-repository refresh as Marketplace's information command."""
    try:
        # The generic homeassistant.update_entity action is a no-op for Marketplace.
        from homeassistant.components.marketplace.base import async_get_marketplace

        marketplace = async_get_marketplace(hass)
        repository = marketplace.repositories.get_by_id(MARKETPLACE_ID)
        if repository is not None and repository.data.full_name.lower() == MARKETPLACE_REPOSITORY:
            await repository.update_repository(ignore_issues=True, force=True)
            await marketplace.data.async_write()
    except (ImportError, HomeAssistantError, TimeoutError):
        # The installed entity remains the source of truth when the refresh is unavailable.
        return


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

    def marketplace_state():
        """Resolve the current entity even when the user has renamed it."""
        entity_id = registry.async_get_entity_id("update", "marketplace", MARKETPLACE_ID)
        return hass.states.get(entity_id) if entity_id else None

    def target():
        """Read the currently installed version only from the registered repository entity."""
        state = marketplace_state()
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
        if progress.get("integration_target") or progress.get("integration_refreshed"):
            return
        if progress.get("verified"):
            if RELEASE != version:
                coordinator.show_marketplace_update_for(version)
                return
            clear_notice()
        elif progress:
            return
        await store.async_save({"baseline": version})

    async def pending_progress(version, progress):
        """Find a fresh integration target or resume its durable attempt after Core restarts."""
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
        return resume_app_update(version, progress, baseline_version)

    def resume_app_update(version, progress, baseline_version):
        """Keep an unresolved Supervisor request and discard an older Marketplace target."""
        active_target = release_number(progress.get("target"))
        if active_target and release_number(version) < active_target:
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
        if progress is not None and current():
            await update_or_verify_app(client, app, progress, current)

    async def update_or_verify_app(client, app, progress, current):
        """Follow the target only from the accepted transition baseline."""
        version = progress["target"]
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
                f"Planner app and integration {version} are installed. Restart Home Assistant Core to load the integration. "
                "If the app is updating its database, it will continue while Core restarts. "
                "Planning commands resume after the app is ready and the loaded builds match.",
                app_version=version,
            )
        else:
            clear_notice()

    def integration_offer(version):
        """Accept only the matching release currently offered by the official update entity."""
        state = marketplace_state()
        features = UpdateEntityFeature.INSTALL | UpdateEntityFeature.SPECIFIC_VERSION
        if not state or state.state != "on" or target() != RELEASE:
            return None
        offered = state.attributes.get("latest_version")
        supported = state.attributes.get("supported_features", 0)
        if release_number(offered) == release_number(version) and supported & features == features:
            return state.entity_id, offered
        return None

    async def install_integration(version, offer, progress, current):
        """Record one attempt. Reconciliation checks both installed components after dispatch."""
        await store.async_save({"baseline": RELEASE, **progress, "integration_target": version})
        if not current() or integration_offer(version) != offer:
            await store.async_save(progress)
            return
        entity_id, offered = offer
        notice(
            f"Installing Open Energy Planner integration {version} from Marketplace.",
            app_version=version,
        )
        try:
            await hass.services.async_call(
                "update", "install", {"entity_id": entity_id, "version": offered}, blocking=True
            )
        except (HomeAssistantError, TimeoutError):
            if current():
                notice(
                    f"Marketplace could not confirm installation of integration {version}. "
                    "Check the installed version in Settings > Marketplace.",
                    app_version=version,
                )
            return

    async def refresh_integration_offer(version, progress, current):
        """Refresh Marketplace at most once per app release, then trust its actual offer."""
        if release_number(version) <= (release_number(progress.get("integration_refreshed")) or ()):
            return progress
        updated = {"baseline": RELEASE, **progress, "integration_refreshed": version}
        await store.async_save(updated)
        if current():
            await _refresh_marketplace(hass)
        return updated

    def diagnosed_upgrade():
        """Return the diagnosed app release only when it advances the loaded integration."""
        if coordinator.issue != "release_mismatch":
            return None
        version = coordinator.release_mismatch_app_version
        loaded = release_number(RELEASE)
        candidate = release_number(version)
        if loaded and candidate and candidate > loaded:
            return version
        return None

    async def ready_official_app(client, version):
        """Require both the official installed app and its ready, numbered runtime."""
        app = await official_app(client)
        if app is None:
            return None
        if app.version != version.removeprefix("v") or app.state != "started":
            return None
        return app if await _planner_release_ready(coordinator.client, version) else None

    async def apply_integration_offer(version, progress, current):
        """Attempt one refresh if needed, then act only on the exact current offer."""
        offer = integration_offer(version)
        if not offer:
            progress = await refresh_integration_offer(version, progress, current)
            offer = integration_offer(version)
        if not current():
            return
        if offer:
            await install_integration(version, offer, progress, current)
        else:
            notice(
                f"Marketplace does not yet offer integration {version} after the automatic refresh attempt. "
                "Open Open Energy Planner in Settings > Marketplace to check the release. "
                "The matching version will be checked again.",
                app_version=version,
            )

    async def follow_app_first(client, progress, current):
        """Stage a newer integration only after its official app is ready."""
        if not (version := diagnosed_upgrade()):
            return
        if progress.get("integration_target"):
            notice(
                f"Check the installation of integration {progress['integration_target']} in Settings > Marketplace. "
                "The earlier automatic request will not be repeated.",
                app_version=version,
            )
            return

        def still_paired():
            """Discard a changed diagnosis or revoked installation across awaits."""
            return (
                current()
                and diagnosed_upgrade() == version
                and not coordinator.client.instance_mismatch
            )

        app = await ready_official_app(client, version)
        if app is not None and still_paired():
            await apply_integration_offer(app.version, progress, still_paired)

    async def load_update_progress(version, current):
        """Close a staged integration request once Core has loaded its installed files."""
        stored = await store.async_load() or {}
        if version == RELEASE == stored.get("integration_target") and current():
            stored = {"baseline": version}
            await store.async_save(stored)
            if current():
                clear_notice()
        return stored

    async def reconcile_installed_release(version, current):
        """Select the direction from the durable attempt and the actual installed files."""
        from aiohasupervisor import SupervisorError
        from homeassistant.components.hassio.handler import get_supervisor_client

        stored = await load_update_progress(version, current)
        progress = await pending_progress(version, stored)
        if not current():
            return

        async def follow_current_release():
            """Keep an unresolved integration-first transition ahead of app-first follow-up."""
            client = get_supervisor_client(hass)
            if version == stored.get("integration_target"):
                app = await official_app(client)
                if app is not None and current():
                    await verify_installation(app, version, current)
            elif progress is not None:
                await follow_release(client, progress, version, current)
            elif version == RELEASE and not stored.get("target"):
                await follow_app_first(client, stored, current)

        try:
            await follow_current_release()
        except (SupervisorError, TimeoutError, KeyError):
            if current() and progress is not None:
                notice(
                    f"Supervisor could not confirm the planner app update to {version}. Check the official app in Settings > Apps."
                )

    async def reconcile():
        """Serialize checks and discard superseded targets and obsolete connections."""
        if not enabled() or lock.locked() or not (version := target()):
            return
        async with lock:
            await reconcile_installed_release(version, lambda: enabled() and target() == version)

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
