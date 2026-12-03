"""Initialize interactive simulator examples once without replaying user intent on warm starts."""

import asyncio
import json
import os
import tempfile
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import isclose, isfinite
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from aiohttp import ClientResponseError, ClientSession, ClientTimeout

ROOT = Path(__file__).resolve().parents[2]
PROFILE_FILE = ROOT / "test_environment/oep_test_fixture/appliance_profiles.json"
QUARTER_MINUTES = 15
REQUEST_TIMEOUT_SECONDS = 15
EXAMPLE_HISTORY_DAYS = 28
FIXTURE_READY_ATTEMPTS = 60
FIXTURE_POLL_SECONDS = 2
LEARNING_SAMPLE_MINUTES = 5
SECONDS_PER_DAY = 86400
SECONDS_PER_HOUR = 3600
WATTS_PER_KW = 1000
LEARNING_SAMPLES_PER_DAY = SECONDS_PER_DAY // (LEARNING_SAMPLE_MINUTES * 60)


class ExampleJournal:
    """Retain bootstrap receipts outside product settings so removed examples stay removed."""

    def __init__(self, path):
        """Restore a private provisioning journal, refusing ambiguous or linked state."""
        self.path = Path(path)
        if any(parent.is_symlink() for parent in (self.path, *self.path.parents)):
            raise ValueError("Example journal cannot use symlinks")
        self.state = (
            json.loads(self.path.read_text())
            if self.path.exists()
            else {"version": 1, "completed": [], "appliances": {}}
        )
        self._validate_state()

    def _validate_state(self):
        """Keep the original receipt version and field shapes at the journal boundary."""
        required_fields = {"version", "completed", "appliances"}
        if not required_fields <= self.state.keys() <= required_fields | {"ev_configuration"}:
            raise ValueError("Unreadable example provisioning state")
        if self.state["version"] != 1 or not self._receipts_are_valid():
            raise ValueError("Unreadable example provisioning state")

    def _receipts_are_valid(self):
        """Check the persisted collection types before the bootstrap mutates receipts."""
        return isinstance(self.state["completed"], list) and isinstance(
            self.state["appliances"], dict
        )

    def save(self):
        """Atomically replace only this technical receipt after each successful boundary."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=self.path.parent, delete=False) as output:
            temporary = Path(output.name)
            json.dump(self.state, output)
        try:
            temporary.chmod(0o600)
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)

    def complete(self, *keys):
        """Atomically record related ownership/completion receipts or deliberately preserved defaults."""
        missing = [key for key in keys if key not in self.state["completed"]]
        if missing:
            self.state["completed"].extend(missing)
            self.save()

    def discard(self, key):
        """Withdraw an attempted write receipt when the product explicitly rejects that write."""
        if key in self.state["completed"]:
            self.state["completed"].remove(key)
            self.save()


def identity(name):
    """Keep lab UUIDs stable across failed provisioning and fixture restarts."""
    return str(uuid5(NAMESPACE_URL, "open-energy-planner:development:" + name))


def zonneplan_contract(timezone, now=None):
    """Use the documented 2026 example, starting inside available simulated export history."""
    now = now or datetime.now(UTC)
    start = (
        now.astimezone(ZoneInfo(timezone)).date() - timedelta(days=EXAMPLE_HISTORY_DAYS)
    ).isoformat()
    return {
        "contract_id": "interactive-test-only",
        "market_area": "NL",
        "currency": "EUR",
        "periods": [
            {
                "effective_from": start,
                "effective_until": None,
                "contract_start": start,
                "import_formula": "(market + 0.09161) * 1.21 + 0.02",
                "export_formula": "market + 0.02",
            }
        ],
        "bonuses": [
            {
                "effective_from": start,
                "rate_formula": "0.10 * (market + 0.02)",
                "price_condition": {
                    "expression": "market + 0.02",
                    "operator": "greater_than",
                    "threshold": "0",
                },
                "cap_kwh": 7500,
                "timezone": timezone,
                "reset_month": 1,
                "reset_day": 1,
                "window": "daylight",
                "start_time": None,
                "end_time": None,
            }
        ],
    }


def unchanged_original_contract(document):
    """Recognize only the former exact, unmodified default, never a user's contract."""
    periods = document.get("periods", [])
    identity = {"contract_id": "interactive-test-only", "market_area": "NL", "currency": "EUR"}
    if any(document.get(field) != value for field, value in identity.items()):
        return False
    if document.get("bonuses") or len(periods) != 1:
        return False
    return _original_contract_period(periods[0])


def _original_contract_period(period):
    """Compare the original formula values and retain the legacy missing start allowance."""
    fields = {
        "effective_from": "2026-01-01T00:00:00+00:00",
        "effective_until": None,
        "import_formula": "(market + 0.10) * 1.21",
        "export_formula": "market - 0.02",
    }
    return not period.get("contract_start") and all(
        period.get(field) == value for field, value in fields.items()
    )


BOOTSTRAP_POWER_TOLERANCE_W = 0.000001


def original_cycle_profile(profile, powers):
    """Recognize the old single synthetic bootstrap sample despite harmless integration rounding."""
    if not isinstance(profile, dict):
        return False
    if type(profile.get("samples")) is not int or profile["samples"] != 1:
        return False
    return profile.get("evidence") == "synthetic" and _original_cycle_powers(
        profile.get("power_w"), powers
    )


def _original_cycle_powers(actual, powers):
    """Accept only a complete finite sample matching the original power vector."""
    if not isinstance(actual, (list, tuple)) or len(actual) != len(powers):
        return False
    return all(
        _same_bootstrap_power(value, expected)
        for value, expected in zip(actual, powers, strict=True)
    )


def _same_bootstrap_power(value, expected):
    """Keep the old sample's rounding allowance without accepting booleans or infinities."""
    return (
        type(value) in (int, float)
        and isfinite(value)
        and isclose(value, expected, rel_tol=0, abs_tol=BOOTSTRAP_POWER_TOLERANCE_W)
    )


def learning_example(entity, powers, now, *, cycles=2):
    """Generate labelled five-minute evidence for the real detector, including quiet brackets.

    These inputs are explicitly simulated, not claims about previously captured
    Recorder states. No learned profile or accepted cycle boundary is injected.
    """
    end = now.replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(days=cycles)
    total, rows = 50.0, []
    for index in range(cycles * LEARNING_SAMPLES_PER_DAY):
        at = start + timedelta(minutes=LEARNING_SAMPLE_MINUTES * index)
        phase = ((at - start).total_seconds() % SECONDS_PER_DAY - SECONDS_PER_HOUR) // (
            QUARTER_MINUTES * 60
        )
        power = powers[int(phase)] if 0 <= phase < len(powers) else 0
        total += power * LEARNING_SAMPLE_MINUTES / 60 / WATTS_PER_KW
        rows.append({"at": at.isoformat(), "power_w": power, "kwh": total})
    return {
        "entity_id": entity,
        "power_entity": entity.removesuffix("_energy") + "_power",
        "rows": rows,
        "synthetic": True,
    }


def ev_configuration(options=None):
    """Configure two explicitly identified cars and shared points, initially retaining disconnection."""
    power_bindings = (
        {option["entity_id"]: option.get("power_entity") for option in options}
        if options is not None
        else None
    )
    vehicles, points = [], []
    for suffix, capacity, maximum, departure in (
        ("a", 60, 11000, "07:00"),
        ("b", 40, 7400, "08:00"),
    ):
        vehicles.append(
            {
                "id": identity("car-" + suffix),
                "soc_entity": f"sensor.oep_test_car_{suffix}_soc",
                "capacity_kwh": capacity,
                "maximum_w": maximum,
                "target_soc": 80,
                "departure_time": departure,
            }
        )
        points.append(
            {
                "id": identity("wallbox-" + suffix),
                "energy_entity": f"sensor.oep_test_wallbox_{suffix}_energy",
                "power_entity": (
                    power_bindings.get(f"sensor.oep_test_wallbox_{suffix}_energy")
                    if power_bindings is not None
                    else f"sensor.oep_test_wallbox_{suffix}_power"
                ),
                "connected_entity": f"binary_sensor.oep_test_wallbox_{suffix}_connected",
                "minimum_w": 1380,
                "maximum_w": maximum,
                "control": "variable",
                "vehicle_ids": [identity("car-a"), identity("car-b")],
            }
        )
    return {"vehicles": vehicles, "points": points}


def boiler_configuration():
    """Match the declared 200-litre simulator and its independent morning/evening hot-water draw."""
    draw = [0.0] * 24
    draw[7], draw[19] = 1.4, 1.8
    return {
        "stores": [
            {
                "id": identity("boiler"),
                "energy_entity": "sensor.oep_test_boiler_energy",
                "temperature_entity": "sensor.oep_test_boiler_temperature",
                "power_entity": "sensor.oep_test_boiler_power",
                "volume_litres": 200,
                "minimum_c": 45,
                "maximum_c": 65,
                "ambient_c": 20,
                "loss_w_per_c": 1,
                "heater_w": 2000,
                "draw_profile_kwh": draw,
                "enabled": True,
            }
        ]
    }


def unchanged_ev_configuration(document, intended, options):
    """Recover only the intended simulator bindings/settings, ignoring computed telemetry and names."""
    if intended is None or intended != ev_configuration(options):
        return False
    if any(not _unchanged_ev_rows(document[section], rows) for section, rows in intended.items()):
        return False
    return all(
        not row.get("departure_override") and not row.get("soc_timestamp_attribute")
        for row in document["vehicles"]
    )


def _unchanged_ev_rows(saved, intended):
    """Compare only saved configuration fields, keeping the original row identity rule."""
    if len(saved) != len(intended):
        return False
    for expected in intended:
        actual = next((row for row in saved if row["id"] == expected["id"]), {})
        if any(actual.get(field) != value for field, value in expected.items()):
            return False
    return True


def _source_choices_completed(status):
    """Recognize only an explicit completed, successful source-choice result."""
    return status.get("pending") is False and status.get("failed") is False


async def ensure_source_choices(request, scope, required):
    """Wait for complete scoped fixture choices without replacing active Energy metadata.

    Reuse an in-flight request or usable result. A fresh request is needed after
    candidate expiry, including when profile provisioning delayed the save.
    Failed or incomplete results never authorize configuration writes.
    """
    path = "/v1/ha/source-choices/" + scope
    status = await request("GET", path)

    def missing_sources(status):
        """Check only fixed simulator identities in the product's complete choice result."""
        metadata = (status.get("catalogue") or {}).get("entities", [])
        return required - {source["entity_id"] for source in metadata}

    if _source_choices_completed(status) and not missing_sources(status):
        return
    if status.get("pending") is not True:
        await request("POST", path, {})
    for attempt in range(FIXTURE_READY_ATTEMPTS):
        status = await request("GET", path)
        if status.get("failed") is True:
            raise ValueError(
                "Development example source choices failed or timed out. "
                "Check the HA connection and fixture sources, then retry provisioning"
            )
        if _source_choices_completed(status):
            if missing_sources(status):
                raise ValueError("Development example source choices lack required fixture sensors")
            return
        if attempt < FIXTURE_READY_ATTEMPTS - 1:
            await asyncio.sleep(FIXTURE_POLL_SECONDS)
    raise ValueError("Development example source choices did not complete. Check the HA connection")


async def _wait_for_fixture(request, required):
    """Read both fixture projections per attempt and return the complete consumer catalogue."""
    for attempt in range(FIXTURE_READY_ATTEMPTS):
        consumers = await request("GET", "/v1/consumers")
        await request("GET", "/v1/setup")
        missing = required - {option["entity_id"] for option in consumers["options"]}
        if not missing:
            return consumers
        if attempt < FIXTURE_READY_ATTEMPTS - 1:
            # A fresh foundation catalogue can predate asynchronously registered device fixtures.
            await request("GET", "/v1/setup?refresh=1")
            await asyncio.sleep(FIXTURE_POLL_SECONDS)
    raise ValueError(
        "Development examples require the complete simulated Energy fixture. Missing: "
        + ", ".join(sorted(missing))
    )


@dataclass(frozen=True)
class _ApplianceExample:
    """Bind the example profile to the currently selected source and its expected power meter."""

    name: str
    profile: dict
    source_selected: bool
    now: datetime

    @property
    def entity(self):
        """Use the canonical synthetic energy entity for this profile."""
        return f"sensor.oep_test_{self.name}_energy"

    def learning_evidence(self):
        """Generate the original synthetic detector input for the selected appliance."""
        return learning_example(
            self.entity, self.profile["power_w"], self.now, cycles=1 if self.name == "dryer" else 2
        )


def _appliances_for_selection(profiles, consumers, now):
    """Record the Energy selection and power mapping before either profile pass."""
    selected = {row["entity_id"] for row in consumers["selected"]}
    bindings = {row["entity_id"]: row.get("power_entity") for row in consumers["options"]}
    examples = []
    for name, profile in profiles.items():
        entity = f"sensor.oep_test_{name}_energy"
        has_binding = entity in selected and bindings.get(entity) == f"sensor.oep_test_{name}_power"
        examples.append(_ApplianceExample(name, profile, has_binding, now))
    return examples


def _example_device(document, entity):
    """Locate the original appliance row without replacing duplicate ordering."""
    return next((row for row in document["devices"] if row["entity_id"] == entity), None)


def _can_seed_appliance(journal, example, existing):
    """Leave user-owned or differently wired devices untouched."""
    if "owns:consumers" not in journal.state["completed"] or not example.source_selected:
        return False
    return not existing or example.entity in journal.state["appliances"]


def _eligible_for_initial_learning(existing):
    """Train a new or explicitly unused device without changing current work."""
    return existing is None or (
        existing.get("shiftable") and not existing.get("task") and not existing.get("profile")
    )


def _retain_learning_evidence(journal, example):
    """Persist first-run ownership before the initial appliance may be created."""
    if example.entity not in journal.state["appliances"]:
        journal.state["appliances"][example.entity] = example.learning_evidence()
        journal.save()


async def _record_dryer_default(request, example, revision):
    """Retain the explicit 180-minute dryer example and its version precondition."""
    await request(
        "POST",
        "/v1/appliances/manual_profile",
        {
            "entity_id": example.entity,
            "duration_minutes": 180,
            "energy_kwh": 1.4,
            "expected_version": revision,
        },
    )


async def _learn_new_appliance(request, journal, example):
    """Submit only the original synthetic detector inputs for a new owned example."""
    if example.name == "dryer":
        current = await request("GET", "/v1/appliances")
        await _record_dryer_default(request, example, current["revision"])
    evidence = journal.state["appliances"][example.entity]
    if "rows" not in evidence:
        evidence = example.learning_evidence()
    await request("POST", "/v1/appliances/history", evidence)


async def _seed_appliances(request, journal, examples):
    """Create and train only the simulator devices this journal owns."""
    for example in examples:
        key = "appliance:" + example.name
        if key in journal.state["completed"]:
            continue
        document = await request("GET", "/v1/appliances")
        existing = _example_device(document, example.entity)
        if _can_seed_appliance(journal, example, existing):
            _retain_learning_evidence(journal, example)
            if existing is None:
                await request(
                    "POST",
                    "/v1/appliances/device",
                    {"entity_id": example.entity, "shiftable": True},
                )
            if _eligible_for_initial_learning(existing):
                await _learn_new_appliance(request, journal, example)
        journal.complete(key)


def _can_upgrade_appliance(journal, example, existing):
    """Require both ownership and an unchanged, inactive bootstrap profile."""
    if "owns:consumers" not in journal.state["completed"] or not example.source_selected:
        return False
    if not existing or not existing.get("shiftable") or existing.get("task"):
        return False
    return original_cycle_profile(existing.get("profile"), example.profile["power_w"]) and not (
        existing.get("manual_profile")
    )


async def _upgrade_appliances(request, journal, examples):
    """Upgrade only the exact former bootstrap profiles for owned devices."""
    for example in examples:
        key = "automatic-learning-v1:" + example.name
        if key in journal.state["completed"]:
            continue
        document = await request("GET", "/v1/appliances")
        existing = _example_device(document, example.entity)
        if _can_upgrade_appliance(journal, example, existing):
            if example.name == "dryer":
                await _record_dryer_default(request, example, document["revision"])
            await request("POST", "/v1/appliances/history", example.learning_evidence())
        journal.complete(key)


async def _configure_consumers(journal, initialize, consumers, selected):
    """Recover consumer ownership only when a previous write matches the intended selection."""
    completed = journal.state["completed"]
    if "consumers" not in completed:
        # Empty state after an ambiguous write may be an intentional user removal.
        if not consumers["selected"] and "attempted:consumers" not in completed:
            consumers = await initialize(
                "consumers",
                "PUT",
                "/v1/consumers",
                {"selected": selected, "expected_version": consumers["version"]},
            )
        elif "attempted:consumers" in completed and sorted(
            consumers["selected"], key=lambda row: row["entity_id"]
        ) == sorted(selected, key=lambda row: row["entity_id"]):
            journal.complete("owns:consumers", "consumers")
        journal.complete("consumers")
    return consumers


async def _configure_ev(request, journal, initialize, fixture):
    """Install the EV example or verify ownership after an ambiguous prior write."""
    completed = journal.state["completed"]
    if "ev" not in completed:
        document = await request("GET", "/v1/ev")
        if not document["vehicles"] and not document["points"] and "attempted:ev" not in completed:
            await ensure_source_choices(request, "ev", fixture.choice_sources["ev"])
            journal.state["ev_configuration"] = fixture.ev
            journal.save()
            await initialize(
                "ev",
                "POST",
                "/v1/ev/configuration",
                {
                    "configuration": fixture.ev,
                    "expected_version": document["configuration_version"],
                },
            )
        elif "attempted:ev" in completed and unchanged_ev_configuration(
            document, journal.state.get("ev_configuration"), fixture.options
        ):
            journal.complete("owns:ev", "ev")
        journal.complete("ev")


async def _configure_thermal(request, journal, initialize, source_choices):
    """Install the thermal example or verify the previous attempt against current state."""
    completed = journal.state["completed"]
    if "thermal" not in completed:
        document = await request("GET", "/v1/thermal")
        if not document["configuration"]["stores"] and "attempted:thermal" not in completed:
            await ensure_source_choices(request, "thermal", source_choices)
            await initialize(
                "thermal",
                "POST",
                "/v1/thermal/configuration",
                {
                    "configuration": boiler_configuration(),
                    "expected_version": document["configuration_version"],
                },
            )
        elif (
            "attempted:thermal" in completed and document["configuration"] == boiler_configuration()
        ):
            journal.complete("owns:thermal", "thermal")
        journal.complete("thermal")


async def _configure_bonus(request, journal, now):
    """Upgrade the export bonus only for an unchanged original example contract."""
    completed = journal.state["completed"]
    if "bonus" not in completed:
        contract = await request("GET", "/v1/contracts")
        if unchanged_original_contract(contract):
            setup = await request("GET", "/v1/setup")
            candidate = zonneplan_contract(setup["catalogue"]["data"]["timezone"], now)
            await request(
                "PUT", "/v1/contracts", {**candidate, "expected_version": contract["version"]}
            )
        journal.complete("bonus")


@dataclass(frozen=True)
class _ExampleSourceChoices:
    """Keep example source identities with the catalogue that resolved their bindings."""

    options: list[dict]
    ev: dict
    choice_sources: dict[str, set[str]]


def _required_sources(configuration):
    """Collect all simulator entities named by a device configuration."""
    return {
        entity_id
        for configurations in configuration.values()
        for device in configurations
        for field, entity_id in device.items()
        if field.endswith("_entity")
    }


def _example_source_choices(options):
    """Resolve and retain the expected EV and thermal sources before configuring either."""
    ev = ev_configuration(options)
    return _ExampleSourceChoices(
        options,
        ev,
        {"ev": _required_sources(ev), "thermal": _required_sources(boiler_configuration())},
    )


def _development_consumers(profiles):
    """Describe the configured example consumer cohort in stable fixture order."""
    return [
        {"entity_id": "sensor.oep_test_heat_pump_energy", "weather_sensitive": True},
        *(
            {"entity_id": f"sensor.oep_test_{name}_energy", "weather_sensitive": False}
            for name in profiles
        ),
    ]


def _completed_examples(completed, profiles):
    """Check all product receipts before opening any write-capable session work."""
    return {
        "consumers",
        "ev",
        "thermal",
        "bonus",
        *("appliance:" + name for name in profiles),
        *("automatic-learning-v1:" + name for name in profiles),
    } <= set(completed)


async def _preflight_source_choices(request, completed, fixture):
    """Wait for scoped choices before any selected device can become owned."""
    for scope, sections in (("ev", ("vehicles", "points")), ("thermal", ("stores",))):
        if scope in completed or "attempted:" + scope in completed:
            continue
        document = await request("GET", "/v1/" + scope)
        configuration = document if scope == "ev" else document["configuration"]
        if not any(configuration[section] for section in sections):
            await ensure_source_choices(request, scope, fixture.choice_sources[scope])


async def configure(request, journal, now=None):
    """Use normal product APIs to fill only unowned simulator examples and retain all existing work."""
    now = now or datetime.now(UTC)
    completed = journal.state["completed"]

    async def initialize(section, method, path, body):
        """Separate attempted writes from confirmed ownership, preserving version-conflict winners."""
        journal.complete("attempted:" + section)
        try:
            result = await request(method, path, body)
        except ClientResponseError as error:
            if 400 <= error.status < 500:
                journal.discard("attempted:" + section)
            raise
        journal.complete("owns:" + section, section)
        return result

    profiles = json.loads(PROFILE_FILE.read_text())
    if _completed_examples(completed, profiles):
        return
    setup = await request("GET", "/v1/setup")
    if any(setup.get(key) is None for key in ("installation", "solar", "demand")):
        print("Device examples deferred. Complete the preserved partial installation first.")
        return
    selected = _development_consumers(profiles)
    required = {row["entity_id"] for row in selected} | {
        "sensor.oep_test_wallbox_a_energy",
        "sensor.oep_test_wallbox_b_energy",
        "sensor.oep_test_boiler_energy",
    }
    consumers = await _wait_for_fixture(request, required)
    fixture = _example_source_choices(consumers["options"])
    await _preflight_source_choices(request, completed, fixture)
    consumers = await _configure_consumers(journal, initialize, consumers, selected)
    appliances = _appliances_for_selection(profiles, consumers, now)
    await _seed_appliances(request, journal, appliances)
    await _upgrade_appliances(request, journal, appliances)
    await _configure_ev(request, journal, initialize, fixture)
    await _configure_thermal(request, journal, initialize, fixture.choice_sources["thermal"])
    await _configure_bonus(request, journal, now)


@asynccontextmanager
async def product_requests(*, app_url, token):
    """Keep a bounded private product API session available across dependent bootstrap steps."""
    async with ClientSession(
        headers={"Authorization": "Bearer " + token},
        timeout=ClientTimeout(total=REQUEST_TIMEOUT_SECONDS),
    ) as session:

        async def request(method, path, body=None):
            """Require successful bounded product responses without logging authentication data."""
            async with session.request(
                method, app_url + path, **({"json": body} if body is not None else {})
            ) as response:
                response.raise_for_status()
                return await response.json()

        yield request


async def provision(*, app_url, token, journal_path):
    """Authenticate privately against the already isolated app without dispatching sample tasks."""
    async with product_requests(app_url=app_url, token=token) as request:
        await configure(request, ExampleJournal(journal_path))
