"""Verify exact scoped solver-capture downloads and isolated native replay."""

import asyncio
import hashlib
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import get_ident

import pytest
from aiohttp.test_utils import TestClient, TestServer

from open_energy_planner.app import create_app
from open_energy_planner.mcp.oauth import CONSENT_PATH, OAuthAccess
from open_energy_planner.mcp.oauth_api import SOLVER_SHARING_PATH
from open_energy_planner.optimization.adapters.process.worker import ProcessSolver
from open_energy_planner.optimization.domain import SolveOptions, SolveResult, Status
from open_energy_planner.runtime.diagnostics import capture_sharing
from open_energy_planner.runtime.diagnostics.solver_replay import (
    CAPTURE_FILE,
    CAPTURE_NEXT,
    LocalSolveCapture,
    read_capture,
)
from open_energy_planner.storage.adapters.lifecycle.files import atomic_json
from open_energy_planner.synthetic import capture
from script.app import download_solver_capture
from script.app.download_solver_capture import MCPClient, _download
from tests.app.planning.test_planning_pipeline import ImmediateSolver
from tests.app.runtime.test_mcp import _ADMIN, _rpc, _settings
from tests.app.runtime.test_mcp_oauth import (
    _ADMIN_INGRESS,
    _INGRESS,
    _bridge,
    _decision,
    _exchange_code,
    _start,
    _tools,
)

_MANIFEST = "get_solver_capture_export"
_CHUNK = "read_solver_capture_chunk"
_PYTHONPATH = str(Path(__file__).resolve().parents[3] / "src")


async def _oauth_grant(client, *, admin=False):
    """Issue a fresh read grant through actual registration, consent and PKCE."""
    client_id, handle = await _start(client)
    code = (await _decision(client, handle, allow=True, admin=admin))["code"][0]
    return client_id, await _exchange_code(client, client_id, code)


async def _oauth_token(client, *, admin=False):
    """Return the active credential from a real OAuth grant."""
    _, grant = await _oauth_grant(client, admin=admin)
    return grant["access_token"]


async def _rotate(client, client_id, grant):
    """Use a real OAuth refresh to exercise the stored authorization lineage."""
    result = await _bridge(
        client,
        "token",
        args={
            "client_id": client_id,
            "grant_type": "refresh_token",
            "refresh_token": grant["refresh_token"],
        },
    )
    assert result["status"] == 200
    return result["body"]["access_token"]


async def _revoke_all(client):
    """Revoke through the real ingress API on the request loop."""
    async with client.delete(CONSENT_PATH, headers=_ADMIN_INGRESS, json={}) as response:
        assert response.status == 200


async def _catalogue(client, token):
    """List the names allowed by the actual paired HTTPS OAuth paths."""
    response = await _tools(client, token)
    assert response["status"] == 200
    return {tool["name"] for tool in response["body"]["result"]["tools"]}


async def _export_call(client, token, tool, **arguments):
    """Read the real paired RPC envelope and verify the full connector response is bounded."""
    message = {
        "jsonrpc": "2.0",
        "id": 5,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    response = await _bridge(
        client, "rpc", method="POST", authorization="Bearer " + token, message=message
    )
    assert response["status"] == 200
    assert len(json.dumps(response).encode()) < 50_000
    body = response["body"]
    return body["error"] if "error" in body else body["result"]["structuredContent"]


async def _sharing(client, enabled):
    """Operate the actual admin-only settings endpoint."""
    async with client.put(
        SOLVER_SHARING_PATH, json={"enabled": enabled}, headers=_ADMIN_INGRESS
    ) as response:
        assert response.status == 200 and await response.json() == {"enabled": enabled}


def _mark_latest_grant_legacy(directory):
    """Represent a retained OAuth grant created by the original admin-only app."""
    path = directory / "mcp-oauth.json"
    state = json.loads(path.read_text(encoding="utf-8"))
    grant = next(reversed(state["grants"].values()))
    grant.pop("authorization")
    state["clients"][grant["client_id"]].pop("last_granted")
    atomic_json(path, state, mode=0o600)


async def _verify_disabled_access(client, owner, capture_id):
    """Reject default-off requests and untrusted or non-administrator setting writes."""
    async with client.get(SOLVER_SHARING_PATH, headers=_ADMIN_INGRESS) as response:
        assert await response.json() == {"enabled": False}
    async with client.put(
        SOLVER_SHARING_PATH, headers=_ADMIN_INGRESS, json={"enabled": "true"}
    ) as response:
        assert response.status == 400
    async with client.put(
        SOLVER_SHARING_PATH, headers=_INGRESS, json={"enabled": True}
    ) as response:
        assert response.status == 403
    spoofed = {key: value for key, value in _ADMIN_INGRESS.items() if key != "X-Ingress-Path"}
    async with client.put(
        SOLVER_SHARING_PATH, headers={**_ADMIN, **spoofed}, json={"enabled": True}
    ) as response:
        assert response.status == 403
    before = await _export_call(client, owner, _MANIFEST, capture_id=capture_id)
    assert before["code"] == -32602


async def _verify_lan_scope(client, capture_id):
    """Keep raw tools unavailable to the manual token."""
    lan = (await _settings(client, "POST"))["token"]
    _, catalogue = await _rpc(client, "tools/list", credential=lan)
    assert _MANIFEST not in {tool["name"] for tool in catalogue["result"]["tools"]}
    _, denied = await _rpc(
        client,
        "tools/call",
        {"name": _MANIFEST, "arguments": {"capture_id": capture_id}},
        credential=lan,
    )
    assert denied["error"]["code"] == -32602


def _cli(module, *arguments, directory):
    """Run the local replay entry point with the checkout code."""
    return subprocess.run(
        [sys.executable, "-m", module, *map(str, arguments)],
        cwd=directory,
        env={**os.environ, "PYTHONPATH": _PYTHONPATH},
        capture_output=True,
        text=True,
        timeout=45,
        check=True,
    )


async def _read_bytes(client, token, manifest):
    """Reconstruct over multiple real tool calls and check the exact SHA-256."""
    assert manifest["chunks"] > 1
    loop = asyncio.get_running_loop()

    class PairedClient:
        """Drive the command-line reconstruction code through the real paired channel."""

        def call(self, name, **arguments):
            """Adapt only the transport while retaining every downloader byte check."""
            result = asyncio.run_coroutine_threadsafe(
                _export_call(client, token, name, **arguments), loop
            )
            return result.result(timeout=30)

    data = await asyncio.to_thread(_download, PairedClient(), manifest, manifest["capture_id"])
    assert len(data) == manifest["size_bytes"]
    assert hashlib.sha256(data).hexdigest() == manifest["sha256"]
    return data


def test_admin_enabled_export_replays_the_same_native_input(tmp_path):
    """Keep existing admin OAuth access and export the exact capture while sharing is on."""

    async def scenario():
        """Check denial, approval, boundary and reassembly via paired HTTP."""
        directory = tmp_path / "private configured data"
        directory.mkdir()
        problem = capture(datetime(2026, 1, 15, 12, tzinfo=UTC)).problem
        (directory / CAPTURE_NEXT).touch()
        result = await ProcessSolver(solve_capture=LocalSolveCapture(directory)).solve(problem)
        assert result.status is Status.OPTIMAL and result.capture_id
        capture_id = result.capture_id
        app = create_app(
            directory,
            _ADMIN["Authorization"].split()[-1],
            solver=ImmediateSolver(),
            ingress_peer="127.0.0.1",
        )
        async with TestClient(TestServer(app)) as client:
            owner = await _oauth_token(client, admin=True)
            other = await _oauth_token(client)
            legacy = await _oauth_token(client, admin=True)
            _mark_latest_grant_legacy(directory)
            await _verify_lan_scope(client, capture_id)
            public = await _tools(client, owner)
            assert _MANIFEST not in {tool["name"] for tool in public["body"]["result"]["tools"]}
            await _verify_disabled_access(client, owner, capture_id)
            await _sharing(client, True)
            denied = await _export_call(client, other, _MANIFEST, capture_id=capture_id)
            assert denied["code"] == -32602
            manifest = await _export_call(client, owner, _MANIFEST, capture_id=capture_id)
            assert manifest["status"] == "available"
            assert manifest["chunk_bytes"] == 12 * 1024
            assert await _export_call(client, legacy, _MANIFEST, capture_id=capture_id) == manifest
            wrong_id = await _export_call(
                client, owner, _CHUNK, capture_id="0" * 32, sha256=manifest["sha256"], index="0"
            )
            assert wrong_id == {"status": "unavailable"}
            wrong_sha = await _export_call(
                client, owner, _CHUNK, capture_id=capture_id, sha256="0" * 64, index="0"
            )
            assert wrong_sha == {"status": "unavailable"}
            invalid_chunk = await _export_call(
                client,
                owner,
                _CHUNK,
                capture_id=capture_id,
                sha256=manifest["sha256"],
                index=str(manifest["chunks"]),
            )
            assert invalid_chunk == {"status": "invalid_chunk"}
            payload = await _read_bytes(client, owner, manifest)
            assert payload == (directory / CAPTURE_FILE).read_bytes()
            local = tmp_path / "downloaded case.json"
            local.write_bytes(payload)
            assert read_capture(local)[0].problem == problem
            replayed = _cli(
                "open_energy_planner.runtime.diagnostics.solver_replay",
                local.name,
                directory=tmp_path,
            )
            assert (
                "Local solver replay completed. Status: optimal."
                in replayed.stdout + replayed.stderr
            )
            await _sharing(client, False)
            disabled = await _export_call(
                client, owner, _CHUNK, capture_id=capture_id, sha256=manifest["sha256"], index="0"
            )
            assert disabled["code"] == -32602
            await _sharing(client, True)
            async with client.delete(CONSENT_PATH, headers=_ADMIN_INGRESS, json={}) as response:
                assert response.status == 200
            assert (await _tools(client, owner))["status"] == 401

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "url",
    [
        "http://home.example.test/api/open_energy_planner/mcp",
        "https://home.example.test/api/open_energy_planner/other",
        "https://user@home.example.test/api/open_energy_planner/mcp",
        "https://home.example.test/api/open_energy_planner/mcp?other=1",
        "https://home.example.test/api/open_energy_planner/mcp#fragment",
    ],
)
def test_downloader_refuses_alternate_or_non_https_destinations(url):
    """Reject destinations that could misdirect the OAuth bearer."""
    with pytest.raises(ValueError):
        MCPClient(url, "synthetic-credential")


def test_downloader_accepts_a_normal_https_mcp_resource():
    """Allow the explicit HTTPS endpoint without initiating a connection."""
    url = "https://home.example.test/api/open_energy_planner/mcp"
    assert MCPClient(url, "synthetic-credential").url == url


def test_replaced_capture_is_never_returned(tmp_path, monkeypatch):
    """Reject atomic capture replacement during a chunk read."""

    def store_capture():
        """Write a different ID as the opt-in recorder atomically replaces the case."""
        (tmp_path / CAPTURE_NEXT).touch()
        return LocalSolveCapture(tmp_path).store(
            (capture().problem, SolveOptions(120), 125),
            SolveResult(Status.NO_CANDIDATE, None, "time_limit", 0, 0, None),
        )

    async def scenario():
        """Ask the actual authorized route for content at and after the boundary."""
        capture_id = store_capture()
        app = create_app(
            tmp_path,
            _ADMIN["Authorization"].split()[-1],
            solver=ImmediateSolver(),
            ingress_peer="127.0.0.1",
        )
        async with TestClient(TestServer(app)) as client:
            owner = await _oauth_token(client, admin=True)
            await _sharing(client, True)
            manifest = await _export_call(client, owner, _MANIFEST, capture_id=capture_id)
            open_capture = capture_sharing.open_regular

            @contextmanager
            def replace_before_return(path):
                """Replace the case after the file closes but before the chunk response."""
                with open_capture(path) as evidence:
                    yield evidence
                replacement = store_capture()
                assert replacement and replacement != capture_id

            monkeypatch.setattr(capture_sharing, "open_regular", replace_before_return)
            arguments = {"capture_id": capture_id, "sha256": manifest["sha256"], "index": "0"}
            racing = await _export_call(client, owner, _CHUNK, **arguments)
            assert racing == {"status": "unavailable"}
            replaced = await _export_call(client, owner, _CHUNK, **arguments)
            assert replaced == {"status": "unavailable"}

    asyncio.run(scenario())


def test_switch_off_during_chunk_discards_the_in_flight_bytes(tmp_path, monkeypatch):
    """Revalidate the live administrator policy after reading and before returning bytes."""

    async def scenario():
        """Disable sharing after opening the file to exercise the final authorization check."""
        (tmp_path / CAPTURE_NEXT).touch()
        capture_id = LocalSolveCapture(tmp_path).store(
            (capture().problem, SolveOptions(120), 125),
            SolveResult(Status.NO_CANDIDATE, None, "time_limit", 0, 0, None),
        )
        app = create_app(
            tmp_path,
            _ADMIN["Authorization"].split()[-1],
            solver=ImmediateSolver(),
            ingress_peer="127.0.0.1",
        )
        async with TestClient(TestServer(app)) as client:
            owner = await _oauth_token(client, admin=True)
            await _sharing(client, True)
            manifest = await _export_call(client, owner, _MANIFEST, capture_id=capture_id)
            read_chunk = capture_sharing._chunk

            def disable_during_read(*arguments):
                """Persist the same policy the administrator switch uses."""
                data = read_chunk(*arguments)
                OAuthAccess(tmp_path).set_solver_sharing(False)
                return data

            monkeypatch.setattr(capture_sharing, "_chunk", disable_during_read)
            result = await _export_call(
                client, owner, _CHUNK, capture_id=capture_id, sha256=manifest["sha256"], index="0"
            )
            assert result == {"status": "disabled"}

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "evidence",
    [None, {"admin": True}, {"admin": True, "at": "unknown"}, {"admin": True, "at": 9999999999}],
)
def test_refresh_does_not_promote_a_grant_with_unverified_admin_evidence(tmp_path, evidence):
    """Keep explicit unknown provenance invalid for export across token refresh."""

    async def scenario():
        """Rotate actual OAuth credentials while retaining the stored authorizer evidence."""
        app = create_app(
            tmp_path,
            _ADMIN["Authorization"].split()[-1],
            solver=ImmediateSolver(),
            ingress_peer="127.0.0.1",
        )
        async with TestClient(TestServer(app)) as client:
            client_id, handle = await _start(client)
            code = (await _decision(client, handle, allow=True))["code"][0]
            token = await _exchange_code(client, client_id, code)
            storage = tmp_path / "mcp-oauth.json"
            state = json.loads(storage.read_text(encoding="utf-8"))
            next(iter(state["grants"].values()))["authorization"] = evidence
            atomic_json(storage, state, mode=0o600)
            await _sharing(client, True)
            refreshed = await _bridge(
                client,
                "token",
                args={
                    "client_id": client_id,
                    "grant_type": "refresh_token",
                    "refresh_token": token["refresh_token"],
                },
            )
            credential = refreshed["body"]["access_token"]
            tools = (await _tools(client, credential))["body"]["result"]["tools"]
            assert "get_solver_capture" in {tool["name"] for tool in tools}
            result = await _export_call(client, credential, _MANIFEST, capture_id="0" * 32)
            assert result["code"] == -32602

    asyncio.run(scenario())


class InterruptedCaptureOutput:
    """Use a real exclusively created file and fail during writing or closing."""

    def __init__(self, file, failure_stage):
        """Remember where to fail while allowing the real file to be closed."""
        self.file = file
        self.failure_stage = failure_stage

    def __enter__(self):
        """Expose the injected file wrapper."""
        return self

    def __exit__(self, *_exception):
        """Flush and close before optionally reporting a close failure."""
        self.file.close()
        if self.failure_stage == "close":
            raise OSError("simulated capture close failure")

    def fileno(self):
        """Provide the real descriptor identity for cleanup."""
        return self.file.fileno()

    def write(self, payload):
        """Leave partial bytes before reporting the configured write failure."""
        if self.failure_stage in {"write", "interrupt"}:
            self.file.write(payload[:4])
            if self.failure_stage == "interrupt":
                raise KeyboardInterrupt
            raise OSError("simulated capture write failure")
        return self.file.write(payload)


@pytest.mark.parametrize(
    ("failure_stage", "error"),
    [
        ("write", SystemExit),
        ("close", SystemExit),
        ("cleanup", SystemExit),
        ("interrupt", KeyboardInterrupt),
    ],
)
def test_cli_retries_after_local_save_failure_without_overwriting(
    tmp_path, monkeypatch, capsys, failure_stage, error
):
    """Retry at the same path after I/O errors and preserve an existing verified file."""
    output = tmp_path / "capture.json"
    payload = b"synthetic replay input"
    url = "https://home.example.test/api/open_energy_planner/mcp"
    monkeypatch.setattr(sys, "argv", ["download_solver_capture", url, "0" * 32, str(output)])
    monkeypatch.setenv("OEP_MCP_ACCESS_TOKEN", "synthetic-access-token")
    monkeypatch.setattr(
        MCPClient,
        "call",
        lambda *_args, **_kwargs: {
            "status": "available",
            "sha256": hashlib.sha256(payload).hexdigest(),
        },
    )
    monkeypatch.setattr(download_solver_capture, "_download", lambda *_args: payload)

    def failing_open(*arguments, **options):
        """Keep exclusive creation real while injecting exactly one local failure."""
        stage = "write" if failure_stage == "cleanup" else failure_stage
        return InterruptedCaptureOutput(open(*arguments, **options), stage)

    def blocked_unlink(path):
        """Simulate a filesystem that denies deletion of the new file."""
        assert path == output
        raise PermissionError("simulated capture cleanup failure")

    with monkeypatch.context() as injection:
        injection.setattr(download_solver_capture, "open", failing_open, raising=False)
        if failure_stage == "cleanup":
            injection.setattr(Path, "unlink", blocked_unlink)
        with pytest.raises(error) as failure:
            download_solver_capture.main()
        if isinstance(failure.value, SystemExit):
            assert failure.value.code == 2
    if failure_stage == "cleanup":
        assert "Could not remove the incomplete output" in capsys.readouterr().err
        assert output.read_bytes() == payload[:4]
        output.unlink()
    else:
        assert not output.exists()
    assert download_solver_capture.main() == 0
    assert output.read_bytes() == payload
    with pytest.raises(SystemExit) as rejected:
        download_solver_capture.main()
    assert rejected.value.code == 2
    assert output.read_bytes() == payload


def test_cli_hides_rejected_https_hostname(tmp_path, monkeypatch, capsys):
    """Keep the raw hostname out of diagnostics when the HTTP client rejects it."""
    hostname = "private invalid-host.example.test"
    url = f"https://{hostname}/api/open_energy_planner/mcp"
    output = tmp_path / "capture.json"
    monkeypatch.setattr(sys, "argv", ["download_solver_capture", url, "0" * 32, str(output)])
    monkeypatch.setenv("OEP_MCP_ACCESS_TOKEN", "synthetic-access-token")
    with pytest.raises(SystemExit) as rejected:
        download_solver_capture.main()
    assert rejected.value.code == 2
    assert capsys.readouterr().err == (
        "Could not download and verify the capture. Check sharing, OAuth and output.\n"
    )
    assert not output.exists()


def test_https_catalogue_reads_one_off_loop_grant_snapshot(tmp_path, monkeypatch):
    """Resolve read and export eligibility together without blocking the request loop."""

    async def scenario():
        """Exercise the catalogue and export manifest from a real administrator grant."""
        (tmp_path / CAPTURE_NEXT).touch()
        capture_id = LocalSolveCapture(tmp_path).store(
            (capture().problem, SolveOptions(120), 125),
            SolveResult(Status.NO_CANDIDATE, None, "time_limit", 0, 0, None),
        )
        app = create_app(
            tmp_path,
            _ADMIN["Authorization"].split()[-1],
            solver=ImmediateSolver(),
            ingress_peer="127.0.0.1",
        )
        async with TestClient(TestServer(app)) as client:
            owner = await _oauth_token(client, admin=True)
            await _sharing(client, True)
            event_loop_thread = get_ident()
            read_threads = []
            original_read = OAuthAccess._read

            def track_read(access):
                """Record the actual persistent store access from the HTTP path."""
                read_threads.append(get_ident())
                return original_read(access)

            monkeypatch.setattr(OAuthAccess, "_read", track_read)
            assert _MANIFEST in await _catalogue(client, owner)
            assert len(read_threads) == 1
            assert read_threads[0] != event_loop_thread
            read_threads.clear()
            manifest = await _export_call(client, owner, _MANIFEST, capture_id=capture_id)
            assert manifest["status"] == "available"
            assert len(read_threads) == 3
            assert event_loop_thread not in read_threads

    asyncio.run(scenario())


def test_revocation_after_worker_finishes_prevents_serializing_chunk(tmp_path, monkeypatch):
    """Revoke the real grant after worker checks and before a chunk resumes on the loop."""

    async def scenario():
        """Verify a successful worker result does not escape after revocation."""
        (tmp_path / CAPTURE_NEXT).touch()
        capture_id = LocalSolveCapture(tmp_path).store(
            (capture().problem, SolveOptions(120), 125),
            SolveResult(Status.NO_CANDIDATE, None, "time_limit", 0, 0, None),
        )
        app = create_app(
            tmp_path,
            _ADMIN["Authorization"].split()[-1],
            solver=ImmediateSolver(),
            ingress_peer="127.0.0.1",
        )
        async with TestClient(TestServer(app)) as client:
            owner = await _oauth_token(client, admin=True)
            await _sharing(client, True)
            manifest = await _export_call(client, owner, _MANIFEST, capture_id=capture_id)
            real_read = capture_sharing.SharedCapture.read
            loop = asyncio.get_running_loop()

            def revoke_after_read(shared, *arguments, **options):
                """Hold the completed chunk until the administrator action finishes."""
                result = real_read(shared, *arguments, **options)
                assert result["status"] == "chunk"
                asyncio.run_coroutine_threadsafe(_revoke_all(client), loop).result(timeout=5)
                return result

            monkeypatch.setattr(capture_sharing.SharedCapture, "read", revoke_after_read)
            result = await _export_call(
                client, owner, _CHUNK, capture_id=capture_id, sha256=manifest["sha256"], index="0"
            )
            assert result == {"status": "disabled"}

    asyncio.run(scenario())


def test_legacy_admin_attestation_is_retained_only_on_the_original_grant_lineage(tmp_path):
    """Attest a compatible historical grant at enablement without a second consent flow."""

    async def scenario():
        """Exercise first enablement, real refresh, disabling and revocation via HTTP."""
        app = create_app(
            tmp_path,
            _ADMIN["Authorization"].split()[-1],
            solver=ImmediateSolver(),
            ingress_peer="127.0.0.1",
        )
        async with TestClient(TestServer(app)) as client:
            client_id, grant = await _oauth_grant(client, admin=True)
            _mark_latest_grant_legacy(tmp_path)
            original = grant["access_token"]
            assert _MANIFEST not in await _catalogue(client, original)
            await _sharing(client, True)
            assert _MANIFEST in await _catalogue(client, original)
            active = await _rotate(client, client_id, grant)
            assert (await _tools(client, original))["status"] == 401
            assert _MANIFEST in await _catalogue(client, active)
            async with client.get(CONSENT_PATH, headers=_ADMIN_INGRESS) as response:
                rows = (await response.json())["clients"]
                assert len(rows) == 1 and rows[0]["authorized_at"] is None
            await _sharing(client, False)
            assert _MANIFEST not in await _catalogue(client, active)
            await _sharing(client, True)
            assert _MANIFEST in await _catalogue(client, active)
            await _revoke_all(client)
            assert (await _tools(client, active))["status"] == 401

    asyncio.run(scenario())


def test_later_missing_and_malformed_legacy_evidence_remain_read_only(tmp_path):
    """Never promote absent or malformed records outside the original compatibility snapshot."""

    async def scenario():
        """Use intact ordinary OAuth service with synthetic corrupted grant metadata."""
        app = create_app(
            tmp_path,
            _ADMIN["Authorization"].split()[-1],
            solver=ImmediateSolver(),
            ingress_peer="127.0.0.1",
        )
        async with TestClient(TestServer(app)) as client:
            malformed = await _oauth_token(client, admin=True)
            _mark_latest_grant_legacy(tmp_path)
            storage = tmp_path / "mcp-oauth.json"
            state = json.loads(storage.read_text(encoding="utf-8"))
            next(iter(state["clients"].values()))["origin"] = "https://different.example.test"
            atomic_json(storage, state, mode=0o600)
            await _sharing(client, True)
            assert _MANIFEST not in await _catalogue(client, malformed)
            client_id, late = await _oauth_grant(client, admin=True)
            _mark_latest_grant_legacy(tmp_path)
            late_token = await _rotate(client, client_id, late)
            await _sharing(client, False)
            await _sharing(client, True)
            assert _MANIFEST not in await _catalogue(client, late_token)
            assert "get_solver_capture" in await _catalogue(client, late_token)

    asyncio.run(scenario())


@pytest.mark.parametrize("mutation", ["revoke", "rotate"])
def test_metadata_dispatch_rejects_an_oauth_snapshot_invalidated_on_the_loop(
    tmp_path, monkeypatch, mutation
):
    """Do not dispatch ordinary MCP reads with a worker result invalidated by an OAuth mutation."""

    async def scenario():
        """Time the real OAuth operation after snapshot capture and before it is returned."""
        app = create_app(
            tmp_path,
            _ADMIN["Authorization"].split()[-1],
            solver=ImmediateSolver(),
            ingress_peer="127.0.0.1",
        )
        async with TestClient(TestServer(app)) as client:
            client_id, grant = await _oauth_grant(client, admin=True)
            real_snapshot = OAuthAccess.rpc_authorization
            loop = asyncio.get_running_loop()

            def invalidate_after_read(access, *arguments):
                """Hold the stale result until the competing OAuth operation finishes."""
                snapshot = real_snapshot(access, *arguments)
                operation = (
                    _revoke_all(client)
                    if mutation == "revoke"
                    else _rotate(client, client_id, grant)
                )
                asyncio.run_coroutine_threadsafe(operation, loop).result(timeout=5)
                return snapshot

            monkeypatch.setattr(OAuthAccess, "rpc_authorization", invalidate_after_read)
            result = await _tools(client, grant["access_token"])
            assert result["status"] == 401

    asyncio.run(scenario())
