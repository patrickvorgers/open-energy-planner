"""Exercise installed Marketplace state, durable update attempts and Core's store client."""

import asyncio
import json
import logging
from contextlib import asynccontextmanager, contextmanager, suppress
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

pytest.importorskip("homeassistant", reason="Run with the real HA integration suite")

from aiohasupervisor import SupervisorClient
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from homeassistant.components import persistent_notification
from homeassistant.components.hassio import handler
from homeassistant.components.marketplace import base as marketplace_base
from homeassistant.components.marketplace.enums import RepositoryCategory
from homeassistant.components.marketplace.update import RepositoryUpdateEntity
from homeassistant.components.persistent_notification.helpers import (
    _async_get_or_create_notifications,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import EntityPlatform
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.setup import async_setup_component

from custom_components.open_energy_planner.client import ReleaseMismatchError
from custom_components.open_energy_planner.supervisor import marketplace
from tests.custom_component.support.chain import running_chain

APP_STORE = "https://github.com/patrickvorgers/open-energy-planner#ha-app-store"


def supervisor_api(
    repository_slug,
    source,
    app,
    refreshed_offer,
    *,
    install,
    offers_on_read,
    failed_reads,
    before_app_info,
):
    """Serve the versioned Supervisor wire contract and record each request in arrival order."""
    api = web.Application()
    requests = []
    offers = iter(offers_on_read)
    app_reads = 0

    async def repository_info(request):
        """Return the Supervisor-owned repository identity and configured source."""
        requests.append(request.path)
        return web.json_response(
            {
                "result": "ok",
                "data": {
                    "slug": repository_slug,
                    "source": source,
                    "name": "Fixture",
                    "url": "",
                    "maintainer": "",
                },
            }
        )

    async def app_info(request):
        """Report the current store offer and installed version independently."""
        nonlocal app_reads
        requests.append(request.path)
        app_reads += 1
        if before_app_info is not None:
            await before_app_info(app_reads)
        if app_reads in failed_reads:
            raise web.HTTPServiceUnavailable
        if (offer := next(offers, None)) is not None:
            app.update(version_latest=offer, update_available=offer != app["version"])
        return web.json_response({"result": "ok", "data": app})

    async def reload(request):
        """Simulate a repository pull without changing the installed app."""
        requests.append(request.path)
        app["version_latest"] = refreshed_offer
        app["update_available"] = refreshed_offer != app["version"]
        return web.json_response({"result": "ok", "data": {}})

    async def update(request):
        """Install the current offer unless modelling an uncertain update outcome."""
        requests.append(request.path)
        if install:
            app["version"] = app["version_latest"]
        return web.json_response({"result": "ok", "data": {}})

    api.router.add_get(f"/store/repositories/{repository_slug}", repository_info)
    api.router.add_get(f"/addons/{app['slug']}/info", app_info)
    api.router.add_post("/store/reload", reload)
    api.router.add_post(f"/store/addons/{app['slug']}/update", update)
    return api, requests


@contextmanager
def marketplace_checks(hass, entry):
    """Capture only the Marketplace tasks and drive interval checks deterministically."""
    checks = []
    tasks = []
    create_task = type(entry).async_create_background_task

    def track(entry, hass, target, name, **kwargs):
        """Wait for finite update tasks while leaving unrelated long-lived tasks alone."""
        task = create_task(entry, hass, target, name, **kwargs)
        if name == "Check installed planner release":
            tasks.append(task)
        return task

    async def settle():
        """Dispatch live state events and wait for the associated Supervisor calls."""
        await hass.async_block_till_done()
        await asyncio.gather(*tasks)
        tasks.clear()

    def interval(_hass, action, _interval):
        """Capture the scheduled retry without waiting for wall-clock intervals."""

        async def tick():
            """Start the real timer callback and await its entry-owned work."""
            action(None)
            await settle()

        checks.append(tick)
        return lambda: None

    with (
        patch.object(type(entry), "async_create_background_task", track),
        patch.object(marketplace, "async_track_time_interval", interval),
    ):
        yield checks, settle


@asynccontextmanager
async def running_marketplace(
    *,
    repository_slug="35c3ba25",
    source=APP_STORE,
    installed="0.2.0",
    offered="0.2.0",
    refreshed_offer="0.3.0",
    install=True,
    supported=True,
    local=False,
    offers_on_read=(),
    failed_reads=(),
    before_app_info=None,
):
    """Drive the production watcher through real HA registry, storage, state and HTTP interfaces."""
    app_slug = f"{repository_slug}_open_energy_planner"
    app = json.loads(
        Path(__file__).with_name("supervisor_app_info.json").read_text(encoding="utf-8")
    )
    app.update(
        slug=app_slug,
        repository=repository_slug,
        version=installed,
        version_latest=offered,
        update_available=offered != installed,
    )
    api, requests = supervisor_api(
        repository_slug,
        source,
        app,
        refreshed_offer,
        install=install,
        offers_on_read=offers_on_read,
        failed_reads=failed_reads,
        before_app_info=before_app_info,
    )
    async with (
        TestServer(api) as server,
        ClientSession() as session,
        running_chain() as (hass, entry, *_),
    ):
        client = SupervisorClient(str(server.make_url("/")), "fixture-token", session=session)
        entity = er.async_get(hass).async_get_or_create(
            "update", "marketplace", "1444075572", suggested_object_id="renamed_repository"
        )
        hass.states.async_set(
            entity.entity_id, "on", {"installed_version": "v0.2.0", "latest_version": "v0.3.0"}
        )
        paired_slug = "local_open_energy_planner" if local else app_slug
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, "supervisor": True, "ui_url": f"/app/{paired_slug}"}
        )
        if supported:
            hass.config.components.add("hassio")

        async def publish(version="v0.3.0"):
            """Publish the new installed version through the official Marketplace entity."""
            hass.states.async_set(entity.entity_id, "off", {"installed_version": version})
            await settle()

        with (
            patch.object(marketplace, "RELEASE", "0.2.0"),
            marketplace_checks(hass, entry) as (checks, settle),
            patch.object(handler, "get_supervisor_client", return_value=client),
        ):
            marketplace.start(hass, entry)
            await settle()
            assert not requests
            yield SimpleNamespace(
                hass=hass,
                entry=entry,
                entity_id=entity.entity_id,
                app=app,
                requests=requests,
                update_path=f"/store/addons/{app_slug}/update",
                checks=checks,
                settle=settle,
                publish=publish,
            )


@pytest.mark.parametrize(
    (
        "offered",
        "refreshed_offer",
        "install",
        "expected_reload",
        "expected_update",
        "expected_version",
    ),
    [
        ("0.2.0", "0.3.0", True, 1, 1, "0.3.0"),
        ("0.2.0", "0.4.0", True, 1, 0, "0.2.0"),
        ("0.2.0", "0.3.0", False, 1, 1, "0.2.0"),
        ("0.3.0", "0.3.0", True, 0, 1, "0.3.0"),
    ],
)
def test_marketplace_update(
    offered, refreshed_offer, install, expected_reload, expected_update, expected_version
):
    """A stable exact offer permits one request and an uncertain result never repeats it."""

    async def scenario():
        """Compare real Supervisor requests across event, periodic and restored reconciliations."""
        async with running_marketplace(
            offered=offered, refreshed_offer=refreshed_offer, install=install
        ) as flow:
            flow.hass.states.async_set("update.unrelated", "off", {"installed_version": "v0.9.0"})
            await flow.settle()
            assert not flow.requests
            await flow.publish()
            await flow.checks[-1]()
            marketplace.start(flow.hass, flow.entry)
            await flow.settle()
            await flow.checks[-1]()
            assert flow.requests.count("/store/reload") == expected_reload
            assert flow.requests.count(flow.update_path) == expected_update
            assert flow.app["version"] == expected_version

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("source", "supported", "local", "target"),
    [
        (APP_STORE, False, False, "v0.3.0"),
        (APP_STORE, True, True, "v0.3.0"),
        ("https://github.com/third-party/open-energy-planner#ha-app-store", True, False, "v0.3.0"),
        ("https://github.com/patrickvorgers/open-energy-planner#main", True, False, "v0.3.0"),
        (APP_STORE, True, False, "v0.1.0"),
    ],
)
def test_marketplace_ignores_ineligible_installations(source, supported, local, target):
    """A missing Supervisor, foreign channel or older integration cannot trigger app operations."""

    async def scenario():
        """The only permitted request here is a read of a candidate repository's source."""
        async with running_marketplace(
            repository_slug="08c3ba25", source=source, supported=supported, local=local
        ) as flow:
            await flow.publish(target)
            expected = [] if source == APP_STORE else ["/store/repositories/08c3ba25"]
            assert flow.requests == expected

    asyncio.run(scenario())


def test_alternate_official_slug_follows_a_delayed_store_offer():
    """The paired slug selects the official app even if the store needs time to see the release."""

    async def scenario():
        """Refresh once, let the store catch up, and check that the alternate app receives one update."""
        async with running_marketplace(
            repository_slug="08c3ba25",
            source="https://github.com/PatrickVorgers/Open-Energy-Planner.git#ha-app-store",
            refreshed_offer="0.2.0",
        ) as flow:
            await flow.publish()
            assert flow.update_path not in flow.requests
            flow.app.update(version_latest="0.3.0", update_available=True)
            await flow.checks[-1]()
            assert flow.requests.count("/store/reload") == 1
            assert flow.requests.count(flow.update_path) == 1
            assert flow.app["version"] == "0.3.0"

    asyncio.run(scenario())


def test_early_core_restart_resumes_marketplace_update():
    """Reloading the config entry with the new integration resumes from the saved prior version."""

    async def scenario():
        """Load the new version before the old integration can observe the Marketplace event."""
        async with running_marketplace() as flow:
            assert await flow.hass.config_entries.async_unload(flow.entry.entry_id)
            with patch.object(marketplace, "RELEASE", "0.3.0"):
                await flow.publish()
                assert await flow.hass.config_entries.async_setup(flow.entry.entry_id)
                await flow.settle()
                await flow.checks[-1]()
                assert flow.entry.runtime_data.marketplace_app_version is None
            assert flow.requests.count("/store/reload") == 1
            assert flow.requests.count(flow.update_path) == 1
            assert flow.app["version"] == "0.3.0"

    asyncio.run(scenario())


def test_app_first_mismatch_never_downgrades():
    """An independently upgraded app cannot be replaced with an older Marketplace target."""

    async def scenario():
        """Read the actual app version without asking Supervisor to refresh or mutate it."""
        async with running_marketplace(installed="0.4.0") as flow:
            await flow.publish()
            assert "/store/reload" not in flow.requests
            assert flow.update_path not in flow.requests
            assert flow.app["version"] == "0.4.0"

    asyncio.run(scenario())


def test_app_update_notice_replaces_duplicate_release_warning():
    """HA keeps the specific update notice for the same version and warns about other mismatches."""

    async def scenario():
        """Confirm the integration still withdraws commands and reports unrelated mismatches."""
        async with running_marketplace(offered="0.3.0") as flow:
            await flow.publish()
            coordinator = flow.entry.runtime_data
            with patch.object(
                persistent_notification, "async_create", wraps=persistent_notification.async_create
            ) as create:
                coordinator._connection_failure(
                    ReleaseMismatchError("Different version", app_version="0.3.0")
                )
                assert coordinator.projection.command is None
                create.assert_not_called()
                coordinator._connection_failure(
                    ReleaseMismatchError("Different version", app_version="0.4.0")
                )
                assert "0.4.0" in create.call_args.args[1]

    asyncio.run(scenario())


def test_offer_change_during_request_preparation():
    """A changed offer at the final validation cannot update the app or consume the attempt."""

    async def scenario():
        """Advance the offer during the first claim, then restore the compatible release."""
        async with running_marketplace(
            offered="0.3.0", offers_on_read=("0.3.0", "0.4.0", "0.3.0")
        ) as flow:
            await flow.publish()
            assert flow.update_path not in flow.requests
            assert flow.app["version"] == "0.2.0"
            await flow.checks[-1]()
            assert flow.requests.count(flow.update_path) == 1
            assert flow.app["version"] == "0.3.0"

    asyncio.run(scenario())


def test_final_read_failure_before_update_allows_retry():
    """A failed final offer read leaves the retry available because no update was sent."""

    async def scenario():
        """Restore the same matching offer after a temporary Supervisor read error."""
        async with running_marketplace(offered="0.3.0", failed_reads=(2,)) as flow:
            await flow.publish()
            assert flow.update_path not in flow.requests
            await flow.checks[-1]()
            assert flow.requests.count(flow.update_path) == 1
            assert flow.app["version"] == "0.3.0"

    asyncio.run(scenario())


@pytest.mark.parametrize("install", [True, False])
def test_new_target_waits_for_confirmation_of_the_previous_attempt(install):
    """Advance to a newer Marketplace release only after confirming the prior request's outcome."""

    async def scenario():
        """Lose the initial confirmation, then inspect the installed app when Marketplace advances."""
        async with running_marketplace(offered="0.3.0", failed_reads=(3,), install=install) as flow:
            await flow.publish()
            assert flow.requests.count(flow.update_path) == 1
            flow.app.update(version_latest="0.4.0", update_available=True)
            await flow.publish("v0.4.0")
            assert flow.requests.count(flow.update_path) == (2 if install else 1)
            assert flow.app["version"] == ("0.4.0" if install else "0.2.0")

    asyncio.run(scenario())


def test_reload_restores_the_restart_notice_owner():
    """An integration reload before the Core restart retains the verified app version's notice."""

    async def scenario():
        """Reload the old integration after the app has reached its matching target."""
        async with running_marketplace(offered="0.3.0") as flow:
            await flow.publish()
            assert await flow.hass.config_entries.async_unload(flow.entry.entry_id)
            assert await flow.hass.config_entries.async_setup(flow.entry.entry_id)
            await flow.settle()
            assert flow.entry.runtime_data.marketplace_app_version == "0.3.0"
            assert flow.requests.count(flow.update_path) == 1

    asyncio.run(scenario())


def test_matching_update_suppresses_stale_mismatch_notice():
    """Update guidance replaces an older mismatch warning while keeping unrelated notices."""

    async def scenario():
        """Transfer notification ownership as the reported running app version changes."""
        async with running_marketplace(offered="0.3.0") as flow:
            coordinator = flow.entry.runtime_data
            coordinator._connection_failure(
                ReleaseMismatchError("Different version", app_version="0.4.0")
            )
            await flow.publish()
            with patch.object(persistent_notification, "async_dismiss") as dismiss:
                coordinator._connection_failure(
                    ReleaseMismatchError("Different version", app_version="0.3.0")
                )
                dismiss.assert_called_once_with(
                    flow.hass, f"open_energy_planner.{flow.entry.entry_id}"
                )
                assert coordinator.notification_message is None
                dismiss.reset_mock()
                coordinator.action_required("identity_changed", "Check the installation identity.")
                coordinator._connection_failure(
                    ReleaseMismatchError("Different version", app_version="0.3.0")
                )
                dismiss.assert_not_called()
                assert coordinator.issue == "identity_changed"

    asyncio.run(scenario())


def test_unloading_entry_cancels_running_periodic_update_check():
    """A periodic check in flight cannot request an update after its config entry unloads."""

    async def scenario():
        """Hold the store's read while the installed Marketplace version is waiting to reconcile."""
        entered, resume = asyncio.Event(), asyncio.Event()

        async def hold_periodic_read(read_count):
            """Block the first timer-driven read after the initial stale-store check."""
            if read_count == 3:
                entered.set()
                await resume.wait()

        async with running_marketplace(
            refreshed_offer="0.2.0", before_app_info=hold_periodic_read
        ) as flow:
            await flow.publish()
            flow.app.update(version_latest="0.3.0", update_available=True)
            periodic_check = asyncio.create_task(flow.checks[-1]())
            try:
                await asyncio.wait_for(entered.wait(), 2)
                assert await flow.hass.config_entries.async_unload(flow.entry.entry_id)
            finally:
                resume.set()
                with suppress(asyncio.CancelledError):
                    await periodic_check
            assert flow.update_path not in flow.requests
            assert flow.app["version"] == "0.2.0"

    asyncio.run(scenario())


async def marketplace_install_fixture(flow, monkeypatch, *, offered, refreshed=None, install=True):
    """Use Core's install service and Marketplace entity, with synthetic repository I/O."""
    hass = flow.hass
    assert await async_setup_component(hass, "update", {})
    logger = logging.getLogger(__name__)
    category = RepositoryCategory.INTEGRATION
    requests = []
    refreshes = []
    repository = SimpleNamespace(
        data=SimpleNamespace(
            id="1444075572",
            category=category,
            last_fetched=None,
            full_name="patrickvorgers/open-energy-planner",
            domain="open_energy_planner",
            authors=[],
        ),
        display_name="Open Energy Planner",
        display_installed_version="v0.2.0",
        display_available_version=offered,
        display_version_or_commit="version",
        pending_restart=False,
    )
    manager = SimpleNamespace(
        coordinators={
            category: DataUpdateCoordinator(
                hass, logger, name="Fixture catalog", config_entry=flow.entry
            )
        },
        repositories=SimpleNamespace(
            is_installed=lambda **_: True,
            get_by_id=lambda repository_id: repository if repository_id == "1444075572" else None,
        ),
        is_unreachable=lambda _: False,
        warning_acceptances={"accepted-by-fixture-admin"},
    )
    update = RepositoryUpdateEntity(manager, repository)

    async def install_release(*, ref):
        """Record the exact reference or return an uncertain installation failure."""
        requests.append(ref)
        if not install:
            raise HomeAssistantError("Synthetic installation failure")
        repository.display_installed_version = ref
        repository.pending_restart = True
        update.async_write_ha_state()

    async def refresh_release(*, ignore_issues, force):
        """Publish the new offer through the real entity after a targeted refresh."""
        refreshes.append((ignore_issues, force))
        if refreshed is not None:
            repository.display_available_version = refreshed
            update.async_write_ha_state()

    async def save_catalog():
        """Model Marketplace's catalog cache write after a refresh."""

    repository.async_install_repository = install_release
    repository.update_repository = refresh_release
    manager.data = SimpleNamespace(async_write=save_catalog)
    monkeypatch.setattr(marketplace_base, "async_get_marketplace", lambda _: manager)
    platform = EntityPlatform(
        hass=hass,
        logger=logger,
        domain="update",
        platform_name="marketplace",
        platform=None,
        scan_interval=timedelta(days=1),
        entity_namespace=None,
    )
    platform.config_entry = flow.entry
    hass.states.async_remove(flow.entity_id)
    await platform.async_add_entities([update])
    assert update.entity_id == flow.entity_id
    await flow.settle()
    return requests, refreshes, update


@asynccontextmanager
async def app_first_probe(flow, version, *, ready=True):
    """Serve the authenticated mismatch response only once the synthetic app is ready."""
    runtime = SimpleNamespace(ready=ready, calls=0, version=version, build="142.2")

    async def status(request):
        """Model the real API's storage pause and authenticated build rejection."""
        runtime.calls += 1
        assert request.headers.get("Authorization", "").startswith("Bearer ")
        if not runtime.ready:
            raise web.HTTPServiceUnavailable
        return web.json_response(
            {},
            status=409,
            headers={
                "X-OEP-Mismatch": "true",
                "X-OEP-Release": runtime.version,
                "X-OEP-Build": runtime.build,
            },
        )

    api = web.Application()
    api.router.add_get("/v1/ha/plan-status", status)
    coordinator = flow.entry.runtime_data
    async with TestServer(api) as server:
        with patch.object(coordinator.client, "url", str(server.make_url("/")).rstrip("/")):
            coordinator._connection_failure(
                ReleaseMismatchError("Different release", app_version=version)
            )
            yield runtime


def test_app_first_waits_for_storage_and_stages_only_the_exact_marketplace_release(monkeypatch):
    """A running app is insufficient until its authenticated runtime responds after migration."""

    async def scenario():
        """Keep the original files while the app returns 503, then install and confirm once."""
        async with running_marketplace(installed="0.3.0") as flow:
            requests, refreshes, update = await marketplace_install_fixture(
                flow, monkeypatch, offered="v0.3.0"
            )
            async with app_first_probe(flow, "0.3.0", ready=False) as runtime:
                await flow.checks[-1]()
                assert runtime.calls == 1
                assert not requests
                runtime.ready = True
                runtime.version = "0.2.0"
                await flow.checks[-1]()
                assert not requests
                runtime.version = "0.3.0"
                runtime.build = ""
                await flow.checks[-1]()
                assert not requests
                runtime.build = "142.2"
                await flow.checks[-1]()
                await flow.checks[-1]()
                assert requests == ["v0.3.0"]
                assert not refreshes
                assert update.installed_version == "v0.3.0"
                assert not any(
                    path in flow.requests for path in ("/store/reload", flow.update_path)
                )
                update_notice = _async_get_or_create_notifications(flow.hass)[
                    f"open_energy_planner.{flow.entry.entry_id}.marketplace"
                ]
                assert "Restart Home Assistant Core" in update_notice["message"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("app_version", "offered", "source", "local"),
    [
        ("0.3.0", "v0.4.0", APP_STORE, False),
        ("0.2.0", "v0.3.0", APP_STORE, False),
        ("0.1.0", "v0.3.0", APP_STORE, False),
        ("0.3.0", "v0.3.0", "https://github.com/other/example#ha-app-store", False),
        ("0.3.0", "v0.3.0", APP_STORE, True),
    ],
)
def test_app_first_keeps_manual_recovery_without_an_exact_official_upgrade(
    monkeypatch, app_version, offered, source, local
):
    """A differing tag, build-only mismatch, downgrade or unofficial source must not mutate anything."""

    async def scenario():
        """Keep the installed Marketplace files and the existing diagnostic."""
        async with running_marketplace(installed=app_version, source=source, local=local) as flow:
            requests, refreshes, _ = await marketplace_install_fixture(
                flow, monkeypatch, offered=offered
            )
            async with app_first_probe(flow, app_version):
                for check in flow.checks:
                    await check()
                assert not requests
                notices = _async_get_or_create_notifications(flow.hass)
                notice_id = f"open_energy_planner.{flow.entry.entry_id}"
                if app_version == "0.3.0" and source == APP_STORE and not local:
                    assert refreshes == [(True, True)]
                    assert f"{notice_id}.marketplace" in notices
                    assert notice_id not in notices
                else:
                    assert not refreshes
                    assert notice_id in notices

    asyncio.run(scenario())


def test_app_first_uncertain_marketplace_attempt_is_not_repeated(monkeypatch):
    """A failed or ambiguous service call is recorded and survives recreation of the watcher."""

    async def scenario():
        """Keep the original files and direct the operator to Marketplace after one request."""
        async with running_marketplace(installed="0.3.0") as flow:
            requests, refreshes, update = await marketplace_install_fixture(
                flow, monkeypatch, offered="v0.3.0", install=False
            )
            store = Store(flow.hass, 1, f"open_energy_planner.{flow.entry.entry_id}.marketplace")
            await store.async_remove()
            async with app_first_probe(flow, "0.3.0"):
                await flow.checks[-1]()
                assert await store.async_load() == {
                    "baseline": "0.2.0",
                    "integration_target": "0.3.0",
                }
                marketplace.start(flow.hass, flow.entry)
                await flow.settle()
                await flow.checks[-1]()
                assert requests == ["v0.3.0"]
                assert not refreshes
                assert update.installed_version == "v0.2.0"

    asyncio.run(scenario())


@pytest.mark.parametrize(("refreshed", "expected"), [("v0.3.0", ["v0.3.0"]), ("v0.4.0", [])])
def test_app_first_refreshes_marketplace_only_once_and_rechecks_the_offer(
    monkeypatch, refreshed, expected
):
    """Refresh stale Marketplace information once, then install only the exact app release."""

    async def scenario():
        """Read the real entity's changed state and keep the refresh record across reload."""
        async with running_marketplace(installed="0.3.0") as flow:
            requests, refreshes, update = await marketplace_install_fixture(
                flow, monkeypatch, offered="v0.2.0", refreshed=refreshed
            )
            async with app_first_probe(flow, "0.3.0"):
                await flow.checks[-1]()
                assert refreshes == [(True, True)]
                assert requests == expected
                marketplace.start(flow.hass, flow.entry)
                await flow.settle()
                await flow.checks[-1]()
                assert refreshes == [(True, True)]
                assert requests == expected
                if not expected:
                    notification = _async_get_or_create_notifications(flow.hass)[
                        f"open_energy_planner.{flow.entry.entry_id}.marketplace"
                    ]
                    assert "does not yet offer integration 0.3.0" in notification["message"]
                    assert "after the automatic refresh attempt" in notification["message"]
                    update.repository.display_available_version = "v0.3.0"
                    update.async_write_ha_state()
                    await flow.settle()
                    assert requests == ["v0.3.0"]
                    assert refreshes == [(True, True)]
                assert not any(
                    path in flow.requests for path in ("/store/reload", flow.update_path)
                )

    asyncio.run(scenario())


def test_app_first_restart_closes_installed_request_before_following_newer_app(monkeypatch):
    """Loaded integration files settle their own request even if the app has advanced again."""

    async def scenario():
        """Restore the interrupted request, then stage the next exact Marketplace release."""
        async with running_marketplace(installed="0.4.0") as flow:
            requests, refreshes, update = await marketplace_install_fixture(
                flow, monkeypatch, offered="v0.4.0"
            )
            assert await flow.hass.config_entries.async_unload(flow.entry.entry_id)
            store = Store(flow.hass, 1, f"open_energy_planner.{flow.entry.entry_id}.marketplace")
            await store.async_save({"baseline": "0.2.0", "integration_target": "0.3.0"})
            update.repository.display_installed_version = "v0.3.0"
            update.async_write_ha_state()
            with patch.object(marketplace, "RELEASE", "0.3.0"):
                assert await flow.hass.config_entries.async_setup(flow.entry.entry_id)
                await flow.settle()
                assert await store.async_load() == {"baseline": "0.3.0"}
                async with app_first_probe(flow, "0.4.0"):
                    await flow.checks[-1]()
                    await flow.checks[-1]()
                    assert requests == ["v0.4.0"]
                    assert update.installed_version == "v0.4.0"
                    assert not refreshes
                    assert flow.update_path not in flow.requests

    asyncio.run(scenario())
