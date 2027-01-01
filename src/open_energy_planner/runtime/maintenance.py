"""Keep the maintenance UI alive while draining and restarting the database-owning app runtime."""

import asyncio
import hmac
import logging
import os
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from aiohttp import ClientError, ClientSession, ClientTimeout, web

from open_energy_planner.app import DEFAULT_REQUEST_LIMIT_KIB, MIN_API_TOKEN_LENGTH
from open_energy_planner.build_info import BUILD_INFO
from open_energy_planner.core.units import BYTES_PER_KIB
from open_energy_planner.frontend.assets import is_public
from open_energy_planner.frontend.assets import register as register_assets
from open_energy_planner.frontend.session import (
    BROWSER_SESSION_CHANGES,
    SESSION_REVOCATION_BLOCK_ALL,
    SESSION_REVOCATIONS,
    BrowserSessionChanges,
    has_session_cookie,
    redirect_after_sign_out,
    renew_session_cookie,
    same_origin_write,
    sign_in_response,
)
from open_energy_planner.ingress import INGRESS_PEER, prefix
from open_energy_planner.mcp.access import MCP_PATH, NO_STORE
from open_energy_planner.mcp.protocol import INPUT_LIMIT_BYTES
from open_energy_planner.runtime.diagnostics.logging import (
    failure_trace,
    log_application_identity,
    request_error_message,
)
from open_energy_planner.storage.adapters.lifecycle.files import BootstrapDurabilityError
from open_energy_planner.storage.adapters.lifecycle.maintenance import (
    INCOMPATIBLE_DESTINATION,
    JOURNAL_FILE,
    DestinationCheckError,
    MigrationPhase,
    activate,
    check_candidate,
    check_destination,
    connection_description,
    describe,
    open_runtime_engine,
    read_private,
    recover_source,
    selected_url,
    write_private,
)
from open_energy_planner.storage.adapters.lifecycle.migration import (
    SourceArchiveNeedsUpgrade,
    migrate_archive,
)
from open_energy_planner.storage.adapters.lifecycle.schema_progress import (
    SCHEMA_CONVERSION,
    SCHEMA_PROGRESS,
    SchemaPhase,
)
from open_energy_planner.storage.adapters.lifecycle.schema_versions import (
    UnsupportedSchemaVersion,
)
from open_energy_planner.storage.adapters.lifecycle.sqlalchemy import archive_engine
from open_energy_planner.storage.writes import complete_write

MAINTENANCE = web.AppKey("storage-maintenance", object)
MAX_REQUEST_BYTES = DEFAULT_REQUEST_LIMIT_KIB * BYTES_PER_KIB
PROXY_TIMEOUT_SECONDS = 300
HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
SESSION_REVOCATIONS_FILE = "browser-session-revocations.json"
ACTIVE_PHASES = frozenset(
    {
        MigrationPhase.PREPARING,
        MigrationPhase.COPYING,
        MigrationPhase.VERIFYING,
        MigrationPhase.CHECKING,
        MigrationPhase.RESTARTING,
    }
)


def _unsupported_schema_message(error):
    """Explain an unsupported database schema version without exception detail."""
    build = BUILD_INFO.get("build") or "unversioned"
    return (
        f"Database schema version {error.version} is not supported. "
        f"Open Energy Planner {BUILD_INFO['version']} (build {build}) "
        f"supports schema version {error.supported}. "
        "Restore a matching backup or install the matching app version."
    )


def _load_session_revocations(root):
    """Load only future signed-session revocations from the private app state file."""
    now = int(time.time())
    blocked = {SESSION_REVOCATION_BLOCK_ALL: 2**63 - 1}
    if not (Path(root) / SESSION_REVOCATIONS_FILE).exists():
        return {}
    try:
        document = read_private(root, SESSION_REVOCATIONS_FILE)
    except (OSError, ValueError, TypeError):
        return blocked
    entries = document.get("revocations") if isinstance(document, dict) else None
    if not isinstance(entries, dict):
        return blocked
    revoked = {}
    for session_id, expiry in entries.items():
        if (
            not isinstance(session_id, str)
            or (session_id != SESSION_REVOCATION_BLOCK_ALL and len(session_id) != 32)
            or type(expiry) is not int
        ):
            return blocked
        if expiry > now:
            revoked[session_id] = expiry
    return revoked


def _log_migration_phase(phase):
    """Explain a phase after its recovery journal has been saved."""
    if phase in {MigrationPhase.FAILED, MigrationPhase.INTERRUPTED}:
        level = logging.WARNING
        explanation = (
            "Review database recovery options before retrying. Normal operation remains paused."
        )
    elif phase in {MigrationPhase.COMPLETED, MigrationPhase.RESTORED}:
        level = logging.INFO
        explanation = "The selected database is verified and the runtime has started."
    else:
        level = logging.INFO
        explanation = (
            "Normal operation resumes only after database verification and runtime startup."
        )
    logging.getLogger(__name__).log(level, "Database maintenance phase: %s. %s", phase, explanation)


class MaintenanceHost:
    """Own one runtime, one serialized migration and a private journal. Never hot-swap its stores."""

    def __init__(self, root, token, factory, options):
        """Retain composition parameters, not database-backed service objects across restarts."""
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.token, self.factory, self.options = token, factory, options
        self.gateway_token = uuid4().hex
        self.configured_url = os.environ.get("OEP_DATABASE_URL")
        self.bootstrap_error = False
        self.durability_error = False
        self.startup_error = None
        try:
            self.journal = read_private(root, JOURNAL_FILE)
            self.active_url = selected_url(root, self.configured_url)
            describe(self.active_url)
            if self.journal is not None:
                if type(self.journal["released"]) is not bool or self.journal[
                    "phase"
                ] not in ACTIVE_PHASES | {
                    MigrationPhase.COMPLETED,
                    MigrationPhase.RESTORED,
                    MigrationPhase.FAILED,
                    MigrationPhase.INTERRUPTED,
                }:
                    raise ValueError("Invalid maintenance journal")
                if type(self.journal.get("source_upgrade_required", False)) is not bool:
                    raise ValueError("Invalid source upgrade requirement")
                describe(self.journal["source_url"])
                describe(self.journal["target_url"])
        except (OSError, ValueError, TypeError, KeyError):
            self.journal = None
            self.bootstrap_error = True
        self.runner = self.session = self.task = self.engine = None
        self.upstream = None
        self.accepting = False
        self.lock = asyncio.Lock()
        self.preflight = None
        self.progress = None
        self.schema_progress = None
        self.boot_task = None
        self.schema_started = asyncio.Event()
        self.session_revocations = _load_session_revocations(self.root)
        self.browser_sessions = BrowserSessionChanges(
            save_revocations=lambda snapshot: self.save_session_revocations(snapshot)
        )

    def save_session_revocations(self, snapshot):
        """Persist the immutable-by-ownership snapshot before sign-out completes."""
        write_private(self.root, SESSION_REVOCATIONS_FILE, {"revocations": snapshot})

    async def record(self, **changes):
        """Replace private recovery evidence before crossing any externally meaningful boundary."""
        if self.bootstrap_error:
            raise OSError("Private recovery state needs repair before further writes")
        previous_phase = (self.journal or {}).get("phase")
        journal = {**(self.journal or {}), **changes}
        try:
            cancellation = await complete_write(write_private, self.root, JOURNAL_FILE, journal)
        except BootstrapDurabilityError:
            # Replacement already happened. Never overwrite its release boundary from stale memory.
            self.journal = journal
            self.bootstrap_error = self.durability_error = True
            if (self.schema_progress or {}).get("state") == "ready":
                self.schema_progress = None
            self.accepting = False
            logging.getLogger(__name__).error(
                "Database recovery metadata could not be confirmed durable. Runtime admission is closed. Check the application storage and restart before retrying recovery."
            )
            raise
        self.journal = journal
        phase = journal.get("phase")
        if phase != previous_phase:
            _log_migration_phase(phase)
        return cancellation

    async def _record_migration_failure(self, message, **changes):
        """Keep recovery reachable when recording a failure itself encounters a storage error."""
        if self.bootstrap_error:
            return
        try:
            cancellation = await self.record(phase=MigrationPhase.FAILED, error=message, **changes)
            if cancellation:
                raise cancellation
        except BootstrapDurabilityError:
            return
        except OSError:
            # A fresh storage failure replaces older startup advice in the status.
            self.startup_error = None
            self.journal = {
                **self.journal,
                **changes,
                "phase": MigrationPhase.FAILED,
                "error": "Database recovery status could not be saved. Check free space and write permissions on the application data volume, then retry recovery.",
            }

    async def _check_migration_destination(self, body):
        """Check a fresh destination without releasing admission before probe cleanup."""
        self.preflight = None
        if not self.accepting:
            raise ValueError
        target_url = body["url"]
        if target_url is not None and (not isinstance(target_url, str) or not target_url.strip()):
            raise ValueError
        source_url = self.active_url
        evidence = {}

        def probe():
            """Finish alias-probe cleanup before cancellation can release the operation lock."""
            evidence.update(check_destination(self.root, source_url, target_url))

        cancellation = await complete_write(probe)
        if cancellation is not None:
            raise cancellation
        check_id = uuid4().hex
        self.preflight = (check_id, source_url, target_url)
        return {**evidence, "check_id": check_id}

    async def _begin_migration(self, body):
        """Persist explicit checked overwrite consent before closing normal runtime admission."""
        if not self.accepting or body.get("overwrite") is not True:
            raise ValueError
        if self.preflight is None or body.get("check_id") != self.preflight[0]:
            raise ValueError
        _, source_url, target_url = self.preflight
        cancellation = await self.record(
            source_url=source_url,
            target_url=target_url,
            released=False,
            source_upgrade_required=False,
            phase=MigrationPhase.PREPARING,
            error=None,
        )
        self.schema_progress = None
        self.accepting = False
        self.preflight = None
        self.task = asyncio.create_task(self.transfer())
        if cancellation:
            raise cancellation

    async def _retry_migration(self, body):
        """Retry the retained target startup or require fresh overwrite consent for another copy."""
        if self.accepting or not self._recovery_actions(self.journal)["can_retry"]:
            raise ValueError
        if self.journal["released"]:
            cancellation = await self.record(phase=MigrationPhase.RESTARTING, error=None)
            self.task = asyncio.create_task(self.restart())
        else:
            if body.get("overwrite") is not True:
                raise ValueError
            cancellation = await self.record(phase=MigrationPhase.PREPARING, error=None)
            self.task = asyncio.create_task(self.transfer())
        if cancellation:
            raise cancellation

    async def _restore_previous_database(self):
        """Restore only a retained source whose destination has never been released."""
        if not self.status()["can_restore"]:
            raise ValueError
        cancellation = await self.record(phase=MigrationPhase.RESTARTING, error=None)
        self.task = asyncio.create_task(self.restart(restore=True))
        if cancellation:
            raise cancellation

    async def _apply_migration_action(self, operation, body):
        """Apply an admitted maintenance action while the caller owns the operation lock."""
        if operation == "start":
            await self._begin_migration(body)
        elif operation == "retry":
            await self._retry_migration(body)
        elif operation == "restore":
            await self._restore_previous_database()
        else:
            raise ValueError

    def _status_error(self, journal):
        """Prefer a durability failure over the retained phase error."""
        return (
            "Database recovery state could not be durably saved. Check the application data volume, repair its storage error and restart the app to read the retained recovery state."
            if self.durability_error
            else "Private database recovery settings are unreadable. Restore the bootstrap backup before starting the app."
            if self.bootstrap_error
            else journal.get("error")
        )

    def _status_url(self, journal):
        """Describe the released target once selected, otherwise use the current backend."""
        return journal["target_url"] if journal.get("released") else self.active_url

    def _recovery_actions(self, journal):
        """Publish only the recovery operations allowed by the durable release boundary."""
        if self.bootstrap_error or not journal:
            return {"can_restore": False, "can_retry": False}
        released = journal["released"]
        can_recover = journal["phase"] in {MigrationPhase.FAILED, MigrationPhase.INTERRUPTED}
        return {
            "can_restore": not released and can_recover,
            "can_retry": can_recover and not journal.get("source_upgrade_required", False),
        }

    def _connection_status(self, journal):
        """Describe only the known source, destination and current connection."""
        backend, connection = "Unknown", None
        if not self.bootstrap_error:
            url = self._status_url(journal)
            backend, connection = describe(url), connection_description(url)
        return {
            "backend": backend,
            "connection": connection,
            "source": connection_description(journal.get("source_url")) if journal else None,
            "destination": connection_description(journal.get("target_url")) if journal else None,
        }

    def status(self):
        """Project durable phases and truthful progress without credentials or raw exceptions."""
        journal = self.journal or {}
        storage_error = (
            self._status_error(journal) if self.bootstrap_error or self.durability_error else None
        )
        return {
            "phase": MigrationPhase.FAILED
            if self.bootstrap_error or self.durability_error or self.startup_error
            else journal.get("phase", "idle"),
            "released": journal.get("released", False),
            "error": storage_error or self.startup_error or journal.get("error"),
            "running": self.accepting,
            **self._connection_status(journal),
            **({"schema_update": self.schema_progress["state"]} if self.schema_progress else {}),
            **self._recovery_actions(journal),
            **(self.progress or {}),
        }

    def update_schema_progress(self, phase, done, total, conversion=None):
        """Keep the latest fixed conversion status on the gateway's event loop."""
        self.schema_progress = {"state": "running", "phase": phase, "done": done, "total": total}
        if conversion is not None and phase not in {SchemaPhase.SAVING, SchemaPhase.RELEASING}:
            self.schema_progress.update(
                step=conversion.step, steps=conversion.total, conversion=conversion.label
            )
        self.schema_started.set()

    async def _open_runtime_engine(self, url):
        """Wait for the database writer before cancellation can release startup ownership."""
        loop = asyncio.get_running_loop()
        context = SCHEMA_PROGRESS.set(
            lambda phase, done, total: loop.call_soon_threadsafe(
                self.update_schema_progress, phase, done, total, SCHEMA_CONVERSION.get()
            )
        )

        def open_engine():
            """Publish the resulting engine after its schema transaction finishes."""
            self.engine = open_runtime_engine(
                self.root, url, migrate_database=os.environ.get("OEP_MIGRATE_DATABASE") == "1"
            )

        try:
            cancellation = await complete_write(open_engine)
            if cancellation is not None:
                raise cancellation
        finally:
            SCHEMA_PROGRESS.reset(context)
        if self.schema_progress is not None:
            self.update_schema_progress(SchemaPhase.STARTING, None, None)

    async def _build_runtime(self):
        """Construct repositories and read packaged assets before binding the app to the loop."""
        applications = []
        cancellation = await complete_write(
            lambda: applications.append(
                self.factory(
                    self.root,
                    self.token,
                    database_engine=self.engine,
                    **{**self.options, "ingress_peer": "127.0.0.1"},
                )
            )
        )
        if cancellation:
            raise cancellation
        return applications[0]

    async def start_runtime(self, url, application=None):
        """Open only a loopback listener after constructing the selected app. Public admission stays closed."""
        try:
            if application is None:
                await self._open_runtime_engine(url)
                application = await self._build_runtime()
        except BaseException:
            await self.stop_runtime()
            raise
        application[SESSION_REVOCATIONS] = self.session_revocations
        application[BROWSER_SESSION_CHANGES] = self.browser_sessions

        @web.middleware
        async def private_gateway(request, handler):
            """A local socket alone grants no ingress trust. Require the process-private proxy proof."""
            supplied = request.headers.get("X-OEP-Maintenance-Gateway", "")
            if not hmac.compare_digest(
                supplied.encode("utf-8", "replace"), self.gateway_token.encode()
            ):
                raise web.HTTPForbidden()
            return await handler(request)

        application.middlewares.insert(0, private_gateway)
        self.runner = web.AppRunner(application, shutdown_timeout=None)
        try:
            await self.runner.setup()
            site = web.TCPSite(self.runner, "127.0.0.1", 0)
            await site.start()
            self.upstream = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
        except BaseException:
            await self.stop_runtime()
            raise

    async def stop_runtime(self):
        """Close admission, drain handlers, planner and source workers, then dispose their engine."""
        self.accepting = False
        self.upstream = None
        try:
            if self.runner is not None:
                await self.runner.cleanup()
        finally:
            self.runner = None
            if self.engine is not None:
                await asyncio.to_thread(self.engine.dispose)
                self.engine = None

    async def proxy_runtime(self, request):
        """Stream through the private listener with trust and transport headers sanitized."""
        headers = {
            name: value
            for name, value in request.headers.items()
            if name.lower()
            not in HOP_HEADERS | {"host", "x-ingress-path", "content-length", "content-encoding"}
        }
        headers["X-OEP-Maintenance-Gateway"] = self.gateway_token
        headers["X-OEP-Original-Host"] = request.host
        if trusted_prefix := prefix(request):
            headers["X-Ingress-Path"] = trusted_prefix
        try:
            async with self.session.request(
                request.method,
                self.upstream + str(request.rel_url),
                headers=headers,
                data=request.content.iter_any() if request.body_exists else None,
                allow_redirects=False,
            ) as response:
                outgoing = web.StreamResponse(status=response.status)
                for name, value in response.headers.items():
                    if name.lower() not in HOP_HEADERS:
                        outgoing.headers.add(name, value)
                await outgoing.prepare(request)
                async for chunk in response.content.iter_any():
                    await outgoing.write(chunk)
                await outgoing.write_eof()
                return outgoing
        except (ClientError, TimeoutError):
            raise web.HTTPServiceUnavailable(
                text="The app is restarting. Open Data storage for migration status."
            ) from None

    async def boot(self):
        """Resume durable release intent. Leave interrupted, unreleased copies in maintenance."""
        self.session = ClientSession(
            timeout=ClientTimeout(total=PROXY_TIMEOUT_SECONDS), auto_decompress=False
        )
        if self.bootstrap_error:
            return
        if self.journal and self.journal["phase"] not in {
            MigrationPhase.COMPLETED,
            MigrationPhase.RESTORED,
        }:
            await self._record_interrupted_boot()
            return
        try:
            await self._boot_runtime()
        except Exception as error:
            if not await self._record_boot_failure(error):
                raise

    async def _boot_runtime(self):
        """Finish a released transfer and publish runtime readiness in order."""
        if self.journal and self.journal["released"]:
            await self._activate_target()
        await self.start_runtime(self.active_url)
        self._admit_runtime()

    async def _activate_target(self):
        """Update the status snapshot after the active selection was written off-loop."""
        target = self.journal["target_url"]
        cancellation = await complete_write(activate, self.root, target)
        self.active_url = target
        if cancellation:
            raise cancellation

    def _admit_runtime(self):
        """Reopen admission and complete any upgrade page following the runtime."""
        self.accepting = True
        self.startup_error = None
        if self.schema_progress is not None:
            self.schema_progress = {"state": "ready"}

    async def _record_boot_failure(self, error):
        """Keep failed schema updates on their recovery page and other failures on their existing route."""
        self.startup_error = None
        if isinstance(error, UnsupportedSchemaVersion):
            message = _unsupported_schema_message(error)
            logging.getLogger(__name__).error("%s", message)
            self.startup_error = message
            if self.schema_progress is not None:
                self.schema_progress = {"state": "failed"}
            if self.journal is not None:
                await self._record_migration_failure(message)
            return True
        if self.schema_progress is not None:
            phase = self.schema_progress.get("phase")
            self.schema_progress = {"state": "failed"}
            if phase != SchemaPhase.STARTING or self.journal is None:
                logging.getLogger(__name__).error(
                    "Database update stopped (%s). Planning remains paused.\n%s",
                    type(error).__name__,
                    failure_trace(error),
                )
                return True
        if self.journal is None:
            return False
        logging.getLogger(__name__).error(
            "Database runtime boot failed (%s)\n%s",
            type(error).__name__,
            failure_trace(error),
        )
        await self._record_migration_failure(
            "The app could not start. Check database availability and retry startup."
        )
        return True

    async def _record_interrupted_boot(self):
        """Persist the recovery phase before the gateway exposes an interrupted copy."""
        try:
            cancellation = await self.record(
                phase=MigrationPhase.INTERRUPTED,
                error="The app stopped before migration completed. Review recovery options.",
            )
            if cancellation:
                raise cancellation
        except BootstrapDurabilityError:
            return
        except OSError:
            await self._record_migration_failure(
                "Interrupted migration status could not be saved. Check free space and write permissions on the application data volume, then retry recovery."
            )

    async def _record_transfer_phase(self, phase, **changes):
        """Pass cancellation on only after the new recovery phase is durable."""
        cancellation = await self.record(phase=phase, **changes)
        if cancellation:
            raise cancellation

    async def transfer(self):
        """Drain fully, copy and verify off-loop, then persist release before starting any workers."""
        self.startup_error = None
        source = target = None
        application = None
        try:
            await self.stop_runtime()
            source = await asyncio.to_thread(archive_engine, self.root, self.journal["source_url"])
            target = await asyncio.to_thread(archive_engine, self.root, self.journal["target_url"])
            loop = asyncio.get_running_loop()

            reported_phase = self.journal["phase"]

            def progress(phase, done, total):
                """Wait in the copy worker for phase persistence and queue only counters between phases."""
                nonlocal reported_phase
                if phase != reported_phase:
                    asyncio.run_coroutine_threadsafe(self.record(phase=phase), loop).result()
                    reported_phase = phase
                loop.call_soon_threadsafe(self.update_progress, phase, done, total)

            cancellation = await complete_write(
                lambda: migrate_archive(source, target, overwrite_target=True, progress=progress)
            )
            if cancellation:
                raise cancellation
            await self._record_transfer_phase(MigrationPhase.CHECKING)
            self.progress = None
            self.engine = await asyncio.to_thread(
                check_candidate, self.root, self.journal["target_url"]
            )
            application = await self._build_runtime()
            # Release intent precedes workers: a crash must never make old-source rollback appear safe.
            await self._record_transfer_phase(MigrationPhase.RESTARTING, released=True)
            await self._activate_target()
            await self.start_runtime(self.active_url, application)
            await self._record_transfer_phase(MigrationPhase.COMPLETED, error=None)
            self._admit_runtime()
        except SourceArchiveNeedsUpgrade:
            await self._record_migration_failure(
                "Restore the previous database so OEP can upgrade it, then start a new migration.",
                source_upgrade_required=True,
            )
        except UnsupportedSchemaVersion as error:
            await self.stop_runtime()
            self.progress = None
            message = _unsupported_schema_message(error)
            logging.getLogger(__name__).error("%s", message)
            self.startup_error = message
            await self._record_migration_failure(message)
        except Exception as error:
            failed_phase = self.journal["phase"]
            await self.stop_runtime()
            self.progress = None
            trace = failure_trace(error)
            logging.getLogger(__name__).exception(
                "Database maintenance failed (%s)\n%s",
                type(error).__name__,
                trace,
                exc_info=False,
            )
            await self._record_migration_failure(
                f"Migration stopped during {failed_phase}. "
                + (
                    "The new database is selected. Check its connection and retry app startup."
                    if self.journal["released"]
                    else "The destination was not released. Check database connections and permissions, then retry or restore the previous database."
                ),
            )
        finally:
            for engine in (source, target):
                if engine is not None:
                    await asyncio.to_thread(engine.dispose)

    def update_progress(self, phase, done, total):
        """Ignore queued callbacks after verification. Persist only phase changes."""
        if self.bootstrap_error or self.journal["phase"] not in {
            MigrationPhase.PREPARING,
            MigrationPhase.COPYING,
            MigrationPhase.VERIFYING,
        }:
            return
        if self.journal["phase"] != phase:
            return
        self.progress = {
            "done": done,
            "total": total,
            "percent": round(done * 100 / total, 1) if total else None,
        }

    async def restart(self, restore=False):
        """Retry startup after release, or restore the source before release, without copying again."""
        self.startup_error = None
        try:
            await self.stop_runtime()
            if restore:
                await asyncio.to_thread(recover_source, self.root)
                self.journal = await asyncio.to_thread(read_private, self.root, JOURNAL_FILE)
                self.active_url = self.journal["source_url"]
            elif self.journal["released"]:
                await self._activate_target()
            await self.start_runtime(self.active_url)
            cancellation = await self.record(
                phase=MigrationPhase.RESTORED if restore else MigrationPhase.COMPLETED, error=None
            )
            self._admit_runtime()
            if cancellation:
                raise cancellation
        except UnsupportedSchemaVersion as error:
            await self.stop_runtime()
            if self.schema_progress is not None:
                self.schema_progress = {"state": "failed"}
            message = _unsupported_schema_message(error)
            logging.getLogger(__name__).error("%s", message)
            self.startup_error = message
            await self._record_migration_failure(message)
        except Exception as error:
            await self.stop_runtime()
            if self.schema_progress is not None:
                self.schema_progress = {"state": "failed"}
            trace = failure_trace(error)
            logging.getLogger(__name__).exception(
                "Database runtime restart failed (%s)\n%s",
                type(error).__name__,
                trace,
                exc_info=False,
            )
            await self._record_migration_failure(
                "The app could not start. Check the database connection and retry."
            )

    async def drain_runtime(self):
        """Finish admitted transfers and internal handlers without closing active gateway responses."""
        try:
            if self.boot_task is not None:
                await self.boot_task
            if self.task is not None:
                await self.task
        finally:
            await self.stop_runtime()

    async def close(self):
        """Close the proxy session after the public server has drained its gateway handlers."""
        try:
            await self.drain_runtime()
        finally:
            if self.session is not None:
                await self.session.close()


async def _route_during_recovery(request, handler, token, revoked):
    """Serve only the maintenance bootstrap and public pages while the runtime is paused."""
    if request.path == "/setup/session":
        response = web.json_response(
            {
                "ingress": prefix(request) is not None,
                "authenticated": has_session_cookie(request, token, revoked=revoked),
                "build_info": {"status": "unavailable"},
            },
            headers={"Cache-Control": "no-store"},
        )
        renew_session_cookie(response, request, token, revoked=revoked)
        return response
    if request.path in {"/", "/workspace"}:
        embedded = "?embedded=1" if request.query.get("embedded") == "1" else ""
        raise web.HTTPFound((prefix(request) or "") + "/data-storage" + embedded)
    if is_public(request):
        return await handler(request)
    raise web.HTTPServiceUnavailable(text="The app is in storage maintenance. Open Data storage.")


def _register_mcp_listener(app, host, port):
    """Expose only MCP on the separately mapped Supervisor port."""

    async def proxy(request):
        """Forward accepted transport requests without exposing app administration."""
        if not host.accepting:
            raise web.HTTPServiceUnavailable(headers=NO_STORE)
        return await host.proxy_runtime(request)

    async def serve(_app):
        """Own the listener for the lifetime of the maintenance gateway."""
        endpoint = web.Application(client_max_size=INPUT_LIMIT_BYTES)
        endpoint.router.add_route("*", MCP_PATH, proxy)
        runner = web.AppRunner(endpoint)
        await runner.setup()
        try:
            await web.TCPSite(runner, "0.0.0.0", port).start()
            yield
        finally:
            await runner.cleanup()

    app.cleanup_ctx.append(serve)


def create_managed_app(directory, token, *, factory, mcp_port=None, **options):
    """Compose stable maintenance routing around the existing app without another service dependency."""
    if not isinstance(token, str) or len(token) < MIN_API_TOKEN_LENGTH:
        raise ValueError("A local API token of at least 24 characters is required")
    host = MaintenanceHost(directory, token, factory, options)
    revoked = host.session_revocations

    def maintenance_authorized(request):
        """Accept HA ingress, the administration token or a same-origin browser session."""
        if prefix(request):
            return True
        authorization = request.headers.get("Authorization", "").encode("utf-8", "replace")
        if hmac.compare_digest(authorization, f"Bearer {token}".encode()):
            return True
        return has_session_cookie(request, token, revoked=revoked) and same_origin_write(
            request, request.host
        )

    def needs_schema_page(request):
        """Redirect public navigation while leaving the upgrade page and its assets reachable."""
        if request.path == "/data-storage" and (
            host.bootstrap_error or any(host._recovery_actions(host.journal).values())
        ):
            return False
        page_request = request.path != "/schema-upgrade" and not request.path.startswith("/setup/")
        return page_request and is_public(request)

    @web.middleware
    async def gateway(request, handler):
        """Keep maintenance APIs local and sanitize trust headers before loopback forwarding."""
        if request.path in {"/setup/sign-in", "/setup/sign-out"}:
            return await handler(request)
        maintenance_route = request.path.startswith("/v1/storage/migration")
        if maintenance_route:
            if not maintenance_authorized(request):
                raise web.HTTPUnauthorized()
            response = await handler(request)
            renew_session_cookie(response, request, token, revoked=revoked)
            return response
        if request.path == "/schema-upgrade/status":
            return await handler(request)
        if host.accepting:
            return await host.proxy_runtime(request)
        if host.schema_progress and needs_schema_page(request):
            raise web.HTTPFound((prefix(request) or "") + "/schema-upgrade")
        return await _route_during_recovery(request, handler, token, revoked)

    app = web.Application(middlewares=[gateway], client_max_size=MAX_REQUEST_BYTES)
    app[MAINTENANCE] = host
    if options.get("ingress_peer"):
        app[INGRESS_PEER] = options["ingress_peer"]
    empty_configuration = SimpleNamespace(current=None, configuration=None)
    register_assets(app, empty_configuration, empty_configuration, empty_configuration)

    async def status(request):
        """Allow reconnecting browsers to read redacted durable status during runtime downtime."""
        return web.json_response(host.status(), headers={"Cache-Control": "no-store"})

    async def schema_status(_request):
        """Expose only fixed phases and counts while normal database routes are closed."""
        result = host.schema_progress
        if result is None:
            result = {"state": "ready"} if host.accepting else {"state": "running"}
        return web.json_response(result, headers=NO_STORE)

    app.router.add_get("/schema-upgrade/status", schema_status)

    async def perform_action(request):
        """Dispatch a locked migration request and publish its redacted outcome."""
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise TypeError
            operation = request.match_info["action"]
            if operation == "check":
                result = await host._check_migration_destination(body)
                return web.json_response(result, headers={"Cache-Control": "no-store"})
            await host._apply_migration_action(operation, body)
        except DestinationCheckError as error:
            raise web.HTTPBadRequest(
                text=request_error_message(
                    error,
                    logger=logging.getLogger(__name__),
                    operation="Database destination check",
                    safe_messages=(
                        INCOMPATIBLE_DESTINATION,
                        "Source and destination are the same database. Choose a different destination.",
                        "Connection check failed. Check the destination, credentials and database permissions. Source and destination must differ.",
                    ),
                    fallback="Connection check failed. Check the destination, credentials and database permissions. Source and destination must differ.",
                )
            ) from None
        except OSError:
            if host.bootstrap_error:
                await host.stop_runtime()
            raise web.HTTPServiceUnavailable(
                text=host.status()["error"]
                if host.bootstrap_error
                else "Cannot save database maintenance state. Check free space and write permissions on the application data volume."
            ) from None
        except (ValueError, TypeError, KeyError):
            raise web.HTTPBadRequest(
                text="Check the database settings and confirmation. The requested operation is unavailable."
            ) from None
        return web.json_response(host.status(), status=202, headers={"Cache-Control": "no-store"})

    async def action(request):
        """Serialize explicit preflight, overwrite consent and recovery operations."""
        if host.lock.locked():
            raise web.HTTPConflict(text="A maintenance operation is already running")
        async with host.lock:
            if host.bootstrap_error:
                raise web.HTTPServiceUnavailable(text=host.status()["error"])
            if host.task is not None and not host.task.done():
                raise web.HTTPConflict(text="A maintenance operation is already running")
            return await perform_action(request)

    app.router.add_get("/v1/storage/migration", status)
    app.router.add_post("/v1/storage/migration/{action}", action)

    async def sign_in(request):
        """Authenticate the maintenance UI with or without the inner runtime."""
        return await sign_in_response(
            request,
            expected_host=request.host,
            token=token,
            revoked=revoked,
            changes=host.browser_sessions,
        )

    async def sign_out(request):
        """Clear a browser session without depending on the paused runtime."""
        await redirect_after_sign_out(
            request,
            expected_host=request.host,
            token=token,
            revoked=revoked,
            changes=host.browser_sessions,
        )

    app.router.add_post("/setup/sign-in", sign_in)
    app.router.add_post("/setup/sign-out", sign_out)

    async def lifecycle(_app):
        """Keep the gateway serving independently of managed runtime failures."""
        log_application_identity()
        try:
            host.boot_task = asyncio.create_task(host.boot())
            conversion_started = asyncio.create_task(host.schema_started.wait())
            try:
                await asyncio.wait(
                    (host.boot_task, conversion_started), return_when=asyncio.FIRST_COMPLETED
                )
                if host.boot_task.done():
                    await host.boot_task
            finally:
                conversion_started.cancel()
                await asyncio.gather(conversion_started, return_exceptions=True)
            yield
        finally:
            await host.close()

    app.cleanup_ctx.append(lifecycle)
    if mcp_port is not None:
        _register_mcp_listener(app, host, mcp_port)

    async def shutdown(_app):
        """Drain transfers and the inner runtime before the gateway waits for proxied subscriptions."""
        await host.drain_runtime()

    app.on_shutdown.append(shutdown)
    return app
