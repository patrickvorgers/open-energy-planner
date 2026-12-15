"""Exercise the administrator capture routes without exposing real solver data."""

import asyncio
import hashlib
import json
import os
from datetime import UTC, datetime

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from open_energy_planner.frontend.solver_capture import register
from open_energy_planner.ingress import INGRESS_PEER, administrator
from open_energy_planner.optimization.domain import SolveOptions, SolveResult, Status
from open_energy_planner.runtime.diagnostics import capture_sharing
from open_energy_planner.runtime.diagnostics.solver_replay import CAPTURE_FILE, LocalSolveCapture
from open_energy_planner.runtime.settings_reads import mark_command_free
from open_energy_planner.synthetic import capture

_PATH = "/v1/solver-capture"
_INGRESS = {"X-Ingress-Path": "/api/hassio_ingress/test"}
_ADMIN = {**_INGRESS, "X-Remote-User-Id": "f" * 32, "X-Remote-User-Groups": "system-admin"}


def test_only_verified_ingress_admin_can_access_or_download_capture(tmp_path):
    """Require the trusted peer and an admin group for status, scheduling and bytes."""

    async def verify():
        """Exercise rejected requests with and without forged identity headers."""
        for trusted_peer in ("127.0.0.2", "127.0.0.1"):
            app = web.Application()
            app[INGRESS_PEER] = trusted_peer
            register(
                app,
                LocalSolveCapture(tmp_path),
                administrator=administrator,
                mark_command_free=mark_command_free,
            )
            async with TestClient(TestServer(app)) as client:
                headers = _ADMIN if trusted_peer == "127.0.0.2" else _INGRESS
                assert (await client.get(_PATH, headers=headers)).status == 403
                assert (
                    await client.put(_PATH, json={"mode": "next"}, headers=headers)
                ).status == 403
                assert (
                    await client.post(
                        f"{_PATH}/download", json={"capture_id": "a" * 32}, headers=headers
                    )
                ).status == 403
                assert not list(tmp_path.iterdir())

    asyncio.run(verify())


def test_capture_schedules_once_and_downloads_only_the_reviewed_file(tmp_path, monkeypatch):
    """Preserve old bytes when cancelling and reject stale identities after replacement."""
    store = LocalSolveCapture(tmp_path)
    problem = capture(datetime(2026, 12, 14, 8, tzinfo=UTC)).problem
    inputs = (problem, SolveOptions(120), 125)
    failed = SolveResult(Status.NO_CANDIDATE, None, "native_time_limit", 0, 120, None)
    file_manifest = capture_sharing._file_manifest
    decoded = []

    def observe_decode(stream, size):
        decoded.append(size)
        return file_manifest(stream, size)

    monkeypatch.setattr(capture_sharing, "_file_manifest", observe_decode)

    async def verify():
        """Exercise state transitions and compare the download with the exact on-disk bytes."""
        app = web.Application()
        app[INGRESS_PEER] = "127.0.0.1"
        register(app, store, administrator=administrator, mark_command_free=mark_command_free)
        async with TestClient(TestServer(app), headers=_ADMIN) as client:
            response = await client.put(_PATH, data={"mode": "failure"})
            assert response.status == 400
            assert (await client.put(_PATH, json={"mode": "all"})).status == 400
            response = await client.put(_PATH, json={"mode": "failure"})
            assert (await response.json())["pending"] == "failure"
            assert (await client.put(_PATH, json={"mode": "next"})).status == 409

            identity = store.store(inputs, failed)
            assert identity
            path = tmp_path / CAPTURE_FILE
            last_second = int(datetime(2026, 12, 14, 23, 59, 59, tzinfo=UTC).timestamp())
            saved_at_ns = last_second * 1_000_000_000 + 999_999_900
            os.utime(path, ns=(saved_at_ns, saved_at_ns))
            response = await client.get(_PATH)
            state = await response.json()
            assert state["pending"] is None and state["capture_id"] == identity
            assert set(state) == {"pending", "status", "capture_id", "sha256", "recorded_at"}
            assert state["recorded_at"] == "2026-12-14T23:59:59.999999+00:00"
            download = {"capture_id": identity, "sha256": state["sha256"]}
            assert (
                state["sha256"]
                == hashlib.sha256((tmp_path / CAPTURE_FILE).read_bytes()).hexdigest()
            )
            assert response.headers["Cache-Control"] == "no-store"

            assert (await client.put(_PATH, json={"mode": "next"})).status == 200
            assert (await client.put(_PATH, json={"mode": "cancel"})).status == 200
            assert len(decoded) == 1
            assert (
                await client.post(f"{_PATH}/download", json={"capture_id": identity})
            ).status == 400
            response = await client.post(f"{_PATH}/download", json=download)
            assert response.status == 200
            assert (
                response.headers["Content-Disposition"]
                == 'attachment; filename="solver-capture-2026-12-14_23-59-59Z.json"'
            )
            assert response.headers["Cache-Control"] == "no-store"
            original = path.read_bytes()
            assert await response.read() == original
            assert len(decoded) == 1
            await _assert_changed_capture_requires_review(client, path, download, decoded)

            assert (await client.put(_PATH, json={"mode": "next"})).status == 200
            assert store.store(inputs, failed) != identity
            assert (await client.post(f"{_PATH}/download", json=download)).status == 404

    asyncio.run(verify())


async def _assert_changed_capture_requires_review(client, path, download, decoded):
    """Reject mutated bytes with a stale checksum, even if the capture ID still matches."""
    identity = download["capture_id"]
    record = json.loads(path.read_bytes())
    record["primary_reason"] = "worker_timeout"
    path.write_text(json.dumps(record), encoding="utf-8")
    assert (await client.post(f"{_PATH}/download", json=download)).status == 404
    changed = await (await client.get(_PATH)).json()
    assert changed["capture_id"] == identity and changed["sha256"] != download["sha256"]
    assert len(decoded) == 2

    del record["primary"]
    invalid = json.dumps(record).encode()
    path.write_bytes(invalid)
    unavailable = await (await client.get(_PATH)).json()
    assert unavailable["status"] == "unavailable"
    assert unavailable["capture_id"] is None and unavailable["sha256"] is None
    invalid_download = {"capture_id": identity, "sha256": hashlib.sha256(invalid).hexdigest()}
    assert (await client.post(f"{_PATH}/download", json=invalid_download)).status == 404
    assert len(decoded) == 3
