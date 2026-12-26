"""Preserve the public app entrypoint and explicitly controlled Supervisor ingress startup."""

import sys

import pytest

from open_energy_planner import app, supervisor
from open_energy_planner.runtime import entrypoint


def test_public_help_describes_market_area(monkeypatch, capsys):
    """The public command describes the unchanged market-area argument using the product term."""
    monkeypatch.setattr(sys, "argv", ["open_energy_planner.app", "--help"])
    monkeypatch.setenv("COLUMNS", "60")
    with pytest.raises(SystemExit) as result:
        app.main()
    assert result.value.code == 0
    output = " ".join(capsys.readouterr().out.split())
    assert "Enable price inputs for this market area, e.g. NL" in output


@pytest.mark.parametrize("mode", ["none", "token", "socket"])
def test_public_demo_entrypoint_preserves_startup_and_ingress(monkeypatch, tmp_path, mode):
    """Demo startup preserves the web address and configures a separate MCP listener only under Supervisor."""
    calls = []
    application = object()

    def create(directory, token, **options):
        """Capture startup composition without starting services or writing persistent state."""
        calls.append((directory, token, options))
        return application

    def mapped_port(internal_port):
        """Confirm that Supervisor supplies the host mapping for the separate MCP port."""
        assert internal_port == 8100
        return 61542

    monkeypatch.setattr(entrypoint, "create_managed_app", create)
    monkeypatch.setattr(entrypoint, "mcp_host_port", mapped_port)
    monkeypatch.setattr(entrypoint, "configure_logging", lambda: None)
    monkeypatch.setattr(
        entrypoint.web, "run_app", lambda result, **options: calls.append((result, options))
    )
    monkeypatch.setenv("OEP_API_TOKEN", "explicit-local-test-token")
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)
    monkeypatch.delenv("SUPERVISOR_SOCKET", raising=False)
    if mode == "token":
        monkeypatch.setenv("SUPERVISOR_TOKEN", "local-supervisor-fixture")
    elif mode == "socket":
        monkeypatch.setenv("SUPERVISOR_SOCKET", "/run/supervisor/api/supervisor.sock")
        monkeypatch.setattr(supervisor, "_socket_usable", lambda _: True)
    supervised = mode != "none"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "open_energy_planner.app",
            "--demo",
            "--data",
            str(tmp_path),
            "--host",
            "127.0.0.1",
            "--port",
            "18099",
        ],
    )
    app.main()
    directory, token, options = calls[0]
    assert directory == str(tmp_path)
    assert token == "explicit-local-test-token"
    lookup_host_port = options.pop("mcp_host_port")
    if supervised:
        assert lookup_host_port() == 61542
    else:
        assert lookup_host_port is None
    assert options == {
        "factory": entrypoint.create_app,
        "source": "synthetic",
        "price_factory": None,
        "weather_factory": None,
        "live_weather_factory": None,
        "satellite_factory": None,
        "discovery_options": None,
        "ingress_peer": "172.30.32.2" if supervised else None,
        "mcp_port": 8100 if supervised else None,
    }
    assert calls[1] == (
        application,
        {"host": "127.0.0.1", "port": 18099, "shutdown_timeout": 60, "print": None},
    )


@pytest.mark.parametrize(
    ("explicit", "released", "restored"),
    [(False, False, True), (True, False, True), (False, True, False), (True, True, False)],
    ids=["pending", "explicit", "released", "explicit-takes-precedence"],
)
def test_cli_storage_recovery_keeps_archive_release_boundary(
    monkeypatch, tmp_path, explicit, released, restored
):
    """Restore a pending source before composition and reject explicit rollback after release."""
    from open_energy_planner.storage.adapters.lifecycle.maintenance import (
        JOURNAL_FILE,
        SELECTION_FILE,
        read_private,
        write_private,
    )

    target = "postgresql+psycopg://fixture.invalid/synthetic_archive"
    write_private(tmp_path, SELECTION_FILE, {"url": target})
    write_private(
        tmp_path,
        JOURNAL_FILE,
        {"source_url": None, "target_url": target, "phase": "copying", "released": released},
    )
    observed_selection = []

    def compose(directory, _token, **_options):
        """Capture the real durable selection visible when normal app setup begins."""
        observed_selection.append(read_private(directory, SELECTION_FILE))
        return object()

    argv = ["open_energy_planner.app", "--demo", "--data", str(tmp_path)]
    if explicit:
        argv.append("--recover-storage")
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setenv("OEP_API_TOKEN", "explicit-local-test-token")
    monkeypatch.setenv("OEP_RECOVER_STORAGE", "1")
    monkeypatch.setattr(entrypoint, "configure_logging", lambda: None)
    monkeypatch.setattr(entrypoint, "create_managed_app", compose)
    monkeypatch.setattr(entrypoint.web, "run_app", lambda _result, **_options: None)

    if explicit and released:
        with pytest.raises(ValueError, match="No unreleased migration"):
            app.main()
        assert observed_selection == []
    else:
        app.main()
        assert observed_selection == [{"url": None if restored else target}]

    assert read_private(tmp_path, SELECTION_FILE) == {"url": None if restored else target}
    saved = read_private(tmp_path, JOURNAL_FILE)
    assert saved["released"] is released
    assert saved["phase"] == ("restored" if restored else "copying")
