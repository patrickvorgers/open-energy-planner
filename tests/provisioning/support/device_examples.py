"""Provide the shared product boundary for synthetic example provisioning tests."""

from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from open_energy_planner.appliances.cycles.learning import detect_cycles, manual_profile
from open_energy_planner.appliances.cycles.model import learn_cycle
from open_energy_planner.appliances.ev.configuration import configuration
from open_energy_planner.appliances.thermal.service import ThermalService
from open_energy_planner.contracts.wire import contract_document, parse_contract

NOW = datetime(2026, 10, 29, 12, tzinfo=UTC)


class ProductBoundary:
    """Expose detached responses and normal validators, retaining every observed mutation."""

    def __init__(self):
        """Begin with the former foundation-only lab and independently named simulator sources."""
        self.calls = []
        self.fail_after = None
        self.selected = []
        self.devices = {}
        self.ev = {"vehicles": [], "points": []}
        self.thermal = {"stores": []}
        names = (
            "heat_pump",
            "dishwasher",
            "washing_machine",
            "dryer",
            "wallbox_a",
            "wallbox_b",
            "boiler",
        )
        self.options = [
            {
                "entity_id": f"sensor.oep_test_{name}_energy",
                "upstream": None,
                **(
                    {"power_entity": f"sensor.oep_test_{name}_power"}
                    if name in ("dishwasher", "washing_machine", "dryer", "wallbox_a", "wallbox_b")
                    else {}
                ),
            }
            for name in names
        ]
        self.setup = {
            "installation": {"saved": True},
            "solar": {"saved": True},
            "demand": {"saved": True},
            "catalogue": {"data": {"timezone": "Europe/Amsterdam"}},
        }
        self.contract = {"status": "not_configured", "version": None}
        self.catalogue = {"entities": [], "suggestions": {"consumers": self.options}}
        for suffix in ("a", "b"):
            self.catalogue["entities"].extend(
                [
                    {
                        "entity_id": f"sensor.oep_test_car_{suffix}_soc",
                        "unit": "%",
                        "device_class": "battery",
                    },
                    {
                        "entity_id": f"sensor.oep_test_wallbox_{suffix}_power",
                        "unit": "W",
                        "device_class": "power",
                    },
                    {
                        "entity_id": f"binary_sensor.oep_test_wallbox_{suffix}_connected",
                        "unit": "",
                        "device_class": "plug",
                    },
                ]
            )
        self.catalogue["entities"].extend(
            {"entity_id": entity}
            for entity in (
                "sensor.oep_test_wallbox_a_energy",
                "sensor.oep_test_wallbox_b_energy",
                "sensor.oep_test_boiler_energy",
                "sensor.oep_test_boiler_power",
                "sensor.oep_test_boiler_temperature",
            )
        )
        self.candidates = deepcopy(self.catalogue)
        self.catalogue["entities"] = [
            entity
            for entity in self.catalogue["entities"]
            if entity["entity_id"].endswith("_energy")
        ]
        self.setup["catalogue"]["data"]["entities"] = self.catalogue["entities"]
        self.choice_results = {}

    async def request(self, method, path, body=None):
        """Run domain validation at writes and optionally lose the successful HTTP response."""
        self.calls.append((method, path, deepcopy(body)))
        if path.startswith("/v1/ha/source-choices/"):
            return self._source_choices(method, path, body)
        if method == "GET":
            return deepcopy(self._read(path))
        result = self._write(method, path, body)
        if self.fail_after == path:
            self.fail_after = None
            raise ConnectionError("Successful write response lost")
        return deepcopy(result or {})

    def _source_choices(self, method, path, body):
        """Isolate temporary EV and thermal source-choice catalogues from saved Energy sources."""
        scope = path.rsplit("/", 1)[1]
        assert scope in ("ev", "thermal")
        if method == "POST":
            assert body == {}
            self.choice_results[scope] = {
                **deepcopy(self.catalogue),
                "entities": [
                    deepcopy(entity)
                    for entity in self.candidates["entities"]
                    if ("boiler" in entity["entity_id"]) == (scope == "thermal")
                ],
            }
            return {"pending": True, "failed": False, "catalogue": None}
        assert method == "GET"
        return {
            "pending": False,
            "failed": False,
            "catalogue": deepcopy(self.choice_results.get(scope, self.catalogue)),
        }

    def _read(self, path):
        """Expose current product state with independent version fixtures."""
        return {
            "/v1/setup": self.setup,
            "/v1/setup?refresh=1": self.setup,
            "/v1/consumers": {
                "selected": self.selected,
                "version": "consumer-version",
                "options": self.options,
            },
            "/v1/appliances": {
                "devices": list(self.devices.values()),
                "revision": "appliance-version",
            },
            "/v1/ev": {**self.ev, "configuration_version": "ev-version"},
            "/v1/thermal": {
                "configuration": self.thermal,
                "configuration_version": "thermal-version",
            },
            "/v1/contracts": self.contract,
        }[path]

    def _write(self, method, path, body):
        """Dispatch to the corresponding product-domain validator."""
        handlers = {
            "/v1/consumers": self._save_consumers,
            "/v1/appliances/device": self._set_appliance,
            "/v1/appliances/history": self._learn_appliance,
            "/v1/appliances/manual_profile": self._set_manual_profile,
            "/v1/ev/configuration": self._save_ev,
            "/v1/thermal/configuration": self._save_thermal,
            "/v1/contracts": self._save_contract,
        }
        if path not in handlers:
            pytest.fail("Unexpected product operation " + method + " " + path)
        return handlers[path](body)

    def _save_consumers(self, body):
        """Persist only the current consumer revision."""
        assert body["expected_version"] == "consumer-version"
        self.selected = deepcopy(body["selected"])
        return {
            "selected": self.selected,
            "version": "consumer-version",
            "options": self.options,
        }

    def _set_appliance(self, body):
        """Connect the synthetic device to its admitted source."""
        assert body["entity_id"] in {row["entity_id"] for row in self.selected}
        self.devices[body["entity_id"]] = {**body, "task": None}

    def _learn_appliance(self, body):
        """Use the real cycle detector and profile learner for the saved synthetic data."""
        cycles = detect_cycles(body["rows"], NOW)
        assert len(cycles) == (1 if "dryer" in body["entity_id"] else 2)
        start, end, points = cycles[0]
        learned = learn_cycle(points, start, end, synthetic=body["synthetic"])
        row = self.devices[body["entity_id"]]
        row["profile"] = {
            "power_w": learned.power_w,
            "samples": len(cycles),
            "phase_seconds": learned.phase_seconds,
            "evidence": learned.evidence,
        }

    def _set_manual_profile(self, body):
        """Accept a manual estimate only on the current fixture revision."""
        assert body["expected_version"] == "appliance-version"
        estimate = manual_profile(body["duration_minutes"], body["energy_kwh"])
        self.devices[body["entity_id"]]["profile"] = {
            "power_w": estimate.power_w,
            "samples": 1,
            "evidence": "manual",
        }

    def _save_ev(self, body):
        """Run real EV validation before accepting saved devices."""
        assert body["expected_version"] == "ev-version"
        self.ev, selected = configuration(
            body["configuration"],
            self.choice_results.get("ev", self.catalogue),
            SimpleNamespace(selected=self.selected, options=self.options),
            SimpleNamespace(state={"devices": self.devices}),
            previous_points=self.ev["points"],
        )
        self.selected = list(selected)

    def _save_thermal(self, body):
        """Check the actual thermal configuration before storing it."""
        assert body["expected_version"] == "thermal-version"
        ThermalService._shape(body["configuration"])
        self.thermal = deepcopy(body["configuration"])

    def _save_contract(self, body):
        """Retain the normal parsed contract and its revision rule."""
        assert body["expected_version"] == self.contract["version"]
        self.contract = contract_document(
            parse_contract(body, NOW, installation_timezone="Europe/Amsterdam")
        )
