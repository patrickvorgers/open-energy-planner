"""Transactional plan archive with immutable shared input blocks on four SQL backends."""

import hashlib
import json
from copy import deepcopy
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from uuid import uuid4

from sqlalchemy import (
    create_engine,
    event,
    inspect,
    select,
)
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError

from open_energy_planner.home_assistant.observation_wire import configuration_document
from open_energy_planner.storage.adapters.lifecycle.document_references import index_plan_values
from open_energy_planner.storage.adapters.lifecycle.evidence import historical_context
from open_energy_planner.storage.adapters.lifecycle.files import atomic_json
from open_energy_planner.storage.adapters.lifecycle.schema import (
    ACTIVATION_CONTEXTS,
    ACTIVATIONS,
    FIELD_LENGTH,
    IDENTITY_LENGTH,
    PART_FIELDS,
    PARTS,
    PLAN_CONTEXTS,
    PLAN_IDENTITIES,
    PLANS,
    RECORDS,
    STATE,
    VALUES,
)
from open_energy_planner.storage.adapters.payloads import (
    binary_payload_fields,
    unpack_binary_payload,
)
from open_energy_planner.storage.document_reference import plan_value_references

from .archive_ids import intern_archive_ids, next_archive_id
from .schema_storage import finish_storage_release
from .schema_v6 import finish_forecast_set_upgrade
from .schema_versions import prepare_archive_schema
from .transactions import archive_snapshot, lifecycle_transaction

SQLITE_BUSY_TIMEOUT_SECONDS = 5
SQLITE_BUSY_TIMEOUT_MS = SQLITE_BUSY_TIMEOUT_SECONDS * 1000
CONNECT_TIMEOUT_SECONDS = 5
POOL_TIMEOUT_SECONDS = 5
DATABASE_IO_TIMEOUT_SECONDS = 30
POSTGRES_POLL_INTERVAL_SECONDS = 0.1
DATABASE_STATEMENT_TIMEOUT_MS = DATABASE_IO_TIMEOUT_SECONDS * 1000
DATABASE_LOCK_TIMEOUT_MS = CONNECT_TIMEOUT_SECONDS * 1000
DEFAULT_HISTORY_LIMIT = 20
MAX_HISTORY_LIMIT = 100
STATE_KEY = 1
MAX_RECORD_DEPTH = 3
PRIVATE_DIRECTORY_MODE = 0o700
PRIVATE_DATABASE_MODE = 0o600
SUPPORTED_EXTERNAL_DRIVERS = frozenset({"postgresql+psycopg", "mariadb+pymysql", "mysql+pymysql"})


def canonical(value):
    """Serialize finite JSON losslessly and deterministically. Unsupported objects never enter storage."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    """Identify exact JSON content without rounding numeric values or normalizing original timestamps."""
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def archive_engine(directory, url=None):
    """Create one bounded deployment-owned engine. Never substitute local storage after server failure."""
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    root.chmod(PRIVATE_DIRECTORY_MODE)
    if url:
        from sqlalchemy.engine import make_url

        try:
            parsed = make_url(url)
            if parsed.drivername not in SUPPORTED_EXTERNAL_DRIVERS:
                raise ValueError
            connect_args = {"connect_timeout": CONNECT_TIMEOUT_SECONDS}
            if parsed.drivername == "postgresql+psycopg":
                connect_args["options"] = (
                    f"-c statement_timeout={DATABASE_STATEMENT_TIMEOUT_MS} "
                    f"-c lock_timeout={DATABASE_LOCK_TIMEOUT_MS}"
                )
            else:
                connect_args.update(
                    read_timeout=DATABASE_IO_TIMEOUT_SECONDS,
                    write_timeout=DATABASE_IO_TIMEOUT_SECONDS,
                )
            engine = create_engine(
                parsed,
                pool_pre_ping=True,
                pool_timeout=POOL_TIMEOUT_SECONDS,
                connect_args=connect_args,
                hide_parameters=True,
            )
            if parsed.drivername == "postgresql+psycopg":
                driver = engine.dialect.loaded_dbapi

                class BoundedConnection(driver.Connection):
                    """Bound client I/O as well as server execution without abandoning SQL worker threads."""

                    def wait(
                        self, generator, interval=POSTGRES_POLL_INTERVAL_SECONDS, timeout=None
                    ):
                        """Discard an interrupted connection so rollback or pool reuse cannot wait on it again."""
                        limit = (
                            min(timeout, DATABASE_IO_TIMEOUT_SECONDS)
                            if timeout is not None
                            else DATABASE_IO_TIMEOUT_SECONDS
                        )
                        try:
                            return super().wait(generator, interval=interval, timeout=limit)
                        except driver.OperationalError:
                            self.close()
                            raise

                @event.listens_for(engine, "do_connect")
                def connect_postgres(_dialect, _record, arguments, keywords):
                    """Preserve SQLAlchemy's URL/options conversion while using the bounded native driver."""
                    return BoundedConnection.connect(*arguments, **keywords)

            return engine
        except (ValueError, TypeError, SQLAlchemyError):
            raise ValueError("Unsupported archive database configuration") from None
    path = root / "archive.sqlite3"
    path.touch(mode=PRIVATE_DATABASE_MODE, exist_ok=True)
    path.chmod(PRIVATE_DATABASE_MODE)
    engine = create_engine(
        URL.create("sqlite", database=str(path)),
        connect_args={"timeout": SQLITE_BUSY_TIMEOUT_SECONDS},
        hide_parameters=True,
    )

    @event.listens_for(engine, "connect")
    def configure_sqlite(connection, _record):
        """Use durable local transactions, enforce references and bound lock waits on every connection."""
        cursor = connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=FULL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
        finally:
            cursor.close()

    return engine


def _archive_binding(engine):
    """Identify an archive location without retaining credentials in its binding identity."""
    binding = {
        "driver": engine.url.drivername,
        "host": engine.url.host,
        "port": engine.url.port,
        "database": engine.url.database,
    }
    if binding["driver"] == "sqlite" and binding["database"]:
        binding["database"] = Path(binding["database"]).name
    return binding


def _recorded_archive_binding(recorded):
    """Normalize SQLite paths recorded before archive bindings used a basename."""
    previous_binding = recorded["location"] if recorded else None
    if previous_binding and previous_binding.get("driver") == "sqlite":
        return {
            **previous_binding,
            "database": Path(previous_binding["database"]).name,
        }
    return previous_binding


def _record_query(ref, fields):
    """Build the selected archive record query, restricting parts to requested fields."""
    requested = PARTS.c.owner == RECORDS.c.id
    if fields is not None:
        requested &= PARTS.c.field.in_(
            select(PART_FIELDS.c.id).where(PART_FIELDS.c.identity.in_(fields))
        )
    return (
        select(
            PARTS.c.record_ref,
            PART_FIELDS.c.identity.label("field"),
            RECORDS.c.digest.label("record_digest"),
            VALUES.c.payload,
            VALUES.c.encoding,
            VALUES.c.digest.label("value_digest"),
        )
        .select_from(
            RECORDS.outerjoin(PARTS, requested)
            .outerjoin(PART_FIELDS, PART_FIELDS.c.id == PARTS.c.field)
            .outerjoin(VALUES, VALUES.c.id == PARTS.c.value_ref)
        )
        .where(RECORDS.c.id == ref)
    )


class SqlPlanRepository:
    """Own app state and immutable plans, committing references before publication.

    An engine-owned lifecycle guard serializes complete mutations, including lazy
    context writes and background collection. Workers receive only plain plans.
    Callers own supplied engines. This adapter owns locally created
    engines. Unreleased development files are deliberately not imported. Only the current
    database format and explicit complete cross-backend transfers are supported.
    """

    def __init__(self, directory, *, engine=None, database_url=None, migrate_database=False):
        """Open an archive or fail closed without creating a replacement history elsewhere."""
        self.engine = engine if engine is not None else archive_engine(directory, database_url)
        self.owns_engine = engine is None
        self.state = None
        self._committed = None
        self.pending_invalidation = False
        try:
            binding_path = Path(directory) / "archive-backend.json"
            binding = _archive_binding(self.engine)
            recorded = (
                json.loads(binding_path.read_text(encoding="utf-8"))
                if self.owns_engine and binding_path.exists()
                else None
            )
            self._check_archive_binding(directory, binding, recorded, migrate_database)
            self._initialize_runtime_state(recorded)
            active = {"location": binding, "url": database_url}
            publish_binding = None
            if self.owns_engine and recorded != active:
                publish_binding = partial(
                    atomic_json, binding_path, active, mode=PRIVATE_DATABASE_MODE
                )
            finish_forecast_set_upgrade(self.engine)
            finish_storage_release(self.engine, publish_binding=publish_binding)
        except Exception as error:
            self.close()
            if isinstance(error, SQLAlchemyError):
                raise OSError("Archive database unavailable or schema invalid") from None
            raise

    def _initialize_runtime_state(self, recorded):
        """Load retained state or initialize a new archive before publishing its binding."""
        self._restore_archive_state(recorded)
        self.created_on_open = self.state is None
        if self.created_on_open:
            self.state = {
                "instance_id": str(uuid4()),
                "enabled": True,
                "last_control_id": None,
                "acknowledged_plan": None,
                "plan": None,
            }
            self.save()
        self._committed = deepcopy(self.state)
        self.pending_invalidation = False

    def _check_archive_binding(self, directory, binding, recorded, migrate_database):
        """Open the recorded archive only, or transfer it after explicit overwrite consent."""
        previous_binding = _recorded_archive_binding(recorded)
        if previous_binding is None:
            return
        if previous_binding == binding:
            if self.owns_engine and not inspect(self.engine).has_table(STATE.name):
                raise OSError("Active archive is missing. Restore it before starting")
            return
        if migrate_database is not True:
            raise ValueError(
                "Archive backend changed. Explicit migration with target overwrite is required"
            )
        self._transfer_recorded_archive(directory, recorded["url"])

    def _transfer_recorded_archive(self, directory, source_url):
        """Keep the original engine open only for the already authorized archive transfer."""
        from open_energy_planner.storage.adapters.lifecycle.migration import (
            migrate_archive,
            resume_pending_transfer,
        )

        source_engine = archive_engine(directory, source_url)
        try:
            if not resume_pending_transfer(source_engine, self.engine):
                migrate_archive(source_engine, self.engine, overwrite_target=True)
        finally:
            source_engine.dispose()

    def _restore_archive_state(self, recorded):
        """Restore schema and active state while their database transaction remains open."""
        with lifecycle_transaction(self.engine) as connection:
            required = bool(recorded)
            prepare_archive_schema(connection, required=required)
            self._load_active_state(connection, required=required)

    def _load_active_state(self, connection, *, required):
        """Load the retained plan with the original identity and state in the same read."""
        row = connection.execute(select(STATE).where(STATE.c.id == STATE_KEY)).mappings().first()
        if row is None:
            if required:
                raise OSError("Active archive state is missing. Restore it before starting")
            return
        self.state = json.loads(unpack_binary_payload(row["encoding"], row["payload"]))
        plan_id = (
            connection.scalar(
                select(PLAN_IDENTITIES.c.plan_id).where(PLAN_IDENTITIES.c.id == row["plan_id"])
            )
            if row["plan_id"] is not None
            else None
        )
        self.state["plan"] = self._read_plan(connection, plan_id) if plan_id else None

    def close(self):
        """Dispose only an owned engine, after all background writers have drained."""
        if self.owns_engine:
            self.engine.dispose()

    @classmethod
    def _pack(cls, value, values, records, parts, *, nested_field):
        """Share plan fields, snapshot fields and physical-problem fields without a generic JSON tree per scalar."""
        ref = digest(value)
        if ref in records:
            return ref
        records.add(ref)
        for field, child in value.items():
            if not isinstance(field, str) or not 1 <= len(field) <= FIELD_LENGTH:
                raise ValueError("Invalid archive field")
            if field == nested_field and isinstance(child, dict):
                child_ref = cls._pack(
                    child,
                    values,
                    records,
                    parts,
                    nested_field="problem" if field == "input_snapshot" else None,
                )
                parts.append(
                    {"owner": ref, "field": field, "record_ref": child_ref, "value_ref": None}
                )
            else:
                child_ref = digest(child)
                values[child_ref] = canonical(child)
                parts.append(
                    {"owner": ref, "field": field, "value_ref": child_ref, "record_ref": None}
                )
        return ref

    def _write_plan(self, connection, plan):
        """Insert missing content blocks and immutable plan identity inside the caller's transaction."""
        plan_id = plan.get("plan_id")
        if not isinstance(plan_id, str) or not 1 <= len(plan_id) <= IDENTITY_LENGTH:
            raise ValueError("Invalid archived plan identity")
        stamp = datetime.fromisoformat(plan["generated_at"])
        if stamp.utcoffset() is None:
            raise ValueError("Archived plan time requires a timezone")
        identities, _ = intern_archive_ids(
            connection, PLAN_IDENTITIES, PLAN_IDENTITIES.c.plan_id, (plan_id,)
        )
        plan_key = identities[plan_id]
        existing = connection.scalar(
            select(RECORDS.c.digest)
            .select_from(PLANS.join(RECORDS))
            .where(PLANS.c.plan_id == plan_key)
        )
        if existing:
            if existing != digest(plan):
                raise ValueError("Archived plan identity is immutable")
            self._write_context(connection, plan, plan_key)
            return plan_key
        ref = self._store_plan_record(connection, plan)
        connection.execute(
            PLANS.insert().values(
                plan_id=plan_key,
                record_ref=ref,
                generated_at=stamp.astimezone(UTC).isoformat(timespec="microseconds"),
                strategy=plan.get("strategy", "unspecified"),
                solution_status=plan.get("solution_status", "unspecified"),
            )
        )
        self._write_context(connection, plan, plan_key)
        return plan_key

    @classmethod
    def _store_plan_record(cls, connection, plan):
        """Store exact content once and use its numeric row IDs for relationship edges."""
        values, records, parts = {}, set(), []
        ref = cls._pack(plan, values, records, parts, nested_field="input_snapshot")
        value_ids, _ = intern_archive_ids(
            connection,
            VALUES,
            VALUES.c.digest,
            values,
            new_fields=lambda key: binary_payload_fields(values[key]),
        )
        references = {}
        for row in parts:
            if (
                row["field"] in ("demand_evidence", "solar_evidence")
                and row["value_ref"] is not None
            ):
                key = row["value_ref"]
                references.setdefault(value_ids[key], set()).update(
                    plan_value_references(row["field"], json.loads(values[key]))
                )
        index_plan_values(connection, references.items(), extend=True)
        record_ids, inserted_records = intern_archive_ids(
            connection, RECORDS, RECORDS.c.digest, sorted(records)
        )
        missing_records = set(inserted_records)
        new_parts = [row for row in parts if row["owner"] in missing_records]
        field_ids, _ = intern_archive_ids(
            connection,
            PART_FIELDS,
            PART_FIELDS.c.identity,
            dict.fromkeys(row["field"] for row in new_parts),
        )
        rows = [
            {
                "owner": record_ids[row["owner"]],
                "field": field_ids[row["field"]],
                "value_ref": value_ids.get(row["value_ref"]),
                "record_ref": record_ids.get(row["record_ref"]),
            }
            for row in new_parts
        ]
        if rows:
            connection.execute(PARTS.insert(), rows)
        return record_ids[ref]

    def _write_context(self, connection, plan, plan_key):
        """Preserve detached calculation context and permanent controls in the plan's transaction."""
        if connection.scalar(
            select(PLAN_CONTEXTS.c.plan_id).where(PLAN_CONTEXTS.c.plan_id == plan_key)
        ):
            return
        connection.execute(PLAN_CONTEXTS.insert(), self._context_row(plan, plan_key))

    @staticmethod
    def _context_row(plan, plan_key):
        """Pack an independently verifiable immutable calculation context at publication."""
        controls = plan.get("forecast_quality_controlled", [])
        context = historical_context(plan)
        return {
            "plan_id": plan_key,
            "generated_at": datetime.fromisoformat(plan["generated_at"])
            .astimezone(UTC)
            .isoformat(timespec="microseconds"),
            **binary_payload_fields(canonical(controls), name="controls"),
            "controls_hash": digest(controls),
            **binary_payload_fields(canonical(context)),
            "payload_hash": digest(context),
        }

    def save(self):
        """Commit a complete archive and active pointer atomically. Restore memory on failed publication."""
        try:
            plan = self.state.get("plan")
            state = {key: value for key, value in self.state.items() if key != "plan"}
            payload = canonical(state)
            with lifecycle_transaction(self.engine) as connection:
                plan_id = self._write_plan(connection, plan) if plan is not None else None
                self._record_activation(connection, plan, plan_id)
                self._write_state(connection, payload, plan_id)
            self._committed = deepcopy(self.state)
            self.pending_invalidation = False
        except Exception as error:
            if self._committed is not None:
                self.state = deepcopy(self._committed)
                if self.pending_invalidation:
                    self.state["plan"] = None
            if isinstance(error, SQLAlchemyError):
                raise OSError("Archive transaction failed. No new plan was published") from None
            raise

    def record_plan_acknowledgement(self, plan_id):
        """Record receipt of the active plan under the app lock without rewriting plan evidence."""
        committed = {**self._committed, "acknowledged_plan": plan_id}
        state = {key: value for key, value in committed.items() if key != "plan"}
        payload = canonical(state)
        try:
            with lifecycle_transaction(self.engine) as connection:
                result = connection.execute(
                    STATE.update()
                    .where(
                        STATE.c.id == STATE_KEY,
                        STATE.c.plan_id
                        == select(PLAN_IDENTITIES.c.id)
                        .where(PLAN_IDENTITIES.c.plan_id == plan_id)
                        .scalar_subquery(),
                    )
                    .values(**binary_payload_fields(payload))
                )
                if result.rowcount != 1:
                    raise OSError("Archive no longer retains the acknowledged plan")
        except SQLAlchemyError:
            raise OSError("Archive transaction failed. The plan receipt was not recorded") from None
        self._committed = committed
        self.state["acknowledged_plan"] = plan_id

    def _record_activation(self, connection, plan, plan_id):
        """Append the durable command transition and its historical context before moving the pointer."""
        previous = connection.execute(
            select(STATE.c.plan_id, STATE.c.payload, STATE.c.encoding).where(
                STATE.c.id == STATE_KEY
            )
        ).first()
        previous_id = previous.plan_id if previous else None
        previous_enabled = (
            json.loads(unpack_binary_payload(previous.encoding, previous.payload)).get("enabled")
            if previous
            else None
        )
        enabled = self.state.get("enabled")
        if previous_id == plan_id and previous_enabled == enabled:
            return
        activated_at = datetime.now(UTC).isoformat(timespec="microseconds")
        activation_id = next_archive_id(connection, ACTIVATIONS)
        connection.execute(
            ACTIVATIONS.insert().values(
                id=activation_id,
                activated_at=activated_at,
                plan_id=plan_id,
                enabled=int(bool(enabled)),
                context_hash=digest(plan.get("comparison_bindings", {})) if plan else "",
            )
        )
        if plan:
            connection.execute(
                ACTIVATION_CONTEXTS.insert().values(activation_id=activation_id, plan_id=plan_id)
            )

    @staticmethod
    def _write_state(connection, payload, plan_id):
        """Insert or move the singleton state pointer inside the publication transaction."""
        row = {**binary_payload_fields(payload), "plan_id": plan_id}
        if connection.scalar(select(STATE.c.id).where(STATE.c.id == STATE_KEY)) is None:
            connection.execute(STATE.insert().values(id=STATE_KEY, **row))
        else:
            connection.execute(STATE.update().where(STATE.c.id == STATE_KEY).values(**row))

    def committed_monthly_peak_notice(self):
        """Read the durable warning independently of the current command lifetime."""
        return self._committed.get("monthly_peak_notice")

    def committed_control_state(self):
        """Borrow the stable published command while applying immediate fail-closed revocation.

        The archive installs a detached committed copy after the database write.
        Readers must not mutate the borrowed plan.
        """
        committed = self._committed
        current = self.state
        plan_retained = not self.pending_invalidation and current["plan"] is not None
        return {
            "instance_id": committed["instance_id"],
            "enabled": committed["enabled"],
            "command_suspended": plan_retained and committed["enabled"] and not current["enabled"],
            "plan": committed["plan"] if plan_retained else None,
            "acknowledged_plan": committed["acknowledged_plan"],
        }

    def invalidate_plan(self):
        """Revoke commands immediately. The async owner durably flushes this flag before responding."""
        if self.state["plan"] is not None:
            self.state["plan"] = None
            self.pending_invalidation = True

    def store_sources(self, configuration):
        """Commit measurement bindings and invalidation together before activating changed sources."""
        self.state = {
            **self.state,
            "measurement_config": configuration_document(configuration),
            "plan": None,
        }
        self.save()

    @classmethod
    def _read_record(cls, connection, ref, cache, depth=0, *, fields=None, snapshot_fields=None):
        """Decode selected leaves, verifying complete records only when all their fields are read."""
        if depth >= MAX_RECORD_DEPTH:
            raise ValueError("Archive record nesting invalid")
        if ref in cache:
            return deepcopy(cache[ref])
        rows = connection.execute(_record_query(ref, fields)).mappings().all()
        if not rows:
            raise ValueError("Archive record missing")

        def read_part(row):
            """Verify a leaf or decode its nested record under this read's projection."""
            if row["record_ref"]:
                return cls._read_record(
                    connection,
                    row["record_ref"],
                    cache,
                    depth + 1,
                    fields=snapshot_fields if row["field"] == "input_snapshot" else None,
                )
            return cls._read_input_block(row["payload"], row["value_digest"], row["encoding"])

        value = {row["field"]: read_part(row) for row in rows if row["field"] is not None}
        if fields is None and snapshot_fields is None and digest(value) != rows[0]["record_digest"]:
            raise ValueError("Archive record hash mismatch")
        cache[ref] = value
        return value

    @staticmethod
    def _read_input_block(payload, reference, encoding):
        """Verify a selected immutable leaf before using it in a full or projected plan."""
        if payload is None:
            raise ValueError("Archive input block missing")
        value = json.loads(unpack_binary_payload(encoding, payload))
        if digest(value) != reference:
            raise ValueError("Archive input hash mismatch")
        return value

    def _read_plan(self, connection, plan_id, *, fields=None, snapshot_fields=None):
        """Read the selected record and verify it belongs to this publication."""
        ref = connection.scalar(
            select(PLANS.c.record_ref)
            .select_from(PLANS.join(PLAN_IDENTITIES))
            .where(PLAN_IDENTITIES.c.plan_id == plan_id)
        )
        if not ref:
            return None
        return self._read_referenced_plan(
            connection, plan_id, ref, fields=fields, snapshot_fields=snapshot_fields
        )

    @classmethod
    def _read_referenced_plan(cls, connection, plan_id, ref, *, fields=None, snapshot_fields=None):
        """Read and validate a publication using its already selected archive reference."""
        fields = tuple(fields) if fields is not None else None
        omit_plan_id = fields is not None and "plan_id" not in fields
        plan = cls._read_record(
            connection,
            ref,
            {},
            fields=(*fields, "plan_id") if omit_plan_id else fields,
            snapshot_fields=snapshot_fields,
        )
        if plan.get("plan_id") != plan_id:
            raise ValueError("Archived plan identity mismatch")
        if omit_plan_id:
            del plan["plan_id"]
        return plan

    def get_plan(self, plan_id, *, fields=None, snapshot_fields=None):
        """Read detached originals or selected hash-checked leaves from the active archive.

        A projection verifies the publication identity, selected leaves and complete selected
        child records. Omitted fields and the complete root hash require full
        reconstruction validation. No content survives between requests, so
        deletion, transfer and changed payloads are observed on every read.
        One read snapshot keeps private IDs stable across reconstruction.
        """
        try:
            with archive_snapshot(self.engine) as connection:
                return self._read_plan(
                    connection,
                    plan_id,
                    fields=fields,
                    snapshot_fields=snapshot_fields,
                )
        except SQLAlchemyError:
            raise OSError("Archive read failed") from None

    def contract_versions(self, plan_ids):
        """Read hash-checked contract leaves without reconstructing physical or forecast inputs.

        This projection verifies the selected leaf, not the complete plan record.
        Absent optional versions return None and still require full repricing.
        Missing plans and corrupt leaves fail closed.
        """
        identities = set(plan_ids)
        if not identities:
            return {}
        snapshots, contracts = PARTS.alias("snapshots"), PARTS.alias("contracts")
        query = (
            select(
                PLAN_IDENTITIES.c.plan_id,
                contracts.c.field,
                VALUES.c.digest.label("value_ref"),
                VALUES.c.payload,
                VALUES.c.encoding,
            )
            .select_from(
                PLANS.join(PLAN_IDENTITIES)
                .outerjoin(
                    snapshots,
                    (snapshots.c.owner == PLANS.c.record_ref)
                    & (
                        snapshots.c.field
                        == select(PART_FIELDS.c.id)
                        .where(PART_FIELDS.c.identity == "input_snapshot")
                        .scalar_subquery()
                    ),
                )
                .outerjoin(
                    contracts,
                    (contracts.c.owner == snapshots.c.record_ref)
                    & (
                        contracts.c.field
                        == select(PART_FIELDS.c.id)
                        .where(PART_FIELDS.c.identity == "contract_version")
                        .scalar_subquery()
                    ),
                )
                .outerjoin(VALUES, VALUES.c.id == contracts.c.value_ref)
            )
            .where(PLAN_IDENTITIES.c.plan_id.in_(identities))
        )
        try:
            with self.engine.connect() as connection:
                versions = {
                    row.plan_id: self._project_contract_version(row)
                    for row in connection.execute(query)
                }
        except SQLAlchemyError:
            raise OSError("Archive contract read failed") from None
        if versions.keys() != identities:
            raise ValueError("Archive plan missing")
        return versions

    @staticmethod
    def _project_contract_version(row):
        """Read the optional contract version only after verifying its own identity."""
        if row.field is None:
            return None
        if row.payload is None:
            raise ValueError("Archive contract block missing")
        version = json.loads(unpack_binary_payload(row.encoding, row.payload))
        if digest(version) != row.value_ref:
            raise ValueError("Archive contract hash mismatch")
        if version is not None and not isinstance(version, str):
            raise ValueError("Archive contract version invalid")
        return version

    def get_context(self, plan_id):
        """Read a hash-verified historical calculation projection without presenting it as an original plan."""
        try:
            query = (
                select(PLAN_CONTEXTS)
                .select_from(PLAN_CONTEXTS.join(PLAN_IDENTITIES))
                .where(PLAN_IDENTITIES.c.plan_id == plan_id)
            )
            with archive_snapshot(self.engine) as connection:
                row = connection.execute(query).mappings().first()
                if row is None:
                    plan = self._read_plan(connection, plan_id)
                    return historical_context(plan) if plan is not None else None
            if row["payload"] is None:
                return None
            context = json.loads(unpack_binary_payload(row["encoding"], row["payload"]))
            if digest(context) != row["payload_hash"]:
                raise ValueError("Historical calculation context hash mismatch")
            return context
        except SQLAlchemyError:
            raise OSError("Historical calculation archive unavailable") from None

    def controlled_entities(self, plan_ids):
        """Read only hash-checked control lists for published plans, without loading solver inputs.

        Missing plans or corrupt control blocks fail closed. Older plans without
        this optional field contribute no controls, as in full-plan reads. This
        projection verifies the selected leaf, not the complete plan record.
        """
        identities = set(plan_ids)
        if not identities:
            return []
        query = (
            select(
                PLAN_IDENTITIES.c.plan_id,
                PARTS.c.field,
                VALUES.c.digest.label("value_ref"),
                VALUES.c.payload,
                VALUES.c.encoding,
            )
            .select_from(
                PLANS.join(PLAN_IDENTITIES)
                .outerjoin(
                    PARTS,
                    (PARTS.c.owner == PLANS.c.record_ref)
                    & (
                        PARTS.c.field
                        == select(PART_FIELDS.c.id)
                        .where(PART_FIELDS.c.identity == "forecast_quality_controlled")
                        .scalar_subquery()
                    ),
                )
                .outerjoin(VALUES, VALUES.c.id == PARTS.c.value_ref)
            )
            .where(PLAN_IDENTITIES.c.plan_id.in_(identities))
        )
        try:
            with self.engine.connect() as connection:
                controlled, found = self._project_original_controls(connection.execute(query))
            if found != identities:
                with self.engine.connect() as connection:
                    retained = (
                        select(
                            PLAN_IDENTITIES.c.plan_id,
                            PLAN_CONTEXTS.c.controls,
                            PLAN_CONTEXTS.c.controls_encoding,
                            PLAN_CONTEXTS.c.controls_hash,
                        )
                        .select_from(PLAN_CONTEXTS.join(PLAN_IDENTITIES))
                        .where(PLAN_IDENTITIES.c.plan_id.in_(identities - found))
                    )
                    for row in connection.execute(retained).mappings():
                        controlled.update(
                            self._read_control_list(
                                row["controls"], row["controls_hash"], row["controls_encoding"]
                            )
                        )
                        found.add(row["plan_id"])
        except SQLAlchemyError:
            raise OSError("Archive control read failed") from None
        if found != identities:
            raise ValueError("Controlled-consumer publication evidence unavailable")
        return sorted(controlled)

    @classmethod
    def _project_original_controls(cls, rows):
        """Verify each shared control list once and record every found original plan."""
        controlled, found, checked = set(), set(), set()
        for row in rows:
            found.add(row.plan_id)
            if row.field is None:
                continue
            if row.payload is None:
                raise ValueError("Archive control block missing")
            if row.value_ref not in checked:
                controlled.update(cls._read_control_list(row.payload, row.value_ref, row.encoding))
                checked.add(row.value_ref)
        return controlled, found

    @staticmethod
    def _read_control_list(payload, reference, encoding):
        """Require unchanged control evidence with a list of string entity identities."""
        entities = json.loads(unpack_binary_payload(encoding, payload))
        if digest(entities) != reference:
            raise ValueError("Archive control hash mismatch")
        if not isinstance(entities, list) or any(
            not isinstance(entity, str) for entity in entities
        ):
            raise ValueError("Archive control list invalid")
        return entities

    def day_plan(self, start, end):
        """Return the first original publication in a local-day window, matching the permanent daily anchor."""
        try:
            with self.engine.connect() as connection:
                return connection.scalar(
                    select(PLAN_IDENTITIES.c.plan_id)
                    .select_from(PLANS.join(PLAN_IDENTITIES))
                    .where(
                        PLANS.c.generated_at
                        >= start.astimezone(UTC).isoformat(timespec="microseconds"),
                        PLANS.c.generated_at
                        < end.astimezone(UTC).isoformat(timespec="microseconds"),
                    )
                    .order_by(PLANS.c.generated_at, PLAN_IDENTITIES.c.plan_id)
                    .limit(1)
                )
        except SQLAlchemyError:
            raise OSError("Archive history unavailable") from None

    def list_plans(self, *, limit=DEFAULT_HISTORY_LIMIT, before=None):
        """List newest-first summaries using bounded keyset pagination, without loading full plans."""
        if type(limit) is not int or not 1 <= limit <= MAX_HISTORY_LIMIT:
            raise ValueError("Invalid plan history limit")
        try:
            with self.engine.connect() as connection:
                query = select(
                    PLAN_IDENTITIES.c.plan_id,
                    PLANS.c.generated_at,
                    PLANS.c.strategy,
                    PLANS.c.solution_status,
                ).select_from(PLANS.join(PLAN_IDENTITIES))
                if before is not None:
                    cursor = (
                        connection.execute(
                            select(PLANS.c.generated_at)
                            .select_from(PLANS.join(PLAN_IDENTITIES))
                            .where(PLAN_IDENTITIES.c.plan_id == before)
                        )
                        .mappings()
                        .first()
                    )
                    if cursor is None:
                        cursor = (
                            connection.execute(
                                select(PLAN_CONTEXTS.c.generated_at)
                                .select_from(PLAN_CONTEXTS.join(PLAN_IDENTITIES))
                                .where(PLAN_IDENTITIES.c.plan_id == before)
                            )
                            .mappings()
                            .first()
                        )
                        if cursor is None:
                            raise ValueError("Unknown history cursor")
                    query = query.where(
                        (PLANS.c.generated_at < cursor["generated_at"])
                        | (
                            (PLANS.c.generated_at == cursor["generated_at"])
                            & (PLAN_IDENTITIES.c.plan_id < before)
                        )
                    )
                rows = connection.execute(
                    query.order_by(
                        PLANS.c.generated_at.desc(), PLAN_IDENTITIES.c.plan_id.desc()
                    ).limit(limit)
                ).mappings()
                return [dict(row) for row in rows]
        except SQLAlchemyError:
            raise OSError("Archive history unavailable") from None
