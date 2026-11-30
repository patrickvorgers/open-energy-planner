"""Run the complete isolated container suite locally or on GitHub Actions."""

import argparse
import importlib
import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic
from uuid import uuid4

root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(root))
scope = importlib.import_module("script.ci.ci_scope")
check_images = importlib.import_module("script.ci.check_images").check_images
completion = importlib.import_module("script.ci.check_suite_completion")
browser_execution = importlib.import_module("script.ci.check_browser")
browser_suites = importlib.import_module("script.ci.browser_suites")
parallel = importlib.import_module("script.ci.parallel_checks")

EARLY_CHECK_WORKERS = 2
DATABASE_CHECK_WORKERS = 1
completed_suites = set()
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument(
    "--stage",
    choices=("all", "preflight", "tests"),
    default="all",
    help="Run both stages locally or separate image loading and execution in Actions.",
)
parser.add_argument(
    "--documentation-only",
    action="store_true",
    help="Run focused documentation gates. CI validates eligibility separately.",
)
parser.add_argument(
    "--prebuilt",
    action="store_true",
    help="Use images built by Actions Bake. Require its isolated COMPOSE_PROJECT_NAME.",
)
parser.add_argument(
    "--profile",
    default="full",
    help="Run suites selected by the trusted base policy. Defaults to full.",
)
parser.add_argument(
    "--lane", choices=parallel.LANES, help="Execute only this hosted machine assignment."
)
parser.add_argument("--browser-machine", type=int, choices=range(browser_suites.BROWSER_MACHINES))
arguments = parser.parse_args()
if arguments.lane and (arguments.stage != "tests" or not arguments.prebuilt):
    parser.error("--lane requires --prebuilt --stage tests")
if arguments.lane == "browser" and arguments.browser_machine is None:
    parser.error("The browser lane requires --browser-machine")
if arguments.browser_machine is not None and arguments.lane != "browser":
    parser.error("--browser-machine requires the browser lane")
if arguments.documentation_only and arguments.profile != "full":
    parser.error("Choose --documentation-only or --profile")
profile = "documentation" if arguments.documentation_only else arguments.profile
documentation_only = profile == "documentation"
suites = scope.selected_suites(profile)
if arguments.lane:
    assignments = parallel.lane_suites(profile)
    if arguments.lane not in assignments:
        parser.error("Unselected CI lane")
    suites = assignments[arguments.lane]
focused = profile.startswith("selected:") or scope.matrix_profile(profile) == "ci"
database_suites = suites & set(scope.FUNCTIONAL_DATABASE_SUITES)
ha_selected = "ha" in suites or any(suite.startswith("ha-") for suite in suites)
app_selected = bool(suites & {"ha", "ha-controls", "ha-solver", "provisioning"})
database_selected = bool(database_suites or "performance-queries" in suites)
phase_times = []
pipeline_started = monotonic()
lane_name = (
    f"browser-{arguments.browser_machine}" if arguments.lane == "browser" else arguments.lane
)
timing_report = Path(
    "results/ci/phase-times-preflight.json"
    if arguments.stage == "preflight"
    else f"results/ci/phase-times-{lane_name}.json"
    if arguments.lane
    else "results/ci/phase-times.json"
)
project = f"oep-check-{uuid4().hex[:12]}"
if arguments.prebuilt:
    project = os.environ.get("COMPOSE_PROJECT_NAME", "")
    if not re.fullmatch(r"oep-check-[0-9]+-[0-9]+", project):
        parser.error("--prebuilt requires COMPOSE_PROJECT_NAME=oep-check-<run id>-<attempt>")
os.chdir(root)
Path("results/ci").mkdir(parents=True, exist_ok=True)
if arguments.stage != "preflight":
    completion.REPORT.unlink(missing_ok=True)
    for reports in completion.junit_reports(profile).values():
        for report in reports:
            report.unlink(missing_ok=True)
compose = ["docker", "compose", "-p", project, "-f", "compose.yaml"]


def run(*args, suite=None):
    """Run a checked Compose operation against this CI invocation's uniquely named project."""
    started = monotonic()
    succeeded = False
    try:
        subprocess.run([*compose, *args], check=True)
        succeeded = True
        if suite is not None:
            completed_suites.add(suite)
    finally:
        elapsed = monotonic() - started
        phase_times.append(
            {
                "command": list(args),
                "suite": suite,
                "start_seconds": started - pipeline_started,
                "duration_seconds": elapsed,
                "success": succeeded,
            }
        )
        print(f"CI timing: {' '.join(args)}: {elapsed:.2f}s", flush=True)


def run_browser():
    """Record one browser phase only after the isolated workers and their exact execution union pass."""
    started = monotonic()
    succeeded = False
    try:
        browser_execution.run_workers(compose, machine=arguments.browser_machine)
        completed_suites.add("browser")
        succeeded = True
    finally:
        phase_times.append(
            {
                "command": ["browser-workers"],
                "suite": "browser",
                "start_seconds": started - pipeline_started,
                "duration_seconds": monotonic() - started,
                "success": succeeded,
            }
        )


def run_unit_suites():
    """Keep the existing native smoke and unit groups serial within their independent container budget."""
    if "unit-app" in suites or suites & scope.APP_UNIT_SUITES:
        run("run", "--rm", "native", "script/app/smoke_app.py")
        run("run", "--rm", "native", "script/app/debug_scenario.py")
    for suite in sorted(suites):
        if suite.startswith("unit-"):
            run("run", "--rm", "native", "-m", "script.ci.pytest_suites", suite, suite=suite)


def run_database_suites():
    """Run selected functional groups sequentially on the same disposable backend services."""
    for suite in sorted(database_suites):
        if suite == "databases":
            run("run", "--rm", "db-tests", suite=suite)
        else:
            run("run", "--rm", "db-tests", "-m", "script.ci.pytest_suites", suite, suite=suite)
    if "performance-queries" in suites:
        run(
            "run",
            "--rm",
            "db-tests",
            "-m",
            "script.ci.pytest_suites",
            "performance-queries",
            suite="performance-queries",
        )


def run_ha_contracts():
    """Run early peer contracts before starting disposable app and database services."""
    if "ha-contracts" in suites or "ha" in suites:
        run(
            "run",
            "--no-deps",
            "--rm",
            "ha-tests",
            "-m",
            "script.ci.pytest_suites",
            "ha-contracts",
            suite="ha-contracts",
        )


def run_ha_suites():
    """Execute assigned HA groups once against this machine's disposable app and peer."""
    if app_selected:
        run("up", "--no-build", "--detach", "--wait", "app")
    if "ha" in suites:
        run(
            "run",
            "--rm",
            "ha-tests",
            "-m",
            "script.ci.check_ha",
            "--ignore=tests/custom_component/integration/contracts",
            suite="ha",
        )
        run("run", "--rm", "provision-tests", suite="provisioning")
    for suite in sorted(suites):
        if suite.startswith("ha-") and suite != "ha-contracts" and "ha" not in suites:
            run(
                "run",
                "--no-deps",
                "--rm",
                "ha-tests",
                "-m",
                "script.ci.pytest_suites",
                suite,
                suite=suite,
            )
    if "provisioning" in suites and "ha" not in suites:
        run("run", "--rm", "provision-tests", suite="provisioning")


try:
    targets = ["native"]
    if app_selected:
        targets.append("app")
    if ha_selected:
        targets.append("ha-tests")
    if "ha" in suites or "provisioning" in suites:
        targets.append("provision-tests")
    if "browser" in suites:
        targets.append("ui-tests")
    if database_selected:
        targets.append("db-tests")
    if arguments.lane:
        if "native" not in parallel.lane_images(profile, arguments.lane):
            targets.remove("native")
        if arguments.lane == "supervisor":
            targets = []
    if arguments.prebuilt and targets:
        subprocess.run(
            ["docker", "image", "inspect", *[f"{project}-{target}" for target in targets]],
            check=True,
            stdout=subprocess.DEVNULL,
        )
    elif not arguments.prebuilt:
        run("--profile", "test", "build", *targets)
    if arguments.stage != "tests":
        check_images(compose, project, profile, suites)
    if arguments.stage == "preflight":
        pass
    elif arguments.lane and not documentation_only:
        if arguments.lane == "browser":
            run_browser()
        elif arguments.lane in parallel.DATABASE_CONTRACT_LANES:
            backend = parallel.DATABASE_CONTRACT_LANES[arguments.lane]
            service = parallel.DATABASE_SERVICES[backend]
            if service:
                run("up", "--detach", "--wait", service)
            for suite in sorted(database_suites):
                run(
                    "run",
                    "--rm",
                    "db-tests",
                    "-m",
                    "script.ci.pytest_suites",
                    "database-contracts",
                    "-p",
                    "tests.database.support.contract_shard",
                    "--contract-backend",
                    backend,
                    f"--junitxml=results/ci/{suite}.xml",
                    suite=suite,
                )
        elif arguments.lane in {"databases", "performance-queries"}:
            run("up", "--detach", "--wait", "postgres-test", "mariadb-test", "mysql-test")
            if arguments.lane == "databases":
                for suite in sorted(database_suites):
                    run(
                        "run",
                        "--rm",
                        "db-tests",
                        "-m",
                        "script.ci.pytest_suites",
                        "database-migrations",
                        f"--junitxml=results/ci/{suite}.xml",
                        suite=suite,
                    )
            else:
                run_database_suites()
        elif arguments.lane == "native":
            if focused:
                run("run", "--rm", "native", "script/ci/check_native.py", "--ci-only", suite="ci")
                run_unit_suites()
            else:
                native_arguments = (
                    ("script/ci/check_native.py", "--without-database-contracts")
                    if scope.selected_suites(profile) & set(scope.FUNCTIONAL_DATABASE_SUITES)
                    else ()
                )
                run("run", "--rm", "native", *native_arguments, suite="native")
        elif arguments.lane == "ha":
            run_ha_contracts()
            run_ha_suites()
    elif documentation_only:
        run(
            "run",
            "--rm",
            "native",
            "script/ci/check_native.py",
            "--documentation-only",
            suite="documentation",
        )
    elif focused:
        run("run", "--rm", "native", "script/ci/check_native.py", "--ci-only", suite="ci")
        if "browser" in suites:
            with ThreadPoolExecutor(max_workers=EARLY_CHECK_WORKERS) as early:
                native_checks = early.submit(run_unit_suites)
                browser_checks = early.submit(run_browser)
                native_checks.result()
                browser_checks.result()
        else:
            run_unit_suites()
        run_ha_contracts()
        if database_selected:
            run("up", "--detach", "--wait", "postgres-test", "mariadb-test", "mysql-test")
        with ThreadPoolExecutor(max_workers=DATABASE_CHECK_WORKERS) as background:
            database_checks = background.submit(run_database_suites) if database_selected else None
            run_ha_suites()
            if database_checks is not None:
                database_checks.result()
    else:
        # Browser containers keep bounded local concurrency before DB or HA services start.
        with ThreadPoolExecutor(max_workers=EARLY_CHECK_WORKERS) as early:
            native_arguments = (
                ("script/ci/check_native.py", "--without-database-contracts")
                if database_suites
                else ()
            )
            native_checks = early.submit(
                run, "run", "--rm", "native", *native_arguments, suite="native"
            )
            browser_checks = early.submit(run_browser) if "browser" in suites else None
            native_checks.result()
            if browser_checks is not None:
                browser_checks.result()
        if "ha" in suites:
            run(
                "run",
                "--no-deps",
                "--rm",
                "ha-tests",
                "-m",
                "script.ci.pytest_suites",
                "ha-contracts",
                suite="ha-contracts",
            )
        if database_selected:
            run("up", "--detach", "--wait", "postgres-test", "mariadb-test", "mysql-test")
        # Database contracts and HA/browser fixtures use separate stores and report files.
        with ThreadPoolExecutor(max_workers=DATABASE_CHECK_WORKERS) as background:
            database_checks = background.submit(run_database_suites) if database_selected else None
            if "ha" in suites:
                run("up", "--no-build", "--detach", "--wait", "app")
                run(
                    "run",
                    "--rm",
                    "ha-tests",
                    "-m",
                    "script.ci.check_ha",
                    "--ignore=tests/custom_component/integration/contracts",
                    suite="ha",
                )
                run("run", "--rm", "provision-tests", suite="provisioning")
            if database_checks is not None:
                database_checks.result()
finally:
    try:
        timing_report.write_text(
            json.dumps(
                {
                    "profile": profile,
                    "stage": arguments.stage,
                    "phases": phase_times,
                    "elapsed_seconds": monotonic() - pipeline_started,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    finally:
        try:
            subprocess.run([*compose, "logs", "--no-color"], check=False)
        finally:
            subprocess.run(
                [*compose, "--profile", "test", "down", "--volumes", "--remove-orphans"],
                check=False,
            )

if "supervisor" in suites and arguments.stage != "preflight":
    started = monotonic()
    try:
        subprocess.run(
            [sys.executable, "-m", "script.supervisor.check_supervisor"], cwd=root, check=True
        )
        completed_suites.add("supervisor")
    finally:
        phase_times.append(
            {
                "suite": "supervisor",
                "start_seconds": started - pipeline_started,
                "duration_seconds": monotonic() - started,
                "success": "supervisor" in completed_suites,
            }
        )
        timing_report.write_text(
            json.dumps(
                {
                    "profile": profile,
                    "phases": phase_times,
                    "elapsed_seconds": monotonic() - pipeline_started,
                },
                indent=2,
            ),
            encoding="utf-8",
        )

if arguments.stage != "preflight":
    if arguments.lane:
        parallel.write_lane_completion(
            profile, arguments.lane, completed_suites, browser_machine=arguments.browser_machine
        )
    else:
        completion.write_completion(profile, completed_suites)
