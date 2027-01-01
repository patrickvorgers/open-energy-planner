"""Exercise maintenance admission, trust, restart and recovery without production databases."""

import asyncio
import json
import logging
from io import BytesIO
from threading import get_ident

import pytest
from aiohttp.test_utils import TestClient, TestServer

from open_energy_planner.app import create_app
from open_energy_planner.frontend.session import _decode_session
from open_energy_planner.runtime.maintenance import (
    MAINTENANCE,
    SESSION_REVOCATIONS_FILE,
    create_managed_app,
)
from open_energy_planner.storage.adapters.lifecycle.maintenance import (
    JOURNAL_FILE,
    SELECTION_FILE,
    check_candidate,
    read_private,
    recover_source,
    selected_url,
    write_private,
)
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import SqlPlanRepository

TOKEN = "maintenance-test-private-token-123456789"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
SECRET_URL = "postgresql+psycopg://private-user:password-secret@unavailable.invalid/oep_archive"


def journal(root, *, released=False, phase="copying", target_url=SECRET_URL):
    """Seed one private interrupted operation independently of the controller's transitions."""
    SqlPlanRepository(root).close()
    write_private(
        root,
        JOURNAL_FILE,
        {
            "source_url": None,
            "target_url": target_url,
            "released": released,
            "phase": phase,
            "error": None,
        },
    )


def test_maintenance_logs_only_durable_phase_changes(tmp_path, monkeypatch, caplog):
    """Persist phases before announcing them, suppress progress noise and keep database secrets private."""
    from open_energy_planner.runtime import maintenance

    journal(tmp_path)
    host = maintenance.MaintenanceHost(tmp_path, TOKEN, create_app, {})
    with caplog.at_level(logging.INFO, logger=maintenance.__name__):
        asyncio.run(host.record(phase="verifying"))
        asyncio.run(host.record(phase="verifying"))
        asyncio.run(host.record(phase="failed", error="owned failure"))
        assert read_private(tmp_path, JOURNAL_FILE)["phase"] == "failed"

        def fail_write(*_args):
            """Reject the next durable phase without altering its existing journal."""
            raise OSError("private persistence error")

        monkeypatch.setattr(maintenance, "write_private", fail_write)
        with pytest.raises(OSError):
            asyncio.run(host.record(phase="completed"))
    assert [record.levelno for record in caplog.records] == [logging.INFO, logging.WARNING]
    assert "verifying" in caplog.messages[0] and "recovery options" in caplog.messages[1]
    assert "completed" not in caplog.text
    assert "password-secret" not in caplog.text and "private-user" not in caplog.text


def test_gateway_keeps_normal_auth_and_rejects_forged_ingress(tmp_path):
    """Loopback forwarding must not turn a browser-supplied ingress header into authentication."""

    async def scenario():
        """Exercise real app middleware through the managed public endpoint."""
        app = create_managed_app(
            tmp_path, TOKEN, factory=create_app, source="home_assistant", ingress_peer="192.0.2.1"
        )
        async with TestClient(TestServer(app)) as client:
            spoof = {"X-Ingress-Path": "/api/hassio_ingress/forged"}
            assert (await client.get("/v1/snapshot", headers=spoof)).status == 401
            assert (await client.get("/v1/storage/migration", headers=spoof)).status == 401
            assert (await client.get("/data-storage")).status == 200
            assert (await client.get("/v1/snapshot", headers=HEADERS)).status == 200
            response = await client.get("/v1/storage/migration", headers=HEADERS)
            assert response.headers["Cache-Control"] == "no-store"
            assert (await response.json())["running"] is True
            response = await client.post(
                "/v1/storage/migration/check", headers=HEADERS, json={"url": None}
            )
            assert response.status == 400
            assert "password" not in await response.text()

    asyncio.run(scenario())


def test_gateway_forwards_browser_session_cookie_and_validates_origin(tmp_path):
    """A browser session authenticates through the maintenance gateway with its public host."""

    async def scenario():
        app = create_managed_app(tmp_path, TOKEN, factory=create_app, source="home_assistant")
        async with TestClient(TestServer(app)) as client:
            response = await client.get(
                "/v1/notifications",
                headers={**HEADERS, "X-OEP-Browser-Session": "1", "Sec-Fetch-Mode": "cors"},
            )
            assert response.status == 200
            assert "oep_session" in response.cookies
            assert (await client.get("/v1/notifications")).status == 200
            assert (await client.get("/v1/storage/migration")).status == 200
            assert (await client.post("/v1/storage/migration/future")).status == 401
            assert (await client.post("/setup/future.js")).status == 403
            origin = str(client.make_url("/")).rstrip("/")
            guarded = await client.post("/setup/future.js", headers={"Origin": origin})
            assert guarded.status not in {401, 403}
            maintenance_write = await client.post(
                "/v1/storage/migration/future", headers={"Origin": origin}
            )
            assert maintenance_write.status == 400

            # Pause the normal runtime while retaining the same browser and gateway.
            app[MAINTENANCE].accepting = False
            response = await client.get("/setup/session")
            assert response.headers["Cache-Control"] == "no-store"
            assert await response.json() == {
                "ingress": False,
                "authenticated": True,
                "build_info": {"status": "unavailable"},
            }
            response = await client.get("/v1/storage/migration")
            assert response.status == 200
            assert (await response.json())["running"] is False

    asyncio.run(scenario())


def test_paused_gateway_accepts_renews_and_clears_trusted_browser_cookie(tmp_path):
    """The paused maintenance host accepts, renews and signs out a trusted browser cookie."""

    async def scenario():
        """Use the real sign-in route while normal runtime routes are paused."""
        app = create_managed_app(tmp_path, TOKEN, factory=create_app, source="home_assistant")
        async with TestClient(TestServer(app)) as client:
            app[MAINTENANCE].accepting = False
            origin = str(client.make_url("/").origin())
            denied = await client.post("/setup/sign-in", headers={"Origin": origin})
            assert denied.status == 401
            cross_site = await client.post(
                "/setup/sign-in", headers={**HEADERS, "Origin": "https://other.invalid"}
            )
            assert cross_site.status == 403
            response = await client.post(
                "/setup/sign-in",
                headers={**HEADERS, "Origin": origin, "X-OEP-Trust-Browser": "1"},
            )
            assert response.status == 204
            cookie = response.cookies["oep_session"]
            session_id = _decode_session(cookie.value, TOKEN).browser_id
            assert len(session_id) == 32
            assert cookie["max-age"] == "34560000"

            response = await client.get("/setup/session")
            assert response.headers["Cache-Control"] == "no-store"
            assert await response.json() == {
                "ingress": False,
                "authenticated": True,
                "build_info": {"status": "unavailable"},
            }
            renewed = response.cookies["oep_session"]
            renewed_id = _decode_session(renewed.value, TOKEN).browser_id
            assert renewed_id == session_id
            assert renewed["max-age"] == "34560000"

            response = await client.get("/v1/storage/migration")
            assert response.status == 200
            assert response.cookies["oep_session"]["max-age"] == "34560000"
            origin = str(client.make_url("/")).rstrip("/")
            refused = await client.post(
                "/setup/sign-out", headers={"Origin": "https://evil.example"}
            )
            assert refused.status == 403
            assert (await client.get("/v1/storage/migration")).status == 200

            signed_out = await client.post(
                "/setup/sign-out",
                headers={"Origin": origin, "Referer": origin + "/data-storage"},
                allow_redirects=False,
            )
            assert signed_out.status == 303
            assert signed_out.headers["Location"] == "/"
            assert signed_out.cookies["oep_session"]["max-age"] == "0"
            old_session = await client.get(
                "/setup/session", headers={"Cookie": f"oep_session={cookie.value}"}
            )
            assert (await old_session.json())["authenticated"] is False
            assert (
                await client.get(
                    "/v1/storage/migration", headers={"Cookie": f"oep_session={cookie.value}"}
                )
            ).status == 401
            assert (await (await client.get("/setup/session")).json())["authenticated"] is False
            assert (await client.get("/v1/storage/migration")).status == 401

            app[MAINTENANCE].accepting = True
            runtime_session = await client.get(
                "/setup/session", headers={"Cookie": f"oep_session={cookie.value}"}
            )
            assert (await runtime_session.json())["authenticated"] is False

        restarted = create_managed_app(tmp_path, TOKEN, factory=create_app, source="home_assistant")
        async with TestClient(TestServer(restarted)) as client:
            session = await client.get(
                "/setup/session", headers={"Cookie": f"oep_session={cookie.value}"}
            )
            assert (await session.json())["authenticated"] is False
            assert (
                await client.get(
                    "/v1/storage/migration", headers={"Cookie": f"oep_session={cookie.value}"}
                )
            ).status == 401

        async with TestClient(
            TestServer(
                create_managed_app(
                    tmp_path / "remote-http", TOKEN, factory=create_app, source="home_assistant"
                )
            )
        ) as client:
            response = await client.get(
                "/v1/notifications",
                headers={
                    **HEADERS,
                    "X-OEP-Browser-Session": "1",
                    "X-OEP-Trust-Browser": "1",
                    "Sec-Fetch-Mode": "cors",
                    "Host": "oep.example",
                },
            )
            assert response.status == 200
            insecure = response.cookies["oep_session"]
            assert not _decode_session(insecure.value, TOKEN).trusted
            assert not insecure.get("max-age")

    asyncio.run(scenario())


@pytest.mark.parametrize("sign_out", [True, False], ids=["sign-out", "uncheck-trust"])
def test_session_persistence_failure_keeps_revocation_and_allows_retry(
    tmp_path, monkeypatch, sign_out
):
    """A failed revocation write reports retryable failure before the cookie changes."""

    async def scenario():
        """Fail durable revocation, retain it in memory, then retry successfully."""
        app = create_managed_app(tmp_path, TOKEN, factory=create_app, source="home_assistant")
        host = app[MAINTENANCE]
        async with TestClient(TestServer(app)) as client:
            login = await client.get(
                "/v1/notifications",
                headers={
                    **HEADERS,
                    "X-OEP-Browser-Session": "1",
                    "X-OEP-Trust-Browser": "1",
                    "Sec-Fetch-Mode": "cors",
                },
            )
            assert login.status == 200
            session = _decode_session(login.cookies["oep_session"].value, TOKEN)
            session_id = session.browser_id if sign_out else session.credential_id
            origin = str(client.make_url("/")).rstrip("/")
            original_save = host.save_session_revocations
            loop_thread = get_ident()

            async def remove_trust():
                if sign_out:
                    return await client.post(
                        "/setup/sign-out", headers={"Origin": origin}, allow_redirects=False
                    )
                return await client.post("/setup/sign-in", headers={**HEADERS, "Origin": origin})

            def fail_save(_snapshot):
                """Simulate a full data volume from outside the request loop."""
                assert get_ident() != loop_thread
                raise OSError("private persistence failure")

            monkeypatch.setattr(host, "save_session_revocations", fail_save)
            failed = await remove_trust()
            assert failed.status == 503
            assert "oep_session" not in failed.cookies
            assert session_id in host.session_revocations
            assert not (tmp_path / SESSION_REVOCATIONS_FILE).exists()
            assert (await client.get("/v1/storage/migration")).status == 401

            monkeypatch.setattr(host, "save_session_revocations", original_save)
            if not sign_out:
                conflict = await remove_trust()
                assert conflict.status == 409
                assert "oep_session" not in conflict.cookies
            retried = await remove_trust()
            assert retried.status == (303 if sign_out else 204)
            assert retried.cookies["oep_session"]["max-age"] == ("0" if sign_out else "")
            persisted = read_private(tmp_path, SESSION_REVOCATIONS_FILE)["revocations"]
            assert session_id in persisted

    asyncio.run(scenario())


def test_in_flight_migration_check_cannot_restore_signed_out_browser(tmp_path, monkeypatch):
    """A held maintenance response cannot renew a trusted cookie after the same browser signs out."""
    from open_energy_planner.runtime import maintenance

    async def scenario():
        """Hold the migration probe, sign out, then release the late response."""
        started, release = asyncio.Event(), asyncio.Event()
        normal_complete_write = maintenance.complete_write

        async def held_complete_write(save, *args):
            """Pause the probe at the shared write boundary until sign-out has completed."""
            started.set()
            await release.wait()
            await asyncio.to_thread(save, *args)

        app = create_managed_app(tmp_path, TOKEN, factory=create_app, source="home_assistant")
        async with TestClient(TestServer(app)) as client:
            login = await client.get(
                "/v1/notifications",
                headers={
                    **HEADERS,
                    "X-OEP-Browser-Session": "1",
                    "X-OEP-Trust-Browser": "1",
                    "Sec-Fetch-Mode": "cors",
                },
            )
            assert login.status == 200
            trusted = login.cookies["oep_session"].value
            origin = str(client.make_url("/")).rstrip("/")
            monkeypatch.setattr(maintenance, "complete_write", held_complete_write)
            monkeypatch.setattr(
                maintenance,
                "check_destination",
                lambda *_args: {"source": "SQLite", "destination": "PostgreSQL"},
            )
            pending = asyncio.create_task(
                client.post(
                    "/v1/storage/migration/check",
                    headers={"Origin": origin},
                    json={"url": SECRET_URL},
                )
            )
            try:
                await asyncio.wait_for(started.wait(), 5)
                monkeypatch.setattr(maintenance, "complete_write", normal_complete_write)
                signed_out = await asyncio.wait_for(
                    client.post(
                        "/setup/sign-out",
                        headers={"Origin": origin},
                        allow_redirects=False,
                    ),
                    10,
                )
                assert signed_out.status == 303
                release.set()
                late = await asyncio.wait_for(pending, 10)
                assert late.status == 200
                assert "oep_session" not in late.cookies
                replay = await client.get(
                    "/setup/session", headers={"Cookie": f"oep_session={trusted}"}
                )
                assert (await replay.json())["authenticated"] is False
                assert (
                    await client.get(
                        "/v1/storage/migration", headers={"Cookie": f"oep_session={trusted}"}
                    )
                ).status == 401
            finally:
                release.set()
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("file_contents", ["{", '["malformed"]', '{"revocations":{"bad":1}}'])
def test_unreadable_revocation_state_disables_browser_sessions(tmp_path, file_contents):
    """Malformed persisted revocations fail closed before issuing any browser cookie."""

    async def scenario():
        """Start with unreadable revocation state and request persistent browser trust."""
        (tmp_path / SESSION_REVOCATIONS_FILE).write_text(file_contents, encoding="utf-8")
        app = create_managed_app(tmp_path, TOKEN, factory=create_app, source="home_assistant")
        async with TestClient(TestServer(app)) as client:
            response = await client.get(
                "/v1/notifications",
                headers={
                    **HEADERS,
                    "X-OEP-Browser-Session": "1",
                    "X-OEP-Trust-Browser": "1",
                    "Sec-Fetch-Mode": "cors",
                },
            )
            assert response.status == 503
            assert "oep_session" not in response.cookies
            assert "revocations could not be loaded" in await response.text()
            assert (await client.get("/v1/readiness", headers=HEADERS)).status == 200

    asyncio.run(scenario())


def test_trusted_ingress_still_requires_private_proof_on_internal_socket(tmp_path):
    """Only the validated public proxy can assert ingress identity to the managed runtime."""
    from aiohttp import ClientSession

    async def scenario():
        """Contrast trusted outer ingress with an untrusted direct request to the loopback listener."""
        app = create_managed_app(
            tmp_path, TOKEN, factory=create_app, source="home_assistant", ingress_peer="127.0.0.1"
        )
        ingress = {"X-Ingress-Path": "/api/hassio_ingress/real_fixture"}
        async with TestClient(TestServer(app)) as client:
            assert (await client.get("/v1/snapshot")).status == 401
            assert (await client.get("/v1/snapshot", headers=ingress)).status == 200
            assert (await client.get("/v1/storage/migration", headers=ingress)).status == 200
            async with ClientSession() as direct:
                response = await direct.get(
                    app[MAINTENANCE].upstream + "/v1/snapshot", headers=ingress
                )
                assert response.status == 403

    asyncio.run(scenario())


@pytest.mark.parametrize("released", [False, True])
def test_interrupted_migration_is_readable_and_only_unreleased_source_can_restore(
    tmp_path, released
):
    """A process restart retains maintenance UI and blocks all ordinary handlers before recovery."""
    journal(tmp_path, released=released)

    async def scenario():
        """Read durable status, reject unsafe recovery, and resume source only before release."""
        app = create_managed_app(tmp_path, TOKEN, factory=create_app, source="home_assistant")
        async with TestClient(TestServer(app)) as client:
            response = await client.get("/v1/storage/migration", headers=HEADERS)
            status = await response.json()
            assert status["phase"] == "interrupted"
            assert status["can_restore"] is not released
            assert status["can_retry"] is True and not status["running"]
            assert "private-user" not in str(status) and "password-secret" not in str(status)
            assert (await client.get("/v1/snapshot", headers=HEADERS)).status == 503
            from script.runtime.healthcheck import check

            await asyncio.to_thread(check, str(client.make_url("/")).rstrip("/"), TOKEN)
            assert (await client.get("/data-storage")).status == 200
            reopened = await client.get("/")
            assert reopened.status == 200 and reopened.url.path == "/data-storage"
            response = await client.post("/v1/storage/migration/restore", headers=HEADERS, json={})
            assert response.status == (400 if released else 202)
            if not released:
                await app[MAINTENANCE].task
                assert (await client.get("/v1/snapshot", headers=HEADERS)).status == 200
                assert selected_url(tmp_path, SECRET_URL) is None

    asyncio.run(scenario())


def test_completed_migration_reconciles_selected_archive_at_boot(tmp_path):
    """The durable release target wins over a stale selection before the runtime opens."""
    journal(tmp_path, released=True, phase="completed", target_url=None)
    write_private(tmp_path, SELECTION_FILE, {"url": SECRET_URL})

    async def scenario():
        """Read the reopened archive through the normal authenticated gateway."""
        app = create_managed_app(tmp_path, TOKEN, factory=create_app, source="home_assistant")
        async with TestClient(TestServer(app)) as client:
            response = await client.get("/v1/storage/migration", headers=HEADERS)
            status = await response.json()
            assert status["phase"] == "completed"
            assert status["released"] is True and status["running"] is True
            assert status["can_restore"] is False and status["can_retry"] is False
            assert selected_url(tmp_path, SECRET_URL) is None
            assert (await client.get("/v1/snapshot", headers=HEADERS)).status == 200

    asyncio.run(scenario())


@pytest.mark.parametrize("trusted_ingress", [False, True])
def test_interrupted_boot_exposes_only_recovery_routes(tmp_path, trusted_ingress):
    """The outer server preserves trusted prefix and embedded mode while normal routes are paused."""
    journal(tmp_path)

    async def scenario():
        """Inspect the durable phase and the real maintenance routes before source recovery."""
        ingress = "/api/hassio_ingress/fixture"
        headers = {"X-Ingress-Path": ingress}
        app = create_managed_app(
            tmp_path,
            TOKEN,
            factory=create_app,
            source="home_assistant",
            ingress_peer="127.0.0.1" if trusted_ingress else "192.0.2.1",
        )
        async with TestClient(TestServer(app)) as client:
            response = await client.get("/setup/session", headers=headers)
            assert response.headers["Cache-Control"] == "no-store"
            assert await response.json() == {
                "ingress": trusted_ingress,
                "authenticated": False,
                "build_info": {"status": "unavailable"},
            }
            response = await client.get(
                "/workspace?embedded=1", headers=headers, allow_redirects=False
            )
            assert response.status == 302
            assert response.headers["Location"] == (
                f"{ingress if trusted_ingress else ''}/data-storage?embedded=1"
            )
            assert (await client.get("/data-storage", headers=headers)).status == 200
            assert (await client.get("/v1/snapshot", headers={**headers, **HEADERS})).status == 503
            response = await client.get("/v1/storage/migration", headers=headers)
            assert response.status == (200 if trusted_ingress else 401)
            assert read_private(tmp_path, JOURNAL_FILE)["phase"] == "interrupted"

    asyncio.run(scenario())


def test_start_requires_fresh_preflight_explicit_consent_and_single_owner(tmp_path, monkeypatch):
    """Only confirmed preflight starts maintenance. Its task closes admission and owns the operation."""
    from open_energy_planner.runtime import maintenance

    async def scenario():
        """Hold the transfer to prove status stays available and duplicate actions are rejected."""
        app = create_managed_app(tmp_path, TOKEN, factory=create_app, source="home_assistant")
        held = asyncio.Event()

        async def transfer():
            """Keep the operation alive without opening an external destination."""
            await held.wait()

        async with TestClient(TestServer(app)) as client:
            host = app[MAINTENANCE]
            monkeypatch.setattr(host, "transfer", transfer)
            monkeypatch.setattr(
                maintenance,
                "check_destination",
                lambda *args: {"backend": "PostgreSQL", "contains_oep_data": True},
            )
            checked = await client.post(
                "/v1/storage/migration/check", headers=HEADERS, json={"url": SECRET_URL}
            )
            assert checked.status == 200 and checked.headers["Cache-Control"] == "no-store"
            check_id = (await checked.json())["check_id"]
            for body in ({"check_id": check_id}, {"check_id": "stale", "overwrite": True}):
                assert (
                    await client.post("/v1/storage/migration/start", headers=HEADERS, json=body)
                ).status == 400
            response = await client.post(
                "/v1/storage/migration/start",
                headers=HEADERS,
                json={"check_id": check_id, "overwrite": True},
            )
            assert response.status == 202 and response.headers["Cache-Control"] == "no-store"
            status = await response.json()
            assert status["phase"] == "preparing"
            assert not any(
                status[key] for key in ("running", "released", "can_restore", "can_retry")
            )
            persisted = read_private(tmp_path, JOURNAL_FILE)
            assert persisted["released"] is False and persisted["phase"] == "preparing"
            assert (await client.get("/v1/snapshot", headers=HEADERS)).status == 503
            assert (await client.get("/v1/storage/migration", headers=HEADERS)).status == 200
            assert (
                await client.post("/v1/storage/migration/restore", headers=HEADERS, json={})
            ).status == 409
            held.set()

    asyncio.run(scenario())


def test_candidate_checks_rollback_probe_and_preserve_source_recovery(tmp_path):
    """Startup validation neither retains its write probe nor modifies durable source selection."""
    from sqlalchemy import select

    from open_energy_planner.storage.adapters.lifecycle.schema import META

    journal(tmp_path)
    engine = check_candidate(tmp_path, None)
    try:
        with engine.connect() as connection:
            assert connection.scalar(select(META.c.id).where(META.c.id == -1)) is None
        assert read_private(tmp_path, JOURNAL_FILE)["released"] is False
    finally:
        engine.dispose()
    recover_source(tmp_path)
    assert read_private(tmp_path, JOURNAL_FILE)["phase"] == "restored"


def test_release_is_durable_before_runtime_start_and_failed_start_cannot_restore(
    tmp_path, monkeypatch
):
    """Even a startup error after release must not advertise unsafe rollback to old history."""
    from open_energy_planner.runtime import maintenance

    async def scenario():
        """Simulate copy success with SQLite. Inject the failure at the real startup boundary."""
        journal(tmp_path, target_url=None)
        app = create_managed_app(tmp_path, TOKEN, factory=create_app, source="home_assistant")
        async with TestClient(TestServer(app)) as client:
            host = app[MAINTENANCE]
            monkeypatch.setattr(maintenance, "migrate_archive", lambda *args, **kwargs: {})

            async def fail_start(*args):
                """Check crash-safe release intent before any background worker is allowed to run."""
                assert read_private(tmp_path, JOURNAL_FILE)["released"] is True
                raise OSError("secret driver connection failure")

            monkeypatch.setattr(host, "start_runtime", fail_start)
            await host.transfer()
            status = await (await client.get("/v1/storage/migration", headers=HEADERS)).json()
            assert status["released"] is True and status["can_restore"] is False
            assert status["phase"] == "failed" and not status["running"]
            assert "secret" not in str(status)
            with pytest.raises(ValueError, match="unreleased"):
                recover_source(tmp_path)

    asyncio.run(scenario())


def test_sqlite_selection_overrides_stale_external_environment(tmp_path, monkeypatch):
    """Returning to SQLite remains effective after the next process restart despite old container options."""
    write_private(tmp_path, "database-selection.json", {"url": None})
    monkeypatch.setenv("OEP_DATABASE_URL", SECRET_URL)

    async def scenario():
        """Start the actual runtime using explicit SQLite rather than falling back to the environment."""
        app = create_managed_app(tmp_path, TOKEN, factory=create_app, source="home_assistant")
        async with TestClient(TestServer(app)) as client:
            response = await client.get("/v1/storage", headers=HEADERS)
            assert response.status == 200
            assert (await response.json())["backend"] == "sqlite"

    asyncio.run(scenario())


def test_unreadable_journal_keeps_recovery_page_but_never_opens_a_database(tmp_path):
    """Corrupt recovery state cannot silently start SQLite or offer a destructive retry."""
    (tmp_path / "database-migration.json").write_text("{broken", encoding="utf-8")

    async def scenario():
        """Read sanitized status through the stable maintenance host while ordinary APIs remain blocked."""
        app = create_managed_app(tmp_path, TOKEN, factory=create_app, source="home_assistant")
        async with TestClient(TestServer(app)) as client:
            assert (await client.get("/data-storage")).status == 200
            status = await (await client.get("/v1/storage/migration", headers=HEADERS)).json()
            assert status["phase"] == "failed" and status["backend"] == "Unknown"
            assert not status["running"] and not status["can_restore"]
            assert not (tmp_path / "archive.sqlite3").exists()
            assert (
                await client.post(
                    "/v1/storage/migration/retry", headers=HEADERS, json={"overwrite": True}
                )
            ).status == 503

    asyncio.run(scenario())


def test_transfer_waits_for_inflight_writes_and_worker_shutdown(tmp_path, monkeypatch):
    """Copying cannot race an accepted request or any background runtime lifecycle owner."""
    from aiohttp import web, web_protocol

    from open_energy_planner.runtime import maintenance

    original_timeout = web_protocol.ceil_timeout

    def shortened_timeout(timeout):
        """Exercise the default deadline without waiting a minute. Preserve disabled timeouts."""
        return original_timeout(None if timeout is None else 0.01)

    monkeypatch.setattr(web_protocol, "ceil_timeout", shortened_timeout)

    async def scenario():
        """Hold an accepted request until admission has closed, then prove cleanup precedes copying."""
        started, release = asyncio.Event(), asyncio.Event()
        events = []

        def factory(*args, **kwargs):
            """Reuse the actual application and add one held request and a cleanup witness."""
            application = create_app(*args, **kwargs)

            async def held_write(request):
                """Represent an already accepted mutation that must finish before the copy."""
                started.set()
                await release.wait()
                events.append("write committed")
                return web.json_response({"saved": True})

            async def witness(_app):
                """Show when worker shutdown has drained the existing application."""
                yield
                events.append("workers stopped")

            application.router.add_post("/held-write", held_write)
            application.cleanup_ctx.append(witness)
            return application

        def copy(*args, **kwargs):
            """Reject the disposable copy after independently proving the full ordering."""
            assert events == ["write committed", "workers stopped"]
            events.append("copy started")
            raise OSError("simulated destination failure")

        app = create_managed_app(tmp_path, TOKEN, factory=factory, source="home_assistant")
        async with TestClient(TestServer(app)) as client:
            host = app[MAINTENANCE]
            monkeypatch.setattr(maintenance, "migrate_archive", copy)
            pending = asyncio.create_task(client.post("/held-write", headers=HEADERS, json={}))
            await asyncio.wait_for(started.wait(), 5)
            host.preflight = ("isolated-copy-proof", None, None)
            response = await client.post(
                "/v1/storage/migration/start",
                headers=HEADERS,
                json={"check_id": "isolated-copy-proof", "overwrite": True},
            )
            assert response.status == 202
            assert not host.accepting
            assert events == []
            assert (await client.get("/v1/snapshot", headers=HEADERS)).status == 503
            await asyncio.sleep(0.05)
            assert not host.task.done() and events == []
            release.set()
            assert (await pending).status == 200
            await asyncio.wait_for(host.task, 5)
            assert events == ["write committed", "workers stopped", "copy started"]
            assert host.status()["can_restore"] and not host.status()["released"]

    asyncio.run(scenario())


async def _exercise_replacement_boundary(client, host, monkeypatch, boundary):
    """Reach the selected publication boundary through the public start or managed transfer."""
    from open_energy_planner.runtime import maintenance

    if boundary == "intent":
        host.schema_progress = {"state": "ready"}
        host.preflight = ("durability-proof", None, SECRET_URL)
        response = await client.post(
            "/v1/storage/migration/start",
            headers=HEADERS,
            json={"check_id": "durability-proof", "overwrite": True},
        )
        assert response.status == 503
        assert "restart the app" in await response.text()
        assert (await client.get("/data-storage", allow_redirects=False)).status == 200
    elif boundary == "startup-completion":
        await host.restart()
    else:
        monkeypatch.setattr(maintenance, "migrate_archive", lambda *args, **kwargs: {})
        await host.transfer()


@pytest.mark.parametrize(
    ("boundary", "replacement_key", "replacement_value"),
    [
        ("intent", "phase", "preparing"),
        ("release", "released", True),
        ("selection", "filename", "database-selection.json"),
        ("startup-completion", "phase", "completed"),
    ],
    ids=["intent", "release", "selection", "startup-completion"],
)
def test_post_replace_failure_preserves_release_boundary_and_closes_admission(
    tmp_path, monkeypatch, boundary, replacement_key, replacement_value
):
    """A visible replacement followed by a durability error must not restore stale release state or serve writes."""
    from open_energy_planner.runtime.maintenance import MaintenanceHost
    from open_energy_planner.storage.adapters.lifecycle import maintenance as lifecycle
    from open_energy_planner.storage.adapters.lifecycle.files import BootstrapDurabilityError

    async def scenario():
        """Fail after the real file replacement at each boundary, then inspect recovery and restart state."""
        if boundary != "intent":
            journal(tmp_path, target_url=None, released=boundary == "startup-completion")
        app = create_managed_app(tmp_path, TOKEN, factory=create_app, source="home_assistant")
        async with TestClient(TestServer(app)) as client:
            host = app[MAINTENANCE]
            original_write = lifecycle.atomic_json

            def fail_after_replace(target, document, **options):
                """Retain the new visible document while reporting a failed directory durability flush."""
                original_write(target, document, **options)
                replaced = (
                    target.name if replacement_key == "filename" else document.get(replacement_key)
                )
                if replaced == replacement_value:
                    raise BootstrapDurabilityError("fixture directory flush failed")

            monkeypatch.setattr(lifecycle, "atomic_json", fail_after_replace)
            await _exercise_replacement_boundary(client, host, monkeypatch, boundary)
            saved = read_private(tmp_path, JOURNAL_FILE)
            assert saved["released"] is (boundary != "intent")
            assert host.journal["released"] == saved["released"]
            assert not host.accepting and host.runner is None and host.engine is None
            assert (await client.get("/v1/snapshot", headers=HEADERS)).status == 503
            if boundary != "selection":
                assert host.bootstrap_error and not host.status()["can_restore"]
                assert host.journal == saved
            else:
                assert host.status()["can_retry"] and not host.status()["can_restore"]
            reopened = MaintenanceHost(tmp_path, TOKEN, create_app, {"source": "home_assistant"})
            assert reopened.journal["released"] == saved["released"]

    asyncio.run(scenario())


def test_directory_flush_error_reports_visible_bootstrap_replacement(tmp_path, monkeypatch):
    """The persistence helper distinguishes a post-replacement directory error from an unchanged file."""
    import os
    from types import SimpleNamespace

    from open_energy_planner.storage.adapters.lifecycle import files

    def fail_directory_flush(descriptor):
        """Flush the real file normally and fail only the simulated parent directory descriptor."""
        if descriptor == -1:
            raise OSError("fixture directory failure")
        os.fsync(descriptor)

    monkeypatch.setattr(
        files,
        "os",
        SimpleNamespace(
            name="posix",
            chmod=os.chmod,
            replace=os.replace,
            fsync=fail_directory_flush,
            open=lambda *args: -1,
            close=lambda descriptor: None,
            O_RDONLY=os.O_RDONLY,
            O_DIRECTORY=0,
        ),
    )
    target = tmp_path / "bootstrap.json"
    target.write_text('{"released": false}', encoding="utf-8")
    with pytest.raises(files.BootstrapDurabilityError):
        files.atomic_json(target, {"released": True})
    assert read_private(tmp_path, "bootstrap.json") == {"released": True}


@pytest.mark.parametrize("boundary", ["interrupted-boot", "runtime-boot", "transfer", "restart"])
def test_unwritable_failure_journal_keeps_maintenance_reachable(
    tmp_path, monkeypatch, caplog, boundary
):
    """A full volume during failure reporting cannot stop the listener or hide source recovery."""
    from open_energy_planner.runtime import maintenance

    journal(
        tmp_path, target_url=None, phase="restored" if boundary == "runtime-boot" else "copying"
    )

    def fail_runtime(*args, **kwargs):
        """Represent an unavailable runtime while retaining the independent maintenance listener."""
        raise OSError("fixture database unavailable")

    async def scenario():
        """Fail journal writes before startup or during an owned task and read real HTTP recovery status."""
        if boundary in {"interrupted-boot", "runtime-boot"}:
            monkeypatch.setattr(maintenance, "write_private", fail_runtime)
        factory = fail_runtime if boundary == "runtime-boot" else create_app
        app = create_managed_app(tmp_path, TOKEN, factory=factory, source="home_assistant")
        async with TestClient(TestServer(app)) as client:
            host = app[MAINTENANCE]
            if boundary in {"transfer", "restart"}:
                monkeypatch.setattr(maintenance, "write_private", fail_runtime)
                if boundary == "transfer":
                    monkeypatch.setattr(maintenance, "migrate_archive", fail_runtime)
                    await host.transfer()
                else:
                    monkeypatch.setattr(host, "factory", fail_runtime)
                    await host.restart()
            assert (await client.get("/data-storage")).status == 200
            status = await (await client.get("/v1/storage/migration", headers=HEADERS)).json()
            assert status["phase"] == "failed" and not status["running"]
            assert status["can_retry"] and status["can_restore"]
            assert "free space and write permissions" in status["error"]
            assert read_private(tmp_path, JOURNAL_FILE)["released"] is False
            assert host.runner is None and host.engine is None

    asyncio.run(scenario())
    if boundary == "runtime-boot":
        assert "Database runtime boot failed (OSError)" in caplog.text
        assert "fixture database unavailable" not in caplog.text


@pytest.mark.parametrize("released", [False, True])
def test_supervisor_rescue_is_idempotent_and_never_reverts_a_released_target(tmp_path, released):
    """A retained rescue option may restore an interrupted source once but cannot discard post-release data."""
    from open_energy_planner.storage.adapters.lifecycle.maintenance import requested_recovery

    journal(tmp_path, released=released)
    assert requested_recovery(tmp_path) is not released
    assert requested_recovery(tmp_path) is False
    status = read_private(tmp_path, JOURNAL_FILE)
    assert status["phase"] == ("copying" if released else "restored")


def test_gateway_preserves_compressed_json_request_behavior(tmp_path):
    """A body decoded by the public HTTP server must not be forwarded with its old gzip headers or length."""
    import gzip

    from aiohttp import web

    def factory(*args, **kwargs):
        """Add an authenticated JSON echo to observe the managed app's actual decoded input."""
        application = create_app(*args, **kwargs)

        async def echo(request):
            """Return parsed JSON after both HTTP layers without another manual decompressor."""
            return web.json_response(await request.json())

        application.router.add_post("/echo", echo)
        return application

    async def scenario():
        """Send a real compressed HTTP body through the public maintenance gateway."""
        app = create_managed_app(tmp_path, TOKEN, factory=factory, source="home_assistant")
        async with TestClient(TestServer(app)) as client:
            response = await client.post(
                "/echo",
                data=gzip.compress(b'{"value": 17}'),
                headers={**HEADERS, "Content-Type": "application/json", "Content-Encoding": "gzip"},
            )
            assert response.status == 200
            assert await response.json() == {"value": 17}

    asyncio.run(scenario())


def test_gateway_leaves_large_request_limits_with_the_inner_route(tmp_path):
    """History-sized requests retain a larger route limit while ordinary API requests remain bounded."""
    from aiohttp import web

    def factory(*args, **kwargs):
        """Add ordinary and extended JSON routes using the same clone mechanism as production history APIs."""
        application = create_app(*args, **kwargs)

        async def echo(request):
            """Report the actual received payload size after route-owned admission."""
            reader = (
                request.clone(client_max_size=1048576)
                if request.path == "/extended-echo"
                else request
            )
            body = await reader.json()
            return web.json_response({"length": len(body["payload"])})

        application.router.add_post("/ordinary-echo", echo)
        application.router.add_post("/extended-echo", echo)
        return application

    async def scenario():
        """Compare the public gateway outcomes against independently specified route limits."""
        app = create_managed_app(tmp_path, TOKEN, factory=factory, source="home_assistant")
        async with TestClient(TestServer(app)) as client:
            response = await client.post(
                "/extended-echo", headers=HEADERS, json={"payload": "x" * 300000}
            )
            assert response.status == 200
            assert await response.json() == {"length": 300000}
            assert (
                await client.post("/ordinary-echo", headers=HEADERS, json={"payload": "x" * 300000})
            ).status == 413
            assert (
                await client.post(
                    "/extended-echo",
                    headers={**HEADERS, "Content-Type": "application/json"},
                    data=BytesIO(json.dumps({"payload": "x" * 1100000}).encode("utf-8")),
                )
            ).status == 413

    asyncio.run(scenario())


def test_failed_intent_write_keeps_original_runtime_and_status_unchanged(tmp_path, monkeypatch):
    """A full or unwritable bootstrap volume must not enter maintenance or report a migration that never started."""
    from open_energy_planner.runtime import maintenance

    async def scenario():
        """Fail only private intent persistence after preflight and observe the original app still serving."""
        app = create_managed_app(tmp_path, TOKEN, factory=create_app, source="home_assistant")
        async with TestClient(TestServer(app)) as client:
            host = app[MAINTENANCE]
            host.preflight = ("intent-write-proof", None, SECRET_URL)
            host.schema_progress = {"state": "ready"}

            def fail_write(*args):
                """Represent bootstrap disk exhaustion before source shutdown or target rebuilding."""
                raise OSError("fixture disk full")

            monkeypatch.setattr(maintenance, "write_private", fail_write)
            response = await client.post(
                "/v1/storage/migration/start",
                headers=HEADERS,
                json={"check_id": "intent-write-proof", "overwrite": True},
            )
            assert response.status == 503
            assert "free space" in await response.text()
            status = await (await client.get("/v1/storage/migration", headers=HEADERS)).json()
            assert status["phase"] == "idle" and status["running"]
            assert host.task is None and not (tmp_path / "database-migration.json").exists()
            schema = await client.get("/schema-upgrade/status")
            assert await schema.json() == {"state": "ready"}
            assert (await client.get("/v1/snapshot", headers=HEADERS)).status == 200

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["task", "cancelled", "cleanup"])
def test_shutdown_always_drains_runtime_and_closes_session(tmp_path, monkeypatch, failure):
    """Task errors, task cancellation and runtime cleanup errors must never skip client-session cleanup."""
    from types import SimpleNamespace

    from open_energy_planner.runtime.maintenance import MaintenanceHost

    async def scenario():
        """Observe all shutdown owners and preserve the actual failure after cleanup attempts."""
        host = MaintenanceHost(tmp_path, TOKEN, create_app, {"source": "home_assistant"})
        events = []
        host.task = asyncio.get_running_loop().create_future()
        if failure == "cancelled":
            host.task.cancel()
        else:
            host.task.set_exception(OSError("fixture journal write failed"))

        async def stop():
            """Record the required runtime drain even when its own cleanup fails."""
            events.append("runtime stopped")
            if failure == "cleanup":
                raise RuntimeError("fixture runtime cleanup failed")

        async def close_session():
            """Record the final client owner without needing an external network connection."""
            events.append("session closed")

        monkeypatch.setattr(host, "stop_runtime", stop)
        host.session = SimpleNamespace(close=close_session)
        expected = (
            asyncio.CancelledError
            if failure == "cancelled"
            else RuntimeError
            if failure == "cleanup"
            else OSError
        )
        with pytest.raises(expected) as raised:
            await host.close()
        assert events == ["runtime stopped", "session closed"]
        if failure == "cleanup":
            assert isinstance(raised.value.__context__, OSError)

    asyncio.run(scenario())


def test_gateway_shutdown_keeps_proxy_open_until_held_response_finishes(tmp_path, monkeypatch):
    """Drain the inner app while preserving a slow gateway response until all bytes reach its client."""
    from aiohttp import web

    async def scenario():
        """Hold actual downstream writes after upstream acceptance and shut down the real gateway."""
        payload = b"synthetic-download-" * 16384
        writing, release, drained, delivered = (
            asyncio.Event(),
            asyncio.Event(),
            asyncio.Event(),
            asyncio.Event(),
        )
        session_closures = []

        def factory(*args, **kwargs):
            """Add one finite download and witness the real inner runtime's cleanup."""
            application = create_app(*args, **kwargs)

            async def download(_request):
                """Return independent binary content through the production streaming proxy."""
                return web.Response(body=payload)

            application.router.add_get("/held-download", download)
            return application

        app = create_managed_app(tmp_path, TOKEN, factory=factory, source="home_assistant")
        original_write = web.StreamResponse.write
        original_eof = web.StreamResponse.write_eof

        async def write(response, data):
            """Pause only gateway output, preserving the real upstream connection and reader."""
            if response._req.app is app and response._req.path == "/held-download":
                writing.set()
                await release.wait()
            await original_write(response, data)

        async def write_eof(response, data=b""):
            """Observe completion only after the actual outer response finishes writing."""
            gateway_output = response._req is not None and response._req.app is app
            await original_eof(response, data)
            if gateway_output:
                delivered.set()

        monkeypatch.setattr(web.StreamResponse, "write", write)
        monkeypatch.setattr(web.StreamResponse, "write_eof", write_eof)
        client = TestClient(TestServer(app))
        await client.start_server()
        host = app[MAINTENANCE]
        session = host.session
        original_stop = host.stop_runtime

        async def stop_runtime():
            """Signal after real handler/resource draining and engine disposal have completed."""
            await original_stop()
            drained.set()

        monkeypatch.setattr(host, "stop_runtime", stop_runtime)
        original_close = session.close

        async def close_session():
            """Record actual response completion at the original proxy-session lifetime boundary."""
            session_closures.append(delivered.is_set())
            await original_close()

        monkeypatch.setattr(session, "close", close_session)
        response = await client.get("/held-download", headers=HEADERS)
        await asyncio.wait_for(writing.wait(), 2)
        cleanup = asyncio.create_task(client.server.close())
        try:
            await asyncio.wait_for(drained.wait(), 5)
            assert not cleanup.done()
        finally:
            release.set()
        try:
            assert response.status == 200
            assert await asyncio.wait_for(response.read(), 5) == payload
            await asyncio.wait_for(cleanup, 5)
        finally:
            await client.close()
        assert session_closures == [True]
        assert session.closed

    asyncio.run(scenario())


def test_gateway_shutdown_waits_for_transfer_before_draining_runtime(tmp_path, monkeypatch):
    """Public shutdown waits for a transfer, then closes the runtime, engine and session once."""
    from sqlalchemy import event

    async def scenario():
        """Pause the owned transfer and observe actual gateway shutdown and engine disposal."""
        app = create_managed_app(tmp_path, TOKEN, factory=create_app, source="home_assistant")
        client = TestClient(TestServer(app))
        await client.start_server()
        host = app[MAINTENANCE]
        session = host.session
        transfer_release, closing = asyncio.Event(), asyncio.Event()
        operations = []
        event.listen(host.engine, "engine_disposed", lambda _engine: operations.append("disposed"))

        async def transfer():
            """Represent an admitted transfer that must finish before database disposal."""
            await transfer_release.wait()
            operations.append("transfer drained")

        original_drain = host.drain_runtime

        async def drain_runtime():
            """Signal shutdown admission while preserving all original runtime draining."""
            closing.set()
            await original_drain()

        monkeypatch.setattr(host, "drain_runtime", drain_runtime)
        host.task = asyncio.create_task(transfer())
        cleanup = asyncio.create_task(client.server.close())
        try:
            await asyncio.wait_for(closing.wait(), 2)
            assert operations == []
            assert host.runner is not None and host.engine is not None and not session.closed
            assert not cleanup.done()
        finally:
            transfer_release.set()
            await asyncio.wait_for(cleanup, 5)
            await client.close()
        assert operations == ["transfer drained", "disposed"]
        assert host.runner is None and host.engine is None and session.closed

    asyncio.run(scenario())


def test_overlapping_preflight_is_rejected_without_replacing_first_check(tmp_path, monkeypatch):
    """An overlapping editor receives conflict while the original check retains authority to start."""
    from threading import Event

    from open_energy_planner.runtime import maintenance

    async def scenario():
        """Hold the real off-loop check, reject its competitor, then use the first returned check identifier."""
        app = create_managed_app(tmp_path, TOKEN, factory=create_app, source="home_assistant")
        started, release = Event(), Event()

        def check(*args):
            """Hold a disposable preflight so the competing request cannot merely run afterward."""
            started.set()
            assert release.wait(5)
            return {"backend": "SQLite", "contains_oep_data": True}

        async with TestClient(TestServer(app)) as client:
            monkeypatch.setattr(maintenance, "check_destination", check)
            first = asyncio.create_task(
                client.post("/v1/storage/migration/check", headers=HEADERS, json={"url": None})
            )
            assert await asyncio.to_thread(started.wait, 3)
            try:
                second = await asyncio.wait_for(
                    client.post("/v1/storage/migration/check", headers=HEADERS, json={"url": None}),
                    2,
                )
                assert second.status == 409
            finally:
                release.set()
            evidence = await (await first).json()
            assert app[MAINTENANCE].preflight[0] == evidence["check_id"]

            async def transfer():
                """Avoid an irrelevant self-copy while proving the original confirmation remains accepted."""

            monkeypatch.setattr(app[MAINTENANCE], "transfer", transfer)
            response = await client.post(
                "/v1/storage/migration/start",
                headers=HEADERS,
                json={"check_id": evidence["check_id"], "overwrite": True},
            )
            assert response.status == 202

    asyncio.run(scenario())


@pytest.mark.parametrize("fail", [False, True])
def test_schema_update_progress_is_reachable_before_runtime_start(tmp_path, monkeypatch, fail):
    """The gateway preserves counters across refresh, hides exceptions and reopens only on success."""
    from threading import Event

    from open_energy_planner.storage.adapters.lifecycle import schema_versions
    from open_energy_planner.storage.adapters.lifecycle.schema_progress import (
        SchemaPhase,
        report_schema_progress,
    )

    SqlPlanRepository(tmp_path).close()
    entered, finish = Event(), Event()

    def convert(_connection):
        """Pause the real startup transaction at a deterministic batch boundary."""
        report_schema_progress(SchemaPhase.CONVERTING, done=42, total=94)
        entered.set()
        if not finish.wait(timeout=10):
            raise TimeoutError("Test did not release its conversion")
        if fail:
            raise OSError("private-schema-test-sentinel")

    previous = schema_versions.SCHEMA_VERSION
    monkeypatch.setattr(schema_versions, "SCHEMA_VERSION", previous + 1)
    monkeypatch.setitem(
        schema_versions.SCHEMA_CONVERSIONS,
        previous,
        schema_versions.SchemaConversion(convert, "Synthetic conversion"),
    )

    async def scenario():
        """Exercise the versioned runner through authenticated and public gateway routes."""
        app = create_managed_app(tmp_path, TOKEN, factory=create_app, source="home_assistant")
        async with TestClient(TestServer(app)) as client:
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                for _ in range(2):
                    status = await client.get("/schema-upgrade/status")
                    assert status.headers["Cache-Control"] == "no-store"
                    assert await status.json() == {
                        "state": "running",
                        "phase": "converting",
                        "done": 42,
                        "total": 94,
                        "step": 1,
                        "steps": 1,
                        "conversion": "Synthetic conversion",
                    }
                response = await client.get("/overview")
                assert response.url.path == "/schema-upgrade"
                assert "Updating the database" in await response.text()
                assert (await client.get("/v1/snapshot", headers=HEADERS)).status == 503
                from script.runtime.healthcheck import check

                await asyncio.to_thread(check, str(client.make_url("/")).rstrip("/"), TOKEN)
            finally:
                finish.set()
            await app[MAINTENANCE].boot_task
            status = await client.get("/schema-upgrade/status")
            assert await status.json() == {"state": "failed" if fail else "ready"}
            assert "private-schema-test-sentinel" not in await status.text()
            response = await client.get("/v1/snapshot", headers=HEADERS)
            assert response.status == (503 if fail else 200)
            if not fail:
                await _assert_transfer_recovery_after_schema_update(client, app, monkeypatch)

    asyncio.run(scenario())


async def _assert_transfer_recovery_after_schema_update(client, app, monkeypatch):
    """Keep the normal recovery page reachable after a completed schema upgrade."""
    from open_energy_planner.runtime import maintenance

    def fail_copy(*_args, **_kwargs):
        """Stop the copy before connecting to the synthetic destination."""
        raise OSError("Synthetic copy failure")

    monkeypatch.setattr(maintenance, "migrate_archive", fail_copy)
    monkeypatch.setattr(
        maintenance,
        "check_destination",
        lambda *_args: {"backend": "PostgreSQL", "contains_oep_data": False},
    )
    checked = await client.post(
        "/v1/storage/migration/check", headers=HEADERS, json={"url": SECRET_URL}
    )
    assert checked.status == 200
    response = await client.post(
        "/v1/storage/migration/start",
        headers=HEADERS,
        json={"check_id": (await checked.json())["check_id"], "overwrite": True},
    )
    assert response.status == 202
    await app[MAINTENANCE].task
    response = await client.get("/data-storage", allow_redirects=False)
    assert response.status == 200
    recovery = await client.get("/v1/storage/migration", headers=HEADERS)
    status = await recovery.json()
    assert status["phase"] == "failed"
    assert status["can_retry"] and status["can_restore"]


@pytest.mark.parametrize("phase", ["completed", "interrupted"])
def test_schema_upgrade_retains_journal_recovery_when_runtime_fails(tmp_path, monkeypatch, phase):
    """Retry a runtime failure after schema conversion on a journal-managed database."""
    from open_energy_planner.storage.adapters.lifecycle import schema_versions
    from open_energy_planner.storage.adapters.lifecycle.schema_progress import (
        SchemaPhase,
        report_schema_progress,
    )

    journal(tmp_path, phase=phase, target_url=None, released=True)

    def convert(_connection):
        """Signal a conversion from the normal database-opening route."""
        report_schema_progress(SchemaPhase.CONVERTING, done=1, total=1)

    previous = schema_versions.SCHEMA_VERSION
    monkeypatch.setattr(schema_versions, "SCHEMA_VERSION", previous + 1)
    monkeypatch.setitem(
        schema_versions.SCHEMA_CONVERSIONS,
        previous,
        schema_versions.SchemaConversion(convert, "Synthetic conversion"),
    )
    startup = {"fail": True}

    def factory(*args, **kwargs):
        """Fail once after opening the archive, then allow the journal retry."""
        if startup["fail"]:
            raise OSError("Synthetic runtime failure")
        return create_app(*args, **kwargs)

    async def scenario():
        """Keep Data storage and retry reachable before marking the upgraded runtime ready."""
        app = create_managed_app(tmp_path, TOKEN, factory=factory, source="home_assistant")
        async with TestClient(TestServer(app)) as client:
            host = app[MAINTENANCE]
            await host.boot_task
            if phase == "interrupted":
                response = await client.post(
                    "/v1/storage/migration/retry", headers=HEADERS, json={}
                )
                assert response.status == 202
                await host.task
            status = await (await client.get("/v1/storage/migration", headers=HEADERS)).json()
            assert status["phase"] == "failed"
            assert status["can_retry"] and not status["can_restore"]
            assert (await client.get("/data-storage", allow_redirects=False)).status == 200
            assert await (await client.get("/schema-upgrade/status")).json() == {"state": "failed"}

            startup["fail"] = False
            response = await client.post("/v1/storage/migration/retry", headers=HEADERS, json={})
            assert response.status == 202
            await host.task
            assert await (await client.get("/schema-upgrade/status")).json() == {"state": "ready"}
            assert (await client.get("/v1/snapshot", headers=HEADERS)).status == 200

    asyncio.run(scenario())


def _seed_legacy_archive(engine):
    """Construct the released tables without opening them through the current repository."""
    from tests.database.support.archive_schema_v1 import SCHEMA

    with engine.begin() as connection:
        SCHEMA.create_all(connection)
        connection.execute(SCHEMA.tables["oep_archive_meta"].insert().values(id=1, version=1))
        connection.execute(
            SCHEMA.tables["oep_archive_state"]
            .insert()
            .values(
                id=1,
                payload='{"instance_id":"fixture-installation","enabled":true,'
                '"last_control_id":null,"acknowledged_plan":null,"plan":null}',
            )
        )


def test_destination_preflight_rejects_legacy_archive_before_pausing(tmp_path, monkeypatch):
    """Keep the original runtime available when a distinct destination needs a schema upgrade."""
    from open_energy_planner.storage.adapters.lifecycle import maintenance as lifecycle
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import archive_engine

    destination = tmp_path / "destination"
    engine = archive_engine(destination)
    try:
        _seed_legacy_archive(engine)
    finally:
        engine.dispose()

    def isolated_engine(root, url):
        """Route the synthetic external destination to a separate SQLite archive."""
        return archive_engine(destination if url == SECRET_URL else root)

    monkeypatch.setattr(lifecycle, "archive_engine", isolated_engine)

    async def scenario():
        """Test the actual destination through the authenticated preflight."""
        app = create_managed_app(tmp_path, TOKEN, factory=create_app, source="home_assistant")
        async with TestClient(TestServer(app)) as client:
            response = await client.post(
                "/v1/storage/migration/check", headers=HEADERS, json={"url": SECRET_URL}
            )
            assert response.status == 400
            assert "destination archive is incompatible" in await response.text()
            status = await (await client.get("/v1/storage/migration", headers=HEADERS)).json()
            assert status["phase"] == "idle" and status["running"]
            assert (await client.get("/v1/snapshot", headers=HEADERS)).status == 200

    asyncio.run(scenario())


def test_retry_of_legacy_source_preserves_restore_path(tmp_path, monkeypatch):
    """Refuse the copy without activating its destination and explain how to upgrade the source."""
    from sqlalchemy import inspect

    from open_energy_planner.runtime import maintenance
    from open_energy_planner.storage.adapters.lifecycle.schema_versions import SCHEMA_VERSION
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import archive_engine
    from tests.database.support.archive_schema_v1 import SCHEMA

    source = tmp_path / "source"
    destination = tmp_path / "destination"
    engine = archive_engine(source)
    target = archive_engine(destination)
    try:
        _seed_legacy_archive(engine)
        write_private(
            source,
            JOURNAL_FILE,
            {"source_url": None, "target_url": SECRET_URL, "released": False, "phase": "copying"},
        )

        def isolated_engine(_root, url):
            """Keep the real migration on isolated source and destination databases."""
            return target if url == SECRET_URL else engine

        monkeypatch.setattr(maintenance, "archive_engine", isolated_engine)

        async def scenario():
            """Retry the real transfer and preserve the original pre-release disposition."""
            app = create_managed_app(source, TOKEN, factory=create_app, source="home_assistant")
            async with TestClient(TestServer(app)) as client:
                response = await client.post(
                    "/v1/storage/migration/retry", headers=HEADERS, json={"overwrite": True}
                )
                assert response.status == 202
                await app[MAINTENANCE].task
                status = await (await client.get("/v1/storage/migration", headers=HEADERS)).json()
                assert status["phase"] == "failed" and status["can_restore"]
                assert not status["can_retry"]
                assert "Restore the previous database so OEP can upgrade it" in status["error"]
                response = await client.post(
                    "/v1/storage/migration/retry", headers=HEADERS, json={"overwrite": True}
                )
                assert response.status == 400
                assert read_private(source, JOURNAL_FILE)["source_upgrade_required"] is True
                legacy_meta = SCHEMA.tables["oep_archive_meta"]
                with engine.connect() as connection:
                    assert (
                        connection.scalar(
                            legacy_meta.select().with_only_columns(legacy_meta.c.version)
                        )
                        == 1
                    )
                assert inspect(target).get_table_names() == []

                response = await client.post(
                    "/v1/storage/migration/restore", headers=HEADERS, json={}
                )
                assert response.status == 202
                await app[MAINTENANCE].task
                status = await (await client.get("/v1/storage/migration", headers=HEADERS)).json()
                assert status["phase"] == "restored" and status["running"]
                assert await (await client.get("/schema-upgrade/status")).json() == {
                    "state": "ready"
                }
                assert (await client.get("/v1/snapshot", headers=HEADERS)).status == 200
                with engine.connect() as connection:
                    assert (
                        connection.scalar(
                            legacy_meta.select().with_only_columns(legacy_meta.c.version)
                        )
                        == SCHEMA_VERSION
                    )

        asyncio.run(scenario())
    finally:
        engine.dispose()
        target.dispose()


def test_retry_of_compatible_archive_upgrades_the_verified_copy(tmp_path, monkeypatch):
    """Retry an unreleased schema 2 migration through the real authenticated gateway."""
    from open_energy_planner.runtime import maintenance
    from open_energy_planner.storage.adapters.lifecycle import maintenance as lifecycle
    from open_energy_planner.storage.adapters.lifecycle.schema_versions import (
        SCHEMA_VERSION,
        read_schema_version,
    )
    from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import archive_engine
    from tests.database.support.legacy_forecast_ownership import use_legacy_forecast_ownership

    root, destination = tmp_path / "source", tmp_path / "destination"
    journal(root)
    source = archive_engine(root)
    try:
        with source.begin() as writer:
            use_legacy_forecast_ownership(writer, 2)
    finally:
        source.dispose()

    def isolated_engine(app_root, url):
        """Map the fixture URL to a separate SQLite database without network access."""
        return archive_engine(destination if url == SECRET_URL else app_root)

    monkeypatch.setattr(maintenance, "archive_engine", isolated_engine)
    monkeypatch.setattr(lifecycle, "archive_engine", isolated_engine)

    async def scenario():
        """Require a running, released target while the former archive remains readable."""
        app = create_managed_app(root, TOKEN, factory=create_app, source="home_assistant")
        async with TestClient(TestServer(app)) as client:
            response = await client.post(
                "/v1/storage/migration/retry", headers=HEADERS, json={"overwrite": True}
            )
            assert response.status == 202
            await app[MAINTENANCE].task
            response = await client.get("/v1/storage/migration", headers=HEADERS)
            status = await response.json()
            assert status["phase"] == "completed" and status["running"]
            assert (await client.get("/v1/snapshot", headers=HEADERS)).status == 200
            assert selected_url(root, None) == SECRET_URL
            with app[MAINTENANCE].engine.connect() as reader:
                assert read_schema_version(reader) == SCHEMA_VERSION

    asyncio.run(scenario())
    source = archive_engine(root)
    try:
        with source.connect() as reader:
            assert read_schema_version(reader) == 2
    finally:
        source.dispose()


def test_unsupported_schema_version_logs_owned_message_without_traceback(
    tmp_path, monkeypatch, caplog
):
    """A newer or older database fails startup with one clear message and no exception trace."""
    from open_energy_planner.build_info import BUILD_INFO
    from open_energy_planner.runtime import maintenance
    from open_energy_planner.storage.adapters.lifecycle.schema_versions import (
        UnsupportedSchemaVersion,
    )

    monkeypatch.setitem(BUILD_INFO, "version", "9.8.7")
    monkeypatch.setitem(BUILD_INFO, "build", "synthetic-build-7.3")
    monkeypatch.setitem(BUILD_INFO, "revision", "synthetic-revision")

    def fail_open(*_args, **_kwargs):
        """Represent a database whose schema version this build cannot read."""
        raise UnsupportedSchemaVersion(999, supported=41)

    monkeypatch.setattr(maintenance, "open_runtime_engine", fail_open)

    async def scenario():
        """Exercise real managed startup and inspect the public maintenance status."""
        app = create_managed_app(tmp_path, TOKEN, factory=create_app, source="home_assistant")
        async with TestClient(TestServer(app)) as client:
            host = app[MAINTENANCE]
            status = await (await client.get("/v1/storage/migration", headers=HEADERS)).json()
            assert status["phase"] == "failed" and not status["running"]
            assert (
                "Database schema version 999 is not supported. "
                "Open Energy Planner 9.8.7 (build synthetic-build-7.3) "
                "supports schema version 41."
            ) in status["error"]
            assert host.runner is None and host.engine is None

    with caplog.at_level(logging.INFO):
        asyncio.run(scenario())
    records = [record for record in caplog.records if record.name == maintenance.__name__]
    assert any(
        "Database schema version 999 is not supported." in record.message
        and "supports schema version 41" in record.message
        for record in records
    )
    assert all(record.exc_info is None for record in records)
    assert "Traceback" not in caplog.text
    assert (
        "Application version: 9.8.7. Build number: synthetic-build-7.3. "
        "Source revision: synthetic-revision."
    ) in caplog.messages


def test_storage_durability_error_wins_over_stale_startup_error(tmp_path):
    """A failed recovery save keeps its storage repair advice visible after an unsupported schema."""
    from open_energy_planner.runtime import maintenance

    host = maintenance.MaintenanceHost(tmp_path, TOKEN, create_app, {})
    host.startup_error = "Database schema version 999 is not supported."
    host.durability_error = True
    status = host.status()
    assert status["phase"] == "failed"
    assert "durably saved" in status["error"]
    assert "schema version 999" not in status["error"]


def test_fresh_storage_error_replaces_stale_startup_error(tmp_path, monkeypatch):
    """A failed failure save keeps its storage repair advice visible after an unsupported schema."""
    from open_energy_planner.runtime import maintenance

    host = maintenance.MaintenanceHost(tmp_path, TOKEN, create_app, {})
    host.journal = {"phase": "failed", "released": False}
    host.startup_error = "Database schema version 999 is not supported."

    def fail_write(*_args):
        """Reject the failure journal write with a storage error."""
        raise OSError("private persistence error")

    monkeypatch.setattr(maintenance, "write_private", fail_write)
    asyncio.run(host._record_migration_failure("Database schema version 999 is not supported."))
    status = host.status()
    assert status["phase"] == "failed"
    assert "could not be saved" in status["error"]
    assert "schema version 999" not in status["error"]
