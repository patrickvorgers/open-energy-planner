"""Guard the supported Home Assistant Container compose route."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_ha_container_compose_starts_live_app_with_persistent_data_volume():
    """Compose builds the live app on port 8099 with the data volume and health probe."""
    source = (ROOT / "compose.ha-container.yaml").read_text(encoding="utf-8")
    assert source.startswith("# Home Assistant Container (Docker) route for Open Energy Planner.\n")
    app = source.split("  app:\n", 1)[1].split("\nvolumes:\n", 1)[0]
    assert "      context: .\n" in app
    assert "      dockerfile: Dockerfile.app\n" in app
    command = [
        "      - python\n",
        "      - -m\n",
        "      - open_energy_planner.app\n",
        "      - --live\n",
        "      - --host\n",
        "      - 0.0.0.0\n",
        "      - --port\n",
        '      - "8099"\n',
        "      - --data\n",
        "      - /data\n",
        "      - --market-area\n",
        "      - ${OEP_MARKET_AREA:-NL}\n",
    ]
    assert "".join(command) in app
    assert '      - "8099:8099"\n' in app
    assert "      - oep-data:/data\n" in app
    assert "    restart: unless-stopped\n" in app
    assert "http://127.0.0.1:8099/setup/session" in app
    assert "\nvolumes:\n  oep-data:\n" in source
