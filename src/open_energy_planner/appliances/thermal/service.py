"""Durable thermal intent and fresh telemetry, separate from physical Home Assistant control."""

from collections import Counter
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from logging import getLogger
from zoneinfo import ZoneInfo

from open_energy_planner.appliances.thermal.applications import (
    UNKNOWN_MODE,
    ApplicationKind,
    AttributionRequest,
    application_documents,
    application_meters,
    attribute_history,
    forecast_selection,
    shared_sources,
    validate_choices,
    validate_shape,
)
from open_energy_planner.appliances.thermal.buffer import configured_buffer
from open_energy_planner.appliances.thermal.configuration import (
    named_applications,
    validate_boiler_bindings,
    validate_boiler_settings,
    validate_store_choices,
)
from open_energy_planner.appliances.thermal.evidence import (
    actual_boiler,
    planned_boiler,
    planned_buffer,
    room_status,
)
from open_energy_planner.appliances.thermal.model import (
    MAX_THERMAL_CLOCK_SKEW_SECONDS,
    TEMPERATURE_MAX_AGE_SECONDS,
    number,
)
from open_energy_planner.appliances.thermal.planning import (
    DispatchWindow,
    boiler_work,
    dispatch_ready,
    refine,
)
from open_energy_planner.appliances.thermal.room import (
    EFFECTIVE_GAIN_BOUNDS_C_PER_KWH,
    LOSS_RATES_PER_HOUR,
    MAXIMUM_HOLDOUT_ERROR_C,
    RoomForecast,
    RoomModel,
    fit_room,
    room_work,
)
from open_energy_planner.appliances.thermal.telemetry import (
    MAX_SOURCE_MODE_SAMPLES,
    SOURCE_MODE_HISTORY_DAYS,
    RoomHistoryCapture,
    admit_boiler_readings,
    admit_climate,
    fresh_reading,
    instant,
    restore_room_history,
    room_history_after,
    room_history_document,
    room_history_id,
    source_mode_options,
    updated_mode_history,
    updated_room_exclusions,
)
from open_energy_planner.demand.calculation.model import digest
from open_energy_planner.home_assistant.names import source_name
from open_energy_planner.installation.model import InstallationProblem

LOGGER = getLogger(__name__)
STATE_KEY = "thermal-state.json"
SOURCE_MODES_KEY = "thermal-source-modes.json"
ROOM_HISTORY_KEY = "space-heating-history.json"
ROOM_EXCLUSIONS_KEY = "space-heating-buffer-hour-exclusions.json"
ROOM_TARGET_ECHO_TOLERANCE_C = 0.01


def _permitted_island_thermal_work(snapshot, rows, rooms):
    """Keep island permission scoped to its exact boiler or room owner."""
    allowed = set(snapshot.island_start_entities)
    return (
        [
            row
            for row in rows
            if row.get("allow_island_start") is True and row["energy_entity"] in allowed
        ],
        tuple(
            room
            for room in rooms
            if room[0].get("allow_island_start") is True and room[3] in allowed
        ),
    )


class ThermalService:
    """Own versioned heat-store configuration and unpersisted current observations."""

    def __init__(self, documents, consumers, appliances, ev):
        """Restore settings conservatively. Restart never restores telemetry as current evidence."""
        self.documents, self.consumers, self.appliances, self.ev = (
            documents,
            consumers,
            appliances,
            ev,
        )
        self.state = {"stores": []}
        self.issue = None
        self.configuration_unreadable = False
        self.readings, self.active_ids = {}, ()
        self.climate_readings = {}
        self.active_rooms = ()
        self.echoed_targets = {}
        self.room_history = {}
        self.room_exclusions = {}
        self.room_exclusion_recovery_hour = None
        self.captured_at = None
        self.source_modes = {}
        self.source_mode_history = {}
        self._restore_room_history()
        self._restore_configuration()
        self._restore_room_exclusions()
        self._restore_source_modes()

    def _restore_room_history(self):
        """Load retained calibration evidence independently of current observations."""
        try:
            if self.documents.exists(ROOM_HISTORY_KEY):
                self.room_history = self.restore_room_history(self.documents.read(ROOM_HISTORY_KEY))
        except (OSError, TypeError, ValueError, OverflowError):
            LOGGER.warning("Space heating history unreadable. Rebuilding from new observations")

    def _restore_room_exclusions(self):
        """Keep valid historical samples even if the latest transition ledger is unavailable."""
        try:
            if self.documents.exists(ROOM_EXCLUSIONS_KEY):
                document = self.documents.read(ROOM_EXCLUSIONS_KEY)
                if "bindings" in document or "recovery_hour" in document:
                    bindings, recovery = document["bindings"], document["recovery_hour"]
                else:
                    bindings, recovery = document, None
                exclusions = {identity: instant(hour) for identity, hour in bindings.items()}
                recovery_hour = instant(recovery) if recovery is not None else None
                if recovery_hour and (
                    recovery_hour != recovery_hour.replace(minute=0, second=0, microsecond=0)
                ):
                    raise ValueError("Buffer recovery timestamp is not an hourly boundary")
                self.room_exclusions = exclusions
                self.room_exclusion_recovery_hour = recovery_hour
        except (AttributeError, KeyError, OSError, TypeError, ValueError, OverflowError):
            self.room_exclusion_recovery_hour = datetime.now(UTC).replace(
                minute=0, second=0, microsecond=0
            )
            LOGGER.warning("Buffer transition hours unreadable. Skipping the current room sample")

    def _restore_configuration(self):
        """Keep settings fail-closed if a saved document cannot be validated."""
        try:
            if self.documents.exists(STATE_KEY):
                candidate = self.documents.read(STATE_KEY)
                self._shape(candidate)
                self.state = candidate
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            self.configuration_unreadable = True
            self.issue = "Thermal configuration unreadable. Control is unavailable"

    def _restore_source_modes(self):
        """Restore attribution evidence only, without restoring a current reported mode."""
        try:
            if not self.documents.exists(SOURCE_MODES_KEY):
                return
            history = self.documents.read(SOURCE_MODES_KEY)
        except (OSError, ValueError, TypeError):
            LOGGER.warning(
                "Thermal mode history could not be read. Past attribution is unavailable. "
                "New source mode reports will rebuild it"
            )
            return
        if isinstance(history, dict) and all(isinstance(rows, list) for rows in history.values()):
            self.source_mode_history = history

    def report_mode(self, meter, application_id, now):
        """Commit observed mode without changing thermal permission or scheduling intent."""
        if not isinstance(meter, str):
            raise TypeError(UNKNOWN_MODE)
        source = shared_sources(application_documents(self.state, {})).get(meter)
        if source is None or not self._admitted_source_mode(source, application_id):
            raise ValueError(UNKNOWN_MODE)
        mode = {"application_id": application_id, "observed_at": now.isoformat()}
        history = updated_mode_history(self.source_mode_history, meter, mode, now)
        self.documents.write(SOURCE_MODES_KEY, history)
        self.source_mode_history = history
        self.source_modes = {**self.source_modes, meter: mode}

    @staticmethod
    def _admitted_source_mode(source, application_id):
        """Allow unknown mode or a configured application for this physical meter."""
        return application_id is None or application_id in source_mode_options(source)

    def mode_attribution(self, sources, now):
        """Summarize metered energy separately from forecasting and current mode reporting."""
        result = {}
        start = now - timedelta(days=SOURCE_MODE_HISTORY_DAYS)
        validity = timedelta(seconds=TEMPERATURE_MAX_AGE_SECONDS)
        for meter, source in sources.items():
            if (history := self.consumers.histories.get(meter)) is None:
                continue
            samples = self.source_mode_history.get(meter, ())
            result[meter] = attribute_history(
                AttributionRequest(
                    history,
                    samples,
                    source_mode_options(source),
                    start,
                    validity,
                    limit_to_retained=len(samples) >= MAX_SOURCE_MODE_SAMPLES,
                )
            )
        return result

    @property
    def configuration_version(self):
        """Version immutable settings independently of ordinary temperature updates."""
        return digest(self.state)

    @property
    def revision(self):
        """Withdraw commands when settings or the admitted device set changes."""
        if self.active_rooms:
            return digest(
                [
                    self.configuration_version,
                    self.active_ids,
                    [
                        (identity, self.climate_readings.get(identity, {}).get("target_c"))
                        for identity in self.active_rooms
                    ],
                ]
            )
        return digest([self.configuration_version, self.active_ids])

    @property
    def meters(self):
        """Return the Energy identities reserved by applications and configured water heaters."""
        return application_meters(self.state) | {
            row["energy_entity"] for row in self.state["stores"]
        }

    @property
    def occupied_meters(self):
        """Return Energy meters already assigned to EV charging or a shiftable cycle."""
        return {row["energy_entity"] for row in self.ev.state["points"]} | {
            entity
            for entity, row in self.appliances.state["devices"].items()
            if row.get("shiftable")
        }

    @staticmethod
    def _shape(configuration):
        """Validate durable physical settings without needing an online HA catalogue."""
        if not isinstance(configuration, dict) or set(configuration) not in (
            {"stores"},
            {"stores", "applications"},
        ):
            raise ValueError("Specify thermal stores")
        validate_shape(configuration.get("applications", []))
        stores = configuration["stores"]
        if not isinstance(stores, list):
            raise TypeError("Expected thermal stores")
        ThermalService._validate_store_rows(stores)
        ThermalService._validate_device_uniqueness(stores, configuration.get("applications", []))

    @staticmethod
    def _validate_store_rows(stores):
        """Validate boiler settings and bindings and require unique store identifiers."""
        for row in stores:
            validate_boiler_settings(row)
            validate_boiler_bindings(row)
        for field in ("id", "energy_entity", "temperature_entity", "power_entity"):
            if len({row[field] for row in stores}) != len(stores):
                raise ValueError("Thermal devices and measurement bindings must be unique")

    @staticmethod
    def _validate_device_uniqueness(stores, applications):
        """Require disjoint device IDs and unique enabled temperature bindings."""
        if {row["id"] for row in stores} & {row["id"] for row in applications}:
            raise ValueError("Thermal devices and measurement bindings must be unique")
        thermometers = [row["temperature_entity"] for row in stores if row["enabled"]]
        thermometers.extend(
            buffer["temperature_entity"]
            for application in applications
            if (buffer := application.get("buffer")) and buffer["enabled"]
        )
        if len(set(thermometers)) != len(thermometers):
            raise ValueError("Thermal devices and measurement bindings must be unique")

    def configure(self, configuration, catalogue):
        """Validate HA-owned bindings and disjoint energy ownership before any configuration write."""
        if self.configuration_unreadable:
            raise ValueError(
                "Thermal configuration unreadable. Restore the saved database before editing"
            )
        self._shape(configuration)
        catalogue = catalogue or {}
        validate_choices(configuration, self.state, catalogue)
        configuration = named_applications(configuration, catalogue)
        used = self.occupied_meters
        validate_store_choices(configuration["stores"], catalogue, used)
        selected = forecast_selection(configuration, self.state, self.consumers, used)
        self.commit(configuration, selected)

    def commit(self, configuration, selected=None):
        """Archive settings and optional forecast membership before installing either in memory."""
        checked = deepcopy(configuration)
        before = shared_sources(application_documents(self.state, {}))
        after = shared_sources(application_documents(checked, {}))
        current_modes = {
            meter: mode
            for meter, mode in self.source_modes.items()
            if meter in before
            and meter in after
            and {option["id"] for option in before[meter]["options"]}
            == {option["id"] for option in after[meter]["options"]}
        }
        transaction = (
            self.documents.transaction()
            if selected is None
            else self.consumers.saving_selection(
                tuple(selected), self.consumers.version, self.documents
            )
        )
        exclusions = updated_room_exclusions(
            self.room_exclusions, self.state, checked, datetime.now(UTC)
        )
        exclusions_changed = exclusions != self.room_exclusions
        history = (
            self._remove_transition_samples(exclusions) if exclusions_changed else self.room_history
        )
        with transaction:
            self.documents.write("thermal-state-" + digest(checked) + ".json", checked)
            self.documents.write(STATE_KEY, checked)
            if exclusions_changed:
                self.documents.write(ROOM_HISTORY_KEY, room_history_document(history))
                recovery = self.room_exclusion_recovery_hour
                self.documents.write(
                    ROOM_EXCLUSIONS_KEY,
                    {
                        "bindings": {
                            identity: hour.isoformat() for identity, hour in exclusions.items()
                        },
                        "recovery_hour": recovery.isoformat() if recovery else None,
                    },
                )
        self.room_history, self.room_exclusions = history, exclusions
        self.state, self.issue = checked, None
        self.configuration_unreadable = False
        self.readings, self.active_ids = {}, ()
        self.climate_readings = {}
        self.active_rooms = ()
        self.echoed_targets = {}
        self.captured_at = None
        self.source_modes = current_modes

    def _remove_transition_samples(self, exclusions):
        """Remove only changed boundary samples while retaining unrelated thermal evidence."""
        history = deepcopy(self.room_history)
        for identity, hour in exclusions.items():
            if self.room_exclusions.get(identity) != hour:
                history.get(identity, {}).pop(hour, None)
        return history

    def receive(self, body, now, plan=None):
        """Admit a complete bounded HA report. Missing or stale values never become zero."""
        if not isinstance(body, dict) or set(body) - {"climate"} != {
            "configuration_version",
            "at",
            "readings",
        }:
            raise ValueError("Invalid thermal observations")
        if body["configuration_version"] != self.configuration_version:
            raise ValueError("Thermal settings changed. Refresh observations")
        reported = instant(body["at"])
        if (
            not -MAX_THERMAL_CLOCK_SKEW_SECONDS
            <= (now - reported).total_seconds()
            < TEMPERATURE_MAX_AGE_SECONDS
        ):
            raise ValueError("Thermal report expired")
        if self.captured_at is not None and reported < self.captured_at:
            raise ValueError("Thermal capture went backwards")
        admitted = admit_boiler_readings(
            body["readings"], {row["id"] for row in self.state["stores"]}, reported, body["at"]
        )
        climate = self.receive_climate(body.get("climate", []), reported)
        self.record_room_history(climate, reported)
        self.discard_echoed_targets(climate, plan)
        self._retain_confirmed_room_modes(climate, plan, reported)
        self.readings, self.climate_readings = admitted, climate
        self.captured_at = reported

    def receive_climate(self, rows, captured):
        """Admit current thermostat values from the configured room bindings."""
        return admit_climate(self.state.get("applications", []), rows, captured)

    def discard_echoed_targets(self, climate, plan):
        """Withhold repeated preheat when an automation feeds a virtual target into its reference."""
        settings = (plan or {}).get("thermal_context", {}).get("devices", [])
        produced = {
            item["id"]: item["target_c"] + item["maximum_preheat_c"]
            for item in settings
            if item.get("kind") == "space_heating"
        }
        for identity, reading in tuple(climate.items()):
            measured = reading["target_c"]
            if any(
                target is not None and abs(target - measured) < ROOM_TARGET_ECHO_TOLERANCE_C
                for target in (produced.get(identity), self.echoed_targets.get(identity))
            ):
                self.echoed_targets[identity] = measured
                climate.pop(identity)
            else:
                self.echoed_targets.pop(identity, None)

    @staticmethod
    def _retain_confirmed_room_modes(climate, plan, reported):
        """Check the same published command was active at the observed handover."""
        if not any(reading.get("active_mode") for reading in climate.values()):
            return
        plan = plan or {}
        step = ThermalService._active_thermal_step(plan, reported)
        targets = {
            device["id"]: device["target_c"]
            for device in plan.get("thermal_context", {}).get("devices", ())
            if device.get("kind") == "space_heating"
        }
        for identity, reading in climate.items():
            previous = step.get("devices", {}).get(identity, {})
            if not ThermalService._confirmed_room_mode(
                reading, previous, targets.get(identity), plan.get("plan_id")
            ):
                reading.pop("active_mode", None)
                reading.pop("active_plan_id", None)

    @staticmethod
    def _active_thermal_step(plan, reported):
        """Find the command interval only while the published plan is still valid."""
        expires = plan.get("valid_until")
        if expires is None or reported >= instant(expires):
            return {}
        return next(
            (
                row
                for row in plan.get("steps", ())
                if instant(row["start"]) <= reported < instant(row["end"])
            ),
            {},
        )

    @staticmethod
    def _confirmed_room_mode(reading, previous, target, plan_id):
        """Require one accepted request with an unchanged thermostat target and operating mode."""
        return (
            reading.get("active_plan_id") == plan_id
            and target is not None
            and abs(reading["target_c"] - target) < ROOM_TARGET_ECHO_TOLERANCE_C
            and (previous.get("power_w", 0) > 0 or previous.get("buffer_delivery_w", 0) > 0)
            and previous.get("buffer_mode", "direct_heating") == reading.get("active_mode")
        )

    restore_room_history = staticmethod(restore_room_history)

    room_history_id = staticmethod(room_history_id)

    def record_room_history(self, readings, captured):
        """Persist a new UTC-hour room sample before replacing live history."""
        recovery = self.room_exclusion_recovery_hour
        if recovery is not None and captured < recovery + timedelta(hours=1):
            return
        history = room_history_after(
            RoomHistoryCapture(
                self.room_history,
                self.state.get("applications", []),
                readings,
                captured,
                self.room_exclusions,
            )
        )
        if history is not None:
            self.documents.write(ROOM_HISTORY_KEY, room_history_document(history))
            self.room_history = history

    def fresh_climate(self, identity, now):
        """Read only current reported temperatures and setpoints for control admission."""
        return fresh_reading(self.climate_readings.get(identity), now)

    def space_heating_status(self, application, now):
        """Explain forecast-only operation and expose the effective cap from a fresh HA target."""
        if application["kind"] != ApplicationKind.SPACE_HEATING:
            return {}
        return room_status(
            application,
            self.fresh_climate(application["id"], now),
            application["id"] in self.active_rooms,
        )

    def readiness_issue(self, row, now):
        """Explain the same physical and ownership admission rule used by the planner and UI."""
        available = {row["entity_id"] for row in self.consumers.options}
        if row["energy_entity"] not in available:
            return (
                "Energy consumer missing. Configure this electricity meter in Home Assistant Energy"
            )
        if row["energy_entity"] in self.occupied_meters:
            return "This electricity meter is already controlled by an EV or appliance"
        reading = self.readings.get(row["id"])
        if (
            not reading
            or not 0
            <= (now - instant(reading["captured_at"])).total_seconds()
            < TEMPERATURE_MAX_AGE_SECONDS
        ):
            return "Fresh temperature and power required"
        if reading["temperature_c"] > row["maximum_c"]:
            return "Measured temperature exceeds the maximum planning temperature"
        return None

    def eligible(self, now):
        """Require enabled, disjoint Energy membership and fresh physical readings."""
        return [
            row
            for row in self.state["stores"]
            if row["enabled"] and self.readiness_issue(row, now) is None
        ]

    def _exclusive_room_meters(self, applications):
        """Select Energy meters with a single Thermal binding and no other owner."""
        options = {row["entity_id"] for row in self.consumers.options}
        bindings = Counter(
            source["energy_entity"] for app in applications for source in app["sources"]
        )
        reserved = self.occupied_meters | {row["energy_entity"] for row in self.state["stores"]}
        return {meter for meter in options - reserved if bindings[meter] == 1}

    @staticmethod
    def _room_dispatch(reading, now, ready):
        """Continue an accepted request only from a fresh thermostat report."""
        mode = reading.get("active_mode")
        if (
            mode
            and 0
            <= (now - instant(reading["observed_at"])).total_seconds()
            < TEMPERATURE_MAX_AGE_SECONDS
        ):
            return now, mode
        return ready, None

    def room_candidates(self, problem, demand, now, ready, current_plan):
        """Admit a single identified heater per room, with an exclusive physical meter."""
        if (
            not isinstance(problem, InstallationProblem)
            or not getattr(demand, "live_weather_until", None)
            or now >= demand.live_weather_until
        ):
            return (), {}
        applications = self.state.get("applications", [])
        exclusive_meters = self._exclusive_room_meters(applications)
        outdoor = {row.start: row.celsius for row in demand.live_temperatures}
        forecast = None
        candidates = []
        for configured_application in applications:
            candidate = self._room_candidate(configured_application, exclusive_meters, demand, now)
            if candidate is None:
                continue
            if forecast is None:
                forecast = RoomForecast(outdoor, refine(problem, ready).intervals, now, ready)
            application, reading, model, meter = candidate
            reading = self._current_room_evidence(application["id"], reading, current_plan, now)
            room_ready, _mode = self._room_dispatch(reading, now, ready)
            if room_work(application, reading, model, replace(forecast, ready=room_ready)):
                candidates.append((application, reading, model, meter))
        return tuple(candidates), outdoor

    def _current_room_evidence(self, identity, reading, plan, now):
        """Recheck the active room grant at preparation without mutating the capture."""
        if not reading.get("active_mode"):
            return reading
        checked = dict(reading)
        self._retain_confirmed_room_modes({identity: checked}, plan, now)
        return checked

    @staticmethod
    def _exclusive_heating_source(application, exclusive_meters):
        """Require one scheduled space-heating source on an exclusive energy meter."""
        if application["kind"] != ApplicationKind.SPACE_HEATING or len(application["sources"]) != 1:
            return None
        source = application["sources"][0]
        meter = source["energy_entity"]
        if not source["allow_scheduling"] or meter not in exclusive_meters:
            return None
        return source

    def _room_reading(self, application, now):
        """Require fresh climate evidence compatible with an enabled room buffer."""
        reading = self.fresh_climate(application["id"], now)
        if not reading or not reading.get("heat_mode"):
            return None
        buffer = application.get("buffer")
        if (
            buffer
            and buffer["enabled"]
            and not (0 <= reading.get("buffer_temperature_c", -1) <= buffer["maximum_c"])
        ):
            return None
        return reading

    def _room_candidate(self, application, exclusive_meters, demand, now):
        """Require exclusive scheduled heating and fresh climate evidence before learning a room."""
        source = self._exclusive_heating_source(application, exclusive_meters)
        if source is None:
            return None
        meter = source["energy_entity"]
        reading = self._room_reading(application, now)
        if reading is None:
            return None
        model = self._room_model(application, source, demand, now)
        return (application, reading, model, meter) if model else None

    def _room_model(self, application, source, demand, now):
        """Retain the validated direct-heating calibration before buffer operation starts."""
        room_identity = self.room_history_id(application)
        key = "buffer-room-" + room_identity + ".json"
        buffer = application.get("buffer")
        freeze = bool(buffer and buffer["enabled"])
        power = source.get("full_load_power_w")
        if freeze and self.documents.exists(key):
            return self._cached_room_model(key, room_identity, now, power)
        model = fit_room(
            self.room_history.get(room_identity, {}),
            demand.temperatures,
            self.consumers.histories.get(source["energy_entity"]),
            now,
            full_load_power_w=power,
        )
        if model and (freeze or self._unusable_buffer_archive(key, room_identity, now)):
            self._store_room_model(key, room_identity, now, model)
        return model

    def _cached_room_model(self, key, room_identity, now, power):
        """Return the cached frozen calibration, updated for a corrected input rating."""
        cached = self._read_buffer_calibration(key, room_identity, now)
        # A corrected input rating changes the dispatch limit for the same heat source.
        return replace(cached, heater_w=power) if cached and power else None

    def _store_room_model(self, key, room_identity, now, model):
        """Persist a validated direct-heating calibration in its own archive transaction."""
        with self.documents.transaction():
            self.documents.write(
                key,
                {
                    "binding": room_identity,
                    "calibrated_at": now.isoformat(),
                    "direct_heating_model": asdict(model),
                },
            )

    def _unusable_buffer_archive(self, key, room_identity, now):
        """Repair an existing invalid archive after a qualified direct-heating fit."""
        return (
            self.documents.exists(key)
            and self._read_buffer_calibration(key, room_identity, now) is None
        )

    def _read_buffer_calibration(self, key, room_identity, now):
        """Check direct-heating provenance before restoring the bounded coefficients."""
        try:
            document = self.documents.read(key)
            if document["binding"] != room_identity or instant(document["calibrated_at"]) > now:
                return None
            cached = RoomModel(**document["direct_heating_model"])
            number(cached.loss_per_hour, LOSS_RATES_PER_HOUR[0], LOSS_RATES_PER_HOUR[-1])
            number(cached.gain_c_per_kwh, *EFFECTIVE_GAIN_BOUNDS_C_PER_KWH)
            number(cached.coldest_c, -100, 100)
            number(cached.warmest_c, cached.coldest_c, 100)
            number(cached.holdout_error_c, 0, MAXIMUM_HOLDOUT_ERROR_C)
        except (OSError, KeyError, TypeError, ValueError, OverflowError):
            return None
        return cached

    def prepare(self, snapshot, demand, now, timezone, *, current_plan=None):
        """Replace controlled baselines once, then attach refined heat and frozen provenance."""
        rows = self.eligible(now)
        ready = dispatch_ready(now, snapshot.additional_solver_time_s)
        rooms, weather = self.room_candidates(snapshot.problem, demand, now, ready, current_plan)
        if snapshot.island_mode:
            rows, rooms = _permitted_island_thermal_work(snapshot, rows, rooms)
        entities = {row["energy_entity"] for row in rows} | {row[3] for row in rooms}
        windows = self._replacement_windows(snapshot.problem, rooms, now, ready)
        prepared = self.ev.prepare(
            snapshot,
            demand,
            now,
            timezone,
            excluded_entities=entities,
            replacement_windows=windows,
            current_plan=current_plan,
        )
        if not self._has_thermal_baseline(prepared, entities):
            if entities:
                prepared = self.ev.prepare(
                    snapshot, demand, now, timezone, current_plan=current_plan
                )
                self.issue = (
                    self.ev.appliances.issue
                    if getattr(self.ev.appliances, "issue_reason", None)
                    else "Thermal component forecast unavailable. Retaining household baseline"
                )
            self.active_ids = self.active_rooms = ()
            return replace(prepared, thermal_revision=self.revision)
        self.active_ids = tuple(row["id"] for row in rows)
        self.active_rooms = tuple(app["id"] for app, *_ in rooms)
        if not entities:
            return replace(prepared, thermal_revision=self.revision)
        self.issue = None
        problem = refine(prepared.problem, ready)
        window = DispatchWindow(problem.intervals, now, ready, ZoneInfo(timezone))
        assembled = self._assemble_thermal_work(rows, rooms, weather, window)
        if assembled is None:
            # Keep the full forecast if refinement cannot preserve the calibrated load.
            self.active_ids = self.active_rooms = ()
            return replace(
                self.ev.prepare(snapshot, demand, now, timezone, current_plan=current_plan),
                thermal_revision=self.revision,
            )
        return self._attach_thermal_work(prepared, problem, assembled)

    def _attach_thermal_work(self, prepared, problem, assembled):
        """Attach the admitted heat work and its frozen evidence to the same revision."""
        works, evidence = assembled
        return replace(
            prepared,
            problem=replace(problem, thermal_work=tuple(works)),
            thermal_revision=self.revision,
            thermal_evidence=tuple(evidence),
        )

    def _replacement_windows(self, problem, rooms, now, ready):
        """Limit each room's replaced household demand to its actual planned availability."""
        if not rooms:
            return ()
        final = problem.intervals[-1]
        end = final.start + timedelta(hours=final.duration_h)
        return tuple(
            (meter, self._room_dispatch(reading, now, ready)[0], end)
            for _application, reading, _model, meter in rooms
        )

    @staticmethod
    def _has_thermal_baseline(prepared, entities):
        """Require an installation problem and evidence for any excluded Energy source."""
        return isinstance(prepared.problem, InstallationProblem) and (
            not entities or bool(prepared.appliance_evidence)
        )

    def _assemble_thermal_work(self, rows, rooms, weather, window):
        """Build thermal work and matching provenance in the same device order.

        Return None if any admitted room cannot use the refined replacement
        intervals. The caller then restores the full household baseline.
        """
        works = [boiler_work(row, self.readings[row["id"]], window, window.zone) for row in rows]
        evidence = [
            {
                "configuration": deepcopy(row),
                "reading": deepcopy(self.readings[row["id"]]),
                "demand_source": "configured_heat_draw_profile",
            }
            for row in rows
        ]
        forecast = RoomForecast(weather, window.intervals, window.now, window.ready)
        for app, reading, model, meter in rooms:
            room_ready, mode = self._room_dispatch(reading, window.now, window.ready)
            work = room_work(app, reading, model, replace(forecast, ready=room_ready))
            if work is None:
                return None
            buffer = app.get("buffer")
            if buffer and buffer["enabled"]:
                work = replace(
                    work,
                    buffer=configured_buffer(
                        buffer, reading["buffer_temperature_c"], work.heater_w, reading
                    ),
                )
            if mode:
                work = replace(
                    work,
                    initially_heating=True,
                    continuation_mode=mode,
                    continuation_until=window.ready,
                )
            works.append(work)
            evidence.append(
                {
                    "configuration": {
                        "id": app["id"],
                        "kind": "space_heating",
                        "energy_entity": meter,
                        "climate_entity": app["climate_entity"],
                        "heater_w": model.heater_w,
                        "target_c": reading["target_c"],
                        "maximum_preheat_c": app["maximum_preheat_c"],
                        "ready_at": work.ready_at.isoformat(),
                        **({"buffer": deepcopy(buffer)} if work.buffer else {}),
                        **(
                            {
                                "continuation_mode": mode,
                                "continuation_until": window.ready.isoformat(),
                            }
                            if mode
                            else {}
                        ),
                    },
                    "reading": deepcopy(reading),
                    "demand_source": "calibrated_room",
                    "model": asdict(model),
                }
            )
        return works, evidence

    def document(self, now, catalogue=None, plan=None):
        """Project settings, actuals and original planned temperatures without claiming execution."""
        catalogue = catalogue or {}
        devices = self._boiler_documents(now, catalogue, plan)
        applications = application_documents(deepcopy(self.state), catalogue)
        sources = shared_sources(applications)
        for application in applications:
            application.update(self.space_heating_status(application, now))
            if application.get("buffer"):
                application["buffer_plan"] = planned_buffer(plan, self.revision, application["id"])
        return {
            "configuration": deepcopy(self.state),
            "configuration_version": self.configuration_version,
            "revision": self.revision,
            "devices": devices,
            "applications": applications,
            "shared_sources": sources,
            "source_modes": self._current_source_modes(sources, now),
            "issue": self.issue,
        }

    def _boiler_documents(self, now, catalogue, plan):
        """Build each store's stable projection with separately sourced actual and planned evidence."""
        metadata = {row["entity_id"]: row for row in catalogue.get("entities", [])}
        revision = self.revision
        return [
            {
                **deepcopy(row),
                "name": source_name(metadata.get(row["energy_entity"], {}), "Thermal storage"),
                "actual": actual_boiler(self.readings.get(row["id"]), now),
                "issue": self.readiness_issue(row, now),
                **planned_boiler(plan, revision, row["id"]),
            }
            for row in self.state["stores"]
        ]

    def _current_source_modes(self, sources, now):
        """Return only fresh reported modes that still match the active bindings."""
        return {
            meter: self.source_modes[meter]
            for meter, source in sources.items()
            if meter in self.source_modes
            and self.source_modes[meter]["application_id"] in source_mode_options(source)
            and (now - instant(self.source_modes[meter]["observed_at"])).total_seconds()
            < TEMPERATURE_MAX_AGE_SECONDS
        }
