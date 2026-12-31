"""Verify that disposable acceptance reloads the store through the ordinary HA CLI."""

import json
import subprocess

import pytest

from script.supervisor import provision_supervisor

RELOAD = ("ha", "store", "reload", "--raw-json")
STORE = ("ha", "store", "apps", "--raw-json")
NEW_VERSION = "0.0.0.dev1"
TCP_TIMEOUT = (
    'Error: Post "http://supervisor/store/reload": read tcp local->supervisor: i/o timeout'
)
UNIX_TIMEOUT = (
    'Error: Post "http://localhost/store/reload": read unix @->/run/supervisor.sock: i/o timeout'
)
LEGACY_TIMEOUT = (
    'Error: Post "http://supervisor/store/reload": context deadline exceeded '
    "(Client.Timeout exceeded while awaiting headers)"
)


def _reply(data):
    """Encode the CLI's successful Supervisor API response."""
    return json.dumps({"result": "ok", "data": data})


def test_store_reload_uses_one_cli_call(monkeypatch):
    """A normal reply needs no follow-up request or CLI container lookup."""
    calls = []

    def run(*arguments):
        """Return one successful JSON reply to the reload."""
        calls.append(arguments)
        return _reply({})

    monkeypatch.setattr(provision_supervisor, "run", run)
    assert provision_supervisor.ha("store", "reload", expected_store_version=NEW_VERSION) == {}
    assert calls == [RELOAD]


@pytest.mark.parametrize("published_version", [NEW_VERSION, "0.0.0.dev0"])
@pytest.mark.parametrize("diagnostic", [TCP_TIMEOUT, UNIX_TIMEOUT, LEGACY_TIMEOUT])
def test_store_reload_waits_only_for_the_exact_version_after_read_timeout(
    monkeypatch, published_version, diagnostic
):
    """Poll the existing CLI until the expected app version appears or the budget expires."""
    calls = []
    elapsed = 0

    def advance(seconds):
        """Advance the existing readiness deadline deterministically."""
        nonlocal elapsed
        elapsed += seconds

    def run(*arguments, timeout=None):
        """Model a completed POST write with no response and delayed store visibility."""
        calls.append(arguments)
        if arguments == RELOAD:
            advance(30)
            raise subprocess.CalledProcessError(1, arguments, stderr=diagnostic)
        assert arguments == STORE
        assert timeout == 180 - elapsed
        version = published_version if elapsed >= 34 else "0.0.0.dev0"
        return _reply(
            {
                "addons": [
                    {"slug": "other_app", "version_latest": NEW_VERSION},
                    {"slug": provision_supervisor.APP_SLUG, "version_latest": version},
                ]
            }
        )

    monkeypatch.setattr(provision_supervisor, "run", run)
    monkeypatch.setattr(provision_supervisor, "monotonic", lambda: elapsed)
    monkeypatch.setattr(provision_supervisor, "sleep", advance)
    if published_version == NEW_VERSION:
        assert provision_supervisor.ha("store", "reload", expected_store_version=NEW_VERSION) == {}
        assert elapsed == 34
    else:
        with pytest.raises(RuntimeError, match="expected local app version"):
            provision_supervisor.ha("store", "reload", expected_store_version=NEW_VERSION)
        assert elapsed == 180
    assert calls[0] == RELOAD
    assert set(calls[1:]) == {STORE}


@pytest.mark.parametrize("reply_at", [179, 180, 181])
def test_store_query_uses_original_deadline_and_rejects_late_evidence(monkeypatch, reply_at):
    """Require the exact version before the deadline even if a subprocess returns late."""
    elapsed = 0

    def run(*arguments, timeout=None):
        """Return the expected version on either side of the original deadline."""
        nonlocal elapsed
        if arguments == RELOAD:
            elapsed = 30
            raise subprocess.CalledProcessError(1, arguments, stderr=LEGACY_TIMEOUT)
        assert arguments == STORE
        assert timeout == 150
        elapsed = reply_at
        return _reply(
            {"addons": [{"slug": provision_supervisor.APP_SLUG, "version_latest": NEW_VERSION}]}
        )

    monkeypatch.setattr(provision_supervisor, "run", run)
    monkeypatch.setattr(provision_supervisor, "monotonic", lambda: elapsed)
    if reply_at < 180:
        assert provision_supervisor.ha("store", "reload", expected_store_version=NEW_VERSION) == {}
    else:
        with pytest.raises(RuntimeError, match="expected local app version"):
            provision_supervisor.ha("store", "reload", expected_store_version=NEW_VERSION)


@pytest.mark.parametrize(
    ("failure", "expected_version"),
    [
        (TCP_TIMEOUT, None),
        ("Error: request refused", NEW_VERSION),
        (
            'Error: Post "http://supervisor/store/reload": dial tcp address: i/o timeout',
            NEW_VERSION,
        ),
    ],
)
def test_failed_store_reload_does_not_poll_or_repeat(monkeypatch, failure, expected_version):
    """Propagate an ordinary failure or a timeout without version evidence."""
    calls = []

    def run(*arguments):
        """Fail the reload before any follow-up is possible."""
        calls.append(arguments)
        raise subprocess.CalledProcessError(1, arguments, stderr=failure)

    monkeypatch.setattr(provision_supervisor, "run", run)
    with pytest.raises(RuntimeError, match="Supervisor command failed"):
        provision_supervisor.ha("store", "reload", expected_store_version=expected_version)
    assert calls == [RELOAD]
