"""Guard the supported Home Assistant Container compose route."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_ha_container_compose_builds_stamped_release_on_port_8099():
    """Compose builds the verified release app with the data volume and health probe."""
    source = (ROOT / "compose.ha-container.yaml").read_text(encoding="utf-8")
    app = source.split("  app:\n", 1)[1].split("\nvolumes:\n", 1)[0]
    assert "      context: .\n" in app
    assert "      dockerfile: Dockerfile.container\n" in app
    release_tag = (
        "        OEP_RELEASE_TAG: ${OEP_RELEASE_TAG:?"
        "Set OEP_RELEASE_TAG in .env to the installed release tag}\n"
    )
    assert release_tag in app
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
    assert '      - "127.0.0.1:8099:8099"\n' in app
    assert "      - oep-data:/data\n" in app
    assert "    restart: unless-stopped\n" in app
    assert "http://127.0.0.1:8099/v1/planning-readiness" in app
    assert "/data/administration-token" in app
    assert '"Authorization": "Bearer " + token' in app
    assert "\nvolumes:\n  oep-data:\n" in source

    dockerfile = (ROOT / "Dockerfile.container").read_text(encoding="utf-8")
    assert "ARG OEP_RELEASE_TAG\n" in dockerfile
    assert "/releases/download/${OEP_RELEASE_TAG}/ha-app-repository.tar.gz" in dockerfile
    assert "/releases/download/${OEP_RELEASE_TAG}/SHA256SUMS" in dockerfile
    assert "sha256sum --check --ignore-missing SHA256SUMS" in dockerfile
    assert (
        "COPY --from=release /tmp/ha-app-repository/open-energy-planner/src ./src\n" in dockerfile
    )
    assert "\nCOPY src " not in dockerfile
