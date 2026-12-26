"""Guard the supported Home Assistant Container compose route."""

from pathlib import Path
from runpy import run_path
from textwrap import dedent
from unittest.mock import mock_open

import pytest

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


@pytest.mark.parametrize("env_token", [None, "synthetic-env-token"])
def test_compose_healthcheck_sends_the_active_installation_token(tmp_path, monkeypatch, env_token):
    """Run the actual Compose Python readiness probe with both credential sources."""
    compose = (ROOT / "compose.ha-container.yaml").read_text(encoding="utf-8")
    script = compose.split("        - |\n", 1)[1].split("\n      interval:", 1)[0]
    probe = tmp_path / "readiness_probe.py"
    probe.write_text(dedent(script), encoding="utf-8")
    open_token = mock_open(read_data="synthetic-file-token\n")
    requests = []
    monkeypatch.setattr("urllib.request.urlopen", lambda request, timeout: requests.append(request))
    if env_token is None:
        monkeypatch.delenv("OEP_API_TOKEN", raising=False)
    else:
        monkeypatch.setenv("OEP_API_TOKEN", env_token)
    run_path(str(probe), init_globals={"open": open_token})
    [request] = requests
    assert request.get_header("Authorization") == f"Bearer {env_token or 'synthetic-file-token'}"
    assert request.full_url == "http://127.0.0.1:8099/v1/planning-readiness"
    if env_token is None:
        open_token.assert_called_once_with("/data/administration-token", encoding="utf-8")
    else:
        open_token.assert_not_called()
