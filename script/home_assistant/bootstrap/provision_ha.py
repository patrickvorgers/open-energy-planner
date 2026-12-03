"""Provision only the isolated Compose HA, using HA APIs rather than its database."""

import asyncio
import json
import logging
import os
import secrets
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout

CLIENT_ID = "http://localhost:8123/"
TOKEN = os.environ.get("OEP_API_TOKEN", "local-test-only-0123456789abcdef")
_LOGGER = logging.getLogger(__name__)


def _is_supervised_status(state):
    """Recognize the status projection of the native Supervisor-managed entry."""
    return state["entity_id"].endswith("open_energy_planner_status") and (
        state.get("attributes", {}).get("connection_type") == "supervisor"
    )


def _supervised_entry_ready(platform, existing, states):
    """Require one loaded platform, one EMS entry, and its ready local projection."""
    if len(platform) != 1 or platform[0].get("state") != "loaded":
        return False
    if len(existing) != 1:
        return False
    return any(
        _is_supervised_status(state) and not state["attributes"].get("connection_issue")
        for state in states
    )


async def wait_for_automatic(request, *, attempts=90, delay=1):
    """Await loaded Hassio setup and one real Supervisor-managed OEP projection, including retained entries."""
    for _ in range(attempts):
        entries = await request("GET", "/api/config/config_entries/entry")
        existing = [item for item in entries if item["domain"] == "open_energy_planner"]
        if len(existing) > 1:
            raise RuntimeError("Duplicate development EMS entries")
        platform = [item for item in entries if item["domain"] == "hassio"]
        states = await request("GET", "/api/states")
        if _supervised_entry_ready(platform, existing, states):
            return
        await asyncio.sleep(delay)
    raise RuntimeError("Automatic Supervisor connection did not become ready")


def _developer_state(path):
    """Read retained local credentials or create them with owner-only permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        return json.loads(path.read_text())
    state = {"username": "developer", "password": secrets.token_urlsafe(24)}
    path.write_text(json.dumps(state, indent=2) + "\n")
    path.chmod(0o600)
    return state


async def _wait_for_onboarding(session, url):
    """Allow HA to finish starting and distinguish completed from pending onboarding."""
    for _ in range(120):
        try:
            async with session.get(url + "/api/onboarding") as response:
                if response.status in (200, 404):
                    return await response.json() if response.status == 200 else []
        except (ClientError, TimeoutError) as error:
            _LOGGER.debug("Isolated HA onboarding is still unavailable (%s)", type(error).__name__)
        await asyncio.sleep(1)
    raise RuntimeError("Development HA did not start within two minutes")


async def _authorization_code(request, state, steps):
    """Create the local user or resume an interrupted setup by signing in."""
    pending = {step["step"] for step in steps if not step["done"]}
    if "user" in pending:
        result = await request(
            "POST",
            "/api/onboarding/users",
            json={
                "client_id": CLIENT_ID,
                "name": "Developer",
                "language": "en",
                "username": state["username"],
                "password": state["password"],
            },
        )
        return result["auth_code"]
    # Recover if user creation succeeded before setup was interrupted.
    flow = await request(
        "POST",
        "/auth/login_flow",
        json={
            "client_id": CLIENT_ID,
            "handler": ["homeassistant", None],
            "redirect_uri": CLIENT_ID,
        },
    )
    result = await request(
        "POST",
        "/auth/login_flow/" + flow["flow_id"],
        json={
            "client_id": CLIENT_ID,
            "username": state["username"],
            "password": state["password"],
        },
    )
    return result["result"]


async def _login(request, state, steps, path):
    """Exchange the retained refresh token or save the token from first login."""
    if "refresh_token" in state:
        return await request(
            "POST",
            "/auth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": state["refresh_token"],
                "client_id": CLIENT_ID,
            },
        )
    code = await _authorization_code(request, state, steps)
    tokens = await request(
        "POST",
        "/auth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": CLIENT_ID,
        },
    )
    state["refresh_token"] = tokens["refresh_token"]
    path.write_text(json.dumps(state, indent=2) + "\n")
    return tokens


async def _connect_integration(request):
    """Connect the development entry and return whether Supervisor manages it."""
    entries = await request("GET", "/api/config/config_entries/entry")
    existing = [item for item in entries if item["domain"] == "open_energy_planner"]
    automatic = os.environ.get("OEP_DEV_AUTOMATIC") == "true"
    if automatic:
        await wait_for_automatic(request)
    elif not existing:
        flow = await request(
            "POST",
            "/api/config/config_entries/flow",
            json={
                "handler": "open_energy_planner",
                "show_advanced_options": False,
            },
        )
        result = await request(
            "POST",
            "/api/config/config_entries/flow/" + flow["flow_id"],
            json={"url": "http://app:8099", "token": TOKEN},
        )
        if result["type"] != "create_entry" and not (
            result["type"] == "abort" and result.get("reason") == "already_configured"
        ):
            raise RuntimeError("Development integration could not be configured")
    elif len(existing) != 1:
        raise RuntimeError("Duplicate development EMS entries")
    return automatic


async def _wait_for_commands(request, *, automatic):
    """Return whether commands are active, allowing connection alone in setup-only mode."""
    for _ in range(60):
        states = await request("GET", "/api/states")
        connected = _connected_statuses(states, automatic)
        active = [
            status_record for status_record in connected if status_record["state"] == "active"
        ]
        if connected and os.environ.get("OEP_DEV_EXPECT_ACTIVE") == "false":
            return False
        if active:
            return True
        await asyncio.sleep(1)
    raise RuntimeError("Development virtual commands did not become active")


def _connected_statuses(states, automatic):
    """Retain the expected EMS status projection for the selected connection mode."""
    if automatic:
        return [state for state in states if _is_supervised_status(state)]
    return [state for state in states if state["entity_id"].endswith("open_energy_planner_status")]


async def _complete_onboarding(request, steps):
    """Finish only genuinely pending onboarding after acquiring the session token."""
    for step in steps:
        if step["done"] or step["step"] == "user":
            continue
        body = {"client_id": CLIENT_ID, "redirect_uri": CLIENT_ID}
        await request("POST", "/api/onboarding/" + step["step"], json=body)


async def provision(*, examples_journal=None, example_request=None):
    """Provision/recover only the isolated Compose HA using APIs and reusable local credentials."""
    if examples_journal is not None and example_request is None:
        raise ValueError("Example automations require the current product API session")
    url = os.environ["OEP_DEV_HA_URL"].rstrip("/")
    if urlsplit(url).hostname not in {"homeassistant", "homeassistant-test"}:
        raise ValueError("Provisioning is restricted to the isolated Compose HA services")
    path = Path(os.environ.get("OEP_DEV_STATE", ".local/developer.json"))
    state = _developer_state(path)

    async with ClientSession(timeout=ClientTimeout(total=15)) as session:

        async def request(method, endpoint, **kwargs):
            """Send an isolated-HA API request and require a successful JSON response."""
            async with session.request(method, url + endpoint, **kwargs) as response:
                response.raise_for_status()
                return await response.json()

        steps = await _wait_for_onboarding(session, url)
        tokens = await _login(request, state, steps, path)
        session.headers["Authorization"] = "Bearer " + tokens["access_token"]
        await _complete_onboarding(request, steps)

        if os.environ.get("OEP_DEV_ONBOARD_ONLY") == "true":
            print("Isolated development HA onboarding complete. Existing credentials retained.")
            return

        automatic = await _connect_integration(request)
        if await _wait_for_commands(request, automatic=automatic):
            print("Development HA ready: one EMS integration, active virtual commands.")
            print(f"Local browser login: developer. Password is in {path} (ignored by Git).")
            return

        if examples_journal is not None:
            from script.home_assistant.bootstrap.provision_ha_examples import (
                provision as provision_examples,
            )

            await provision_examples(
                session, url, request, examples_journal, app_request=example_request
            )
        print(f"Test HA connected. Complete app setup. Login credentials: {path}")


if __name__ == "__main__":
    asyncio.run(provision())
