"""Synthetic readiness or reachable HA-mode setup. Never confuse missing data with a crash."""

import json
import os
from urllib.error import HTTPError
from urllib.request import Request, urlopen

HEALTHCHECK_TIMEOUT_SECONDS = 4


def _report(base, path, headers):
    """Read one authenticated local status endpoint."""
    request = Request(base + path, headers=headers)
    with urlopen(request, timeout=HEALTHCHECK_TIMEOUT_SECONDS) as response:
        return json.load(response)


def _check_maintenance(status):
    """Accept an intentionally paused, reachable maintenance host."""
    if status.get("running") is not False:
        raise SystemExit("Invalid maintenance status")
    if status.get("schema_update") in {"running", "failed"}:
        return
    if status.get("phase") not in {
        "preparing",
        "copying",
        "verifying",
        "checking",
        "restarting",
        "failed",
        "interrupted",
    }:
        raise SystemExit("Invalid maintenance status")


def check(base, token):
    """Require ordinary readiness or a recognized maintenance response."""
    headers = {"Authorization": f"Bearer {token}"}
    try:
        readiness = _report(base, "/v1/readiness", headers)
    except HTTPError as error:
        error.close()
        if error.code != 503:
            raise
        _check_maintenance(_report(base, "/v1/storage/migration", headers))
        return
    if readiness.get("source") == "home_assistant":
        if readiness.get("planning_status") not in (
            "not_ready",
            "calculating",
            "ready",
            "failed",
        ):
            raise SystemExit("Invalid HA-mode status")
    elif readiness.get("plan_available") is not True:
        raise SystemExit("No validated plan yet")


if __name__ == "__main__":
    check("http://127.0.0.1:8099", os.environ["OEP_API_TOKEN"])
