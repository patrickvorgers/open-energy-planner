"""Exercise installed Marketplace state, durable update attempts and Core's store client."""

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("homeassistant", reason="Run with the real HA integration suite")

from aiohasupervisor import SupervisorClient
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from homeassistant.components import persistent_notification
from homeassistant.components.hassio import handler
from homeassistant.helpers import entity_registry as er

from custom_components.open_energy_planner.client import ReleaseMismatchError
from custom_components.open_energy_planner.supervisor import marketplace
from tests.custom_component.support.chain import running_chain

APP_STORE = "https://github.com/patrickvorgers/open-energy-planner#ha-app-store"


@pytest.mark.parametrize(
    "offer",
    [
        "matching",
        "ahead",
        "delayed",
        "restart",
        "uncertain",
        "docker",
        "ready",
        "app_first",
        "foreign",
        "alternate_slug",
        "fork",
        "wrong_branch",
    ],
)
def test_marketplace_update(offer):
    """Only the installed official target may drive the standard, unpinned Supervisor update."""

    async def scenario():
        """Use a real registry, state machine, persisted Store and Core client on isolated HTTP."""
        requests = []
        info_reads = []
        repository_reads = []
        repository_slug = "35c3ba25" if offer == "matching" else "08c3ba25"
        app_slug = f"{repository_slug}_open_energy_planner"
        source = {
            "alternate_slug": "https://github.com/PatrickVorgers/Open-Energy-Planner.git#ha-app-store",
            "fork": "https://github.com/third-party/open-energy-planner#ha-app-store",
            "wrong_branch": "https://github.com/patrickvorgers/open-energy-planner#main",
        }.get(offer, APP_STORE)
        app = json.loads(Path(__file__).with_name("supervisor_app_info.json").read_text())

        app.update(slug=app_slug, repository=repository_slug)

        if offer == "ready":
            app["version_latest"] = "0.3.0"
            app["update_available"] = True
        if offer == "app_first":
            app["version"] = "0.4.0"

        async def route(request):
            """Model a stale store and record exactly which mutating calls reached Supervisor."""
            if request.path == f"/store/repositories/{repository_slug}":
                repository_reads.append(repository_slug)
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
            if request.method == "GET" and request.path == f"/addons/{app_slug}/info":
                info_reads.append(app["version"])
                return web.json_response({"result": "ok", "data": app})
            requests.append((request.method, request.path))
            if request.path == "/store/reload":
                app["version_latest"] = (
                    "0.4.0" if offer == "ahead" else "0.2.0" if offer == "delayed" else "0.3.0"
                )
                app["update_available"] = app["version_latest"] != app["version"]
            elif request.path == f"/store/addons/{app_slug}/update":
                if offer != "uncertain":
                    app["version"] = app["version_latest"]
            else:
                raise web.HTTPNotFound
            return web.json_response({"result": "ok", "data": {}})

        api = web.Application()
        api.router.add_get("/addons/{slug}/info", route)
        api.router.add_get("/store/repositories/{slug}", route)
        api.router.add_post("/{path:.*}", route)
        async with (
            TestServer(api) as server,
            ClientSession() as session,
            running_chain() as (hass, entry, *_),
        ):
            client = SupervisorClient(str(server.make_url("/")), "fixture-token", session=session)
            registry = er.async_get(hass)
            entity = registry.async_get_or_create(
                "update", "marketplace", "1444075572", suggested_object_id="renamed_repository"
            )
            hass.states.async_set(
                entity.entity_id, "on", {"installed_version": "v0.2.0", "latest_version": "v0.3.0"}
            )
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, "supervisor": True, "ui_url": f"/app/{app_slug}"}
            )
            if offer == "foreign":
                hass.config_entries.async_update_entry(
                    entry, data={**entry.data, "ui_url": "/app/local_open_energy_planner"}
                )
            if offer != "docker":
                hass.config.components.add("hassio")
            checks = []
            tasks = []
            create_task = type(entry).async_create_background_task

            def track(entry, hass, target, name, **kwargs):
                """Wait for only the finite update tasks, excluding the long-lived plan watch."""
                task = create_task(entry, hass, target, name, **kwargs)
                if name in {"Recover planner update", "Check installed planner release"}:
                    tasks.append(task)
                return task

            async def settle():
                """Dispatch real state events and wait for durable writes and Supervisor responses."""
                await hass.async_block_till_done()
                await asyncio.gather(*tasks)
                tasks.clear()

            def interval(_hass, action, _interval):
                """Capture the normal periodic reconciliation for deterministic restart checks."""
                checks.append(action)
                return lambda: None

            with (
                patch.object(marketplace, "RELEASE", "0.2.0"),
                patch.object(type(entry), "async_create_background_task", track),
                patch.object(handler, "get_supervisor_client", return_value=client),
                patch.object(marketplace, "async_track_time_interval", interval),
            ):
                marketplace.start(hass, entry)
                await settle()
                if offer == "foreign":
                    assert not checks
                    assert not info_reads
                    assert not repository_reads
                    return
                await checks[-1]()
                assert not requests
                hass.states.async_set("update.unrelated", "off", {"installed_version": "v0.9.0"})
                await hass.async_block_till_done()
                assert not requests
                if offer == "restart":
                    assert await hass.config_entries.async_unload(entry.entry_id)
                    with patch.object(marketplace, "RELEASE", "0.3.0"):
                        hass.states.async_set(
                            entity.entity_id, "off", {"installed_version": "v0.3.0"}
                        )
                        assert await hass.config_entries.async_setup(entry.entry_id)
                        await settle()
                        assert app["version"] == "0.3.0"
                else:
                    hass.states.async_set(entity.entity_id, "off", {"installed_version": "v0.3.0"})
                await settle()
                await checks[-1]()
                if offer == "matching":
                    coordinator = entry.runtime_data
                    with patch.object(
                        persistent_notification,
                        "async_create",
                        wraps=persistent_notification.async_create,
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
                if offer == "docker":
                    assert not requests
                    assert not info_reads
                    assert not repository_reads
                    return
                if offer in {"fork", "wrong_branch"}:
                    assert repository_reads
                    assert not info_reads
                    assert not requests
                    return
                if offer == "app_first":
                    assert not requests
                    assert app["version"] == "0.4.0"
                    return
                if offer == "delayed":
                    assert requests == [("POST", "/store/reload")]
                    app["version_latest"] = "0.3.0"
                    app["update_available"] = True
                await checks[-1]()
                marketplace.start(hass, entry)
                await settle()
                await checks[-1]()
                expected = [] if offer == "ready" else [("POST", "/store/reload")]
                if offer != "ahead":
                    expected.append(("POST", f"/store/addons/{app_slug}/update"))
                assert requests == expected
                assert info_reads[-1] == app["version"]
                assert app["version"] == ("0.2.0" if offer in {"uncertain", "ahead"} else "0.3.0")

    asyncio.run(scenario())
