"""Verify the console check with the same shell and jq used on a HAOS host."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "supervisor/check_haos_console.sh"


class HaosConsoleTest(unittest.TestCase):
    """Run the read-only console check against synthetic HA CLI responses."""

    def setUp(self):
        """Provide the platform and app queries without requiring a real VM in CI."""
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        cli = Path(self.directory) / "ha"
        cli.write_text(
            "#!/bin/sh\n"
            'case "$*" in\n'
            '  "os info --raw-json") printf "%s\\n" "$OS_REPLY";;\n'
            '  "core info --raw-json") printf "%s\\n" "$CORE_REPLY";;\n'
            '  "apps list --raw-json") printf "%s\\n" "$APPS_REPLY";;\n'
            "  *) exit 2;;\n"
            "esac\n",
            encoding="utf-8",
        )
        cli.chmod(0o700)

    def test_console_checks_the_haos_release(self):
        """Verify version and availability without exposing extra Supervisor fields."""
        cases = (
            ("18.2", "ok", "2026.12.6", "started", 0),
            ("19.0", "ok", "2026.12.6", "started", 0),
            ("19.0", "error", "2026.12.6", "started", 1),
            ("19.0", "ok", "2026.12.5", "started", 1),
            ("19.0", "ok", "2026.12.6", "stopped", 1),
        )
        for os_version, result, app_version, state, expected_exit in cases:
            with self.subTest(
                os_version=os_version, result=result, version=app_version, state=state
            ):
                execution = self.run_console(os_version, result, app_version, state)
                self.assertEqual(execution.returncode, expected_exit)
                self.assertNotIn("synthetic-secret", execution.stdout + execution.stderr)
                if expected_exit == 0:
                    self.assertEqual(
                        execution.stdout,
                        f"Home Assistant OS {os_version}, Core 2026.12.4, "
                        "Open Energy Planner 2026.12.6 started.\n",
                    )
                else:
                    self.assertEqual(execution.stdout, "")
                    self.assertIn(
                        "Could not verify the expected Open Energy Planner version",
                        execution.stderr,
                    )

    def run_console(self, os_version, result, app_version, state):
        """Return the process result without forwarding raw CLI output."""
        app = {
            "slug": "fixture_open_energy_planner",
            "version": app_version,
            "state": state,
            "unreported_field": "synthetic-secret",
        }
        return subprocess.run(
            ["sh", str(SCRIPT), app["slug"], "2026.12.6"],
            env={
                **os.environ,
                "PATH": self.directory + os.pathsep + os.environ["PATH"],
                "OS_REPLY": json.dumps({"result": "ok", "data": {"version": os_version}}),
                "CORE_REPLY": json.dumps({"result": "ok", "data": {"version": "2026.12.4"}}),
                "APPS_REPLY": json.dumps({"result": result, "data": {"addons": [app]}}),
            },
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
