"""One portable schema for every OEP database table. Migration and runtime share this registry."""

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Double,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    SmallInteger,
    String,
    Table,
    UniqueConstraint,
)
from sqlalchemy.dialects.mysql import LONGBLOB, VARCHAR

from .compact_types import ArchiveDigest, ArchiveInstant, PriceIdentity

IDENTITY_LENGTH = 128
FIELD_LENGTH = 128
AREA_LENGTH = 32
SOURCE_ID_LENGTH = 128
VERSION_LENGTH = 64
REASON_LENGTH = 64
ARCHIVE_ID = BigInteger().with_variant(Integer, "sqlite")

SCHEMA = MetaData()


def archive_table(name, *columns):
    """Use portable tables with explicit InnoDB/utf8mb4 on MariaDB for real foreign-key transactions."""
    return Table(
        name,
        SCHEMA,
        *columns,
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mariadb_engine="InnoDB",
        mariadb_charset="utf8mb4",
    )


def text_key(length):
    """Keep identities and JSON field names case-sensitive on MariaDB as on SQLite/PostgreSQL."""
    return String(length).with_variant(VARCHAR(length, collation="utf8mb4_bin"), "mysql", "mariadb")


ACTIVITIES = archive_table(
    "oep_activities",
    Column("id", text_key(IDENTITY_LENGTH), primary_key=True),
    Column("started_at", ArchiveInstant(fixed=False), nullable=False),
    Column("owner", text_key(IDENTITY_LENGTH), nullable=False),
    Column("kind", String(FIELD_LENGTH), nullable=False),
    Column("state", String(FIELD_LENGTH), nullable=False),
    Column("payload", LargeBinary().with_variant(LONGBLOB(), "mysql", "mariadb"), nullable=False),
    Column("encoding", SmallInteger, nullable=False, server_default="0"),
    CheckConstraint("encoding IN (0, 1)"),
)
Index("oep_activity_chronology", ACTIVITIES.c.started_at, ACTIVITIES.c.id)


STORAGE_SAMPLES = archive_table(
    "oep_storage_samples",
    Column("day", String(10), primary_key=True),
    Column("observed_at", ArchiveInstant(), nullable=False),
    Column("timezone", String(IDENTITY_LENGTH), nullable=False),
    Column("backend", String(AREA_LENGTH), nullable=False),
    Column("database_bytes", BigInteger),
    Column("database_estimated", Boolean, nullable=False),
    CheckConstraint("database_bytes >= 0", name="oep_storage_nonnegative_bytes"),
)

META = archive_table(
    "oep_archive_meta",
    Column("id", Integer, primary_key=True),
    Column("version", Integer, nullable=False),
)
VALUES = archive_table(
    "oep_archive_values",
    Column("id", ARCHIVE_ID, primary_key=True, autoincrement=False),
    Column("digest", ArchiveDigest(), nullable=False, unique=True),
    Column("payload", LargeBinary().with_variant(LONGBLOB(), "mysql", "mariadb"), nullable=False),
    Column("encoding", SmallInteger, nullable=False, server_default="0"),
    CheckConstraint("encoding IN (0, 1)"),
)
RECORDS = archive_table(
    "oep_archive_records",
    Column("id", ARCHIVE_ID, primary_key=True, autoincrement=False),
    Column("digest", ArchiveDigest(), nullable=False, unique=True),
)
PART_FIELDS = archive_table(
    "oep_archive_part_fields",
    Column("id", ARCHIVE_ID, primary_key=True, autoincrement=False),
    Column("identity", text_key(FIELD_LENGTH), nullable=False, unique=True),
)
PARTS = archive_table(
    "oep_archive_parts",
    Column("owner", ARCHIVE_ID, ForeignKey(RECORDS.c.id), primary_key=True),
    Column("field", ARCHIVE_ID, ForeignKey(PART_FIELDS.c.id), primary_key=True),
    Column("value_ref", ARCHIVE_ID, ForeignKey(VALUES.c.id)),
    Column("record_ref", ARCHIVE_ID, ForeignKey(RECORDS.c.id)),
    CheckConstraint(
        "(value_ref IS NULL AND record_ref IS NOT NULL) OR (value_ref IS NOT NULL AND record_ref IS NULL)",
        name="oep_one_part_reference",
    ),
)
PLAN_IDENTITIES = archive_table(
    "oep_plan_identities",
    Column("id", ARCHIVE_ID, primary_key=True, autoincrement=False),
    Column("plan_id", text_key(IDENTITY_LENGTH), nullable=False, unique=True),
)
PLANS = archive_table(
    "oep_archive_plans",
    Column("plan_id", ARCHIVE_ID, ForeignKey(PLAN_IDENTITIES.c.id), primary_key=True),
    Column("record_ref", ARCHIVE_ID, ForeignKey(RECORDS.c.id), nullable=False),
    Column("generated_at", ArchiveInstant(), nullable=False),
    Column("strategy", String(IDENTITY_LENGTH), nullable=False),
    Column("solution_status", String(IDENTITY_LENGTH), nullable=False),
)
Index("oep_plan_chronology", PLANS.c.generated_at, PLANS.c.plan_id)
Index("oep_plan_record_reference", PLANS.c.record_ref)
Index("oep_part_record_reference", PARTS.c.record_ref)
Index("oep_part_value_reference", PARTS.c.value_ref)
STATE = archive_table(
    "oep_archive_state",
    Column("id", Integer, primary_key=True),
    Column("payload", LargeBinary().with_variant(LONGBLOB(), "mysql", "mariadb"), nullable=False),
    Column("encoding", SmallInteger, nullable=False, server_default="0"),
    CheckConstraint("encoding IN (0, 1)"),
    Column("plan_id", ARCHIVE_ID, ForeignKey(PLANS.c.plan_id)),
)
PLAN_CONTEXTS = archive_table(
    "oep_plan_contexts",
    Column("plan_id", ARCHIVE_ID, ForeignKey(PLAN_IDENTITIES.c.id), primary_key=True),
    Column("generated_at", ArchiveInstant(), nullable=False),
    Column("controls", LargeBinary().with_variant(LONGBLOB(), "mysql", "mariadb"), nullable=False),
    Column("controls_encoding", SmallInteger, nullable=False, server_default="0"),
    CheckConstraint("controls_encoding IN (0, 1)"),
    Column("controls_hash", ArchiveDigest(), nullable=False),
    Column("payload", LargeBinary().with_variant(LONGBLOB(), "mysql", "mariadb")),
    Column("encoding", SmallInteger, nullable=False, server_default="0"),
    CheckConstraint("encoding IN (0, 1)"),
    Column("payload_hash", ArchiveDigest()),
)
Index("oep_plan_context_chronology", PLAN_CONTEXTS.c.generated_at, PLAN_CONTEXTS.c.plan_id)


PRICE_VERSIONS = archive_table(
    "oep_price_versions",
    Column("id", ARCHIVE_ID, primary_key=True, autoincrement=False),
    Column("identity", PriceIdentity(), nullable=False, unique=True),
)


def price_pair_columns():
    """Return independent columns for original and source-identified paired evidence."""
    return (
        Column("area", String(AREA_LENGTH), primary_key=True),
        Column("bucket", Integer, primary_key=True),
        Column("cohort", ArchiveInstant(fixed=False), primary_key=True),
        Column("target", ArchiveInstant(fixed=False), primary_key=True),
        Column("primary_price", Double, nullable=False),
        Column("alternative_price", Double, nullable=False),
        Column("primary_version", ARCHIVE_ID, ForeignKey(PRICE_VERSIONS.c.id), nullable=False),
        Column("alternative_version", ARCHIVE_ID, ForeignKey(PRICE_VERSIONS.c.id), nullable=False),
    )


PAIRS = archive_table("oep_price_pairs", *price_pair_columns())
PRICE_PAIR_TARGETS = Index("oep_price_pair_targets", PAIRS.c.area, PAIRS.c.bucket, PAIRS.c.target)
ACTUALS = archive_table(
    "oep_price_actuals",
    Column("area", String(AREA_LENGTH), primary_key=True),
    Column("target", ArchiveInstant(fixed=False), primary_key=True),
    Column("price", Double, nullable=False),
    Column("version", ARCHIVE_ID, ForeignKey(PRICE_VERSIONS.c.id), nullable=False),
)


def price_decision_columns():
    """Retain the same daily assessment contract for each independently scoped source pair."""
    return (
        Column("area", String(AREA_LENGTH), primary_key=True),
        Column("bucket", Integer, primary_key=True),
        Column("day", String(10), primary_key=True),
        Column("preferred", String(SOURCE_ID_LENGTH), nullable=False),
        Column("challenger", String(SOURCE_ID_LENGTH)),
        Column("streak", Integer, nullable=False),
        Column("primary_mae", Double),
        Column("alternative_mae", Double),
        Column("hours", Integer, nullable=False),
        Column("days", Integer, nullable=False),
        Column("reason", String(REASON_LENGTH), nullable=False),
    )


DECISIONS = archive_table("oep_price_decisions", *price_decision_columns())

COMPARISON_PAIRS = archive_table(
    "oep_price_comparison_pairs",
    *price_pair_columns(),
    Column("primary_source", String(SOURCE_ID_LENGTH), primary_key=True),
    Column("alternative_source", String(SOURCE_ID_LENGTH), primary_key=True),
)
Index(
    "oep_comparison_targets",
    COMPARISON_PAIRS.c.area,
    COMPARISON_PAIRS.c.primary_source,
    COMPARISON_PAIRS.c.alternative_source,
    COMPARISON_PAIRS.c.bucket,
    COMPARISON_PAIRS.c.target,
)
COMPARISON_DECISIONS = archive_table(
    "oep_price_comparison_decisions",
    *price_decision_columns(),
    Column("primary_source", String(SOURCE_ID_LENGTH), primary_key=True),
    Column("alternative_source", String(SOURCE_ID_LENGTH), primary_key=True),
)
Index(
    "oep_comparison_latest",
    COMPARISON_DECISIONS.c.area,
    COMPARISON_DECISIONS.c.primary_source,
    COMPARISON_DECISIONS.c.alternative_source,
    COMPARISON_DECISIONS.c.bucket,
    COMPARISON_DECISIONS.c.day,
)
SELECTION_TABLES = (
    PRICE_VERSIONS,
    PAIRS,
    ACTUALS,
    DECISIONS,
    COMPARISON_PAIRS,
    COMPARISON_DECISIONS,
)

DOCUMENTS = archive_table(
    "oep_documents",
    Column("id", ARCHIVE_ID, primary_key=True, autoincrement=False),
    Column("namespace", text_key(IDENTITY_LENGTH), nullable=False),
    Column("name", text_key(IDENTITY_LENGTH), nullable=False),
    Column("payload", LargeBinary().with_variant(LONGBLOB(), "mysql", "mariadb"), nullable=False),
    Column("encoding", SmallInteger, nullable=False, server_default="0"),
    CheckConstraint("encoding IN (0, 1)", name="oep_document_encoding"),
    UniqueConstraint("namespace", "name"),
)

DOCUMENT_METADATA = archive_table(
    "oep_document_metadata",
    Column(
        "document_id", ARCHIVE_ID, ForeignKey(DOCUMENTS.c.id, ondelete="CASCADE"), primary_key=True
    ),
    Column("created_at", ArchiveInstant(), nullable=False),
    Column("identity", ArchiveDigest()),
    Column("kind", String(AREA_LENGTH)),
)
Index(
    "oep_document_expiry",
    DOCUMENT_METADATA.c.kind,
    DOCUMENT_METADATA.c.created_at,
    DOCUMENT_METADATA.c.document_id,
)
Index("oep_document_family", DOCUMENT_METADATA.c.identity)

DOCUMENT_LINK_OWNERS = archive_table(
    "oep_document_link_owners",
    Column("id", ARCHIVE_ID, primary_key=True, autoincrement=False),
    Column("document_id", ARCHIVE_ID, ForeignKey(DOCUMENTS.c.id), unique=True),
    Column("value_id", ARCHIVE_ID, ForeignKey(VALUES.c.id), unique=True),
    CheckConstraint(
        "(document_id IS NULL AND value_id IS NOT NULL) OR (document_id IS NOT NULL AND value_id IS NULL)",
        name="oep_one_document_link_owner",
    ),
)
DOCUMENT_LINK_TARGETS = archive_table(
    "oep_document_link_targets",
    Column("id", ARCHIVE_ID, primary_key=True, autoincrement=False),
    Column("target_hash", ArchiveDigest(), nullable=False, unique=True),
)
DOCUMENT_LINKS = archive_table(
    "oep_document_links",
    Column("owner_id", ARCHIVE_ID, ForeignKey(DOCUMENT_LINK_OWNERS.c.id), primary_key=True),
    Column("target_id", ARCHIVE_ID, ForeignKey(DOCUMENT_LINK_TARGETS.c.id), primary_key=True),
)
DOCUMENT_LINKS.dialect_options["sqlite"]["with_rowid"] = False
Index("oep_document_incoming", DOCUMENT_LINKS.c.target_id, DOCUMENT_LINKS.c.owner_id)

FORECAST_BLOCKS = archive_table(
    "oep_forecast_blocks",
    Column("id", ARCHIVE_ID, primary_key=True, autoincrement=False),
    Column("digest", ArchiveDigest(), nullable=False, unique=True),
    Column("full_bucket", BigInteger, index=True),
    Column("payload", LargeBinary().with_variant(LONGBLOB(), "mysql", "mariadb"), nullable=False),
    Column("encoding", SmallInteger, nullable=False, server_default="0"),
    CheckConstraint("encoding IN (0, 1)", name="oep_forecast_block_encoding"),
)

FORECAST_BLOCK_LINKS = archive_table(
    "oep_forecast_block_links",
    Column(
        "document_id",
        ARCHIVE_ID,
        ForeignKey(DOCUMENTS.c.id, ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("block_id", ARCHIVE_ID, ForeignKey(FORECAST_BLOCKS.c.id), primary_key=True),
)
FORECAST_BLOCK_LINKS.dialect_options["sqlite"]["with_rowid"] = False
Index("oep_forecast_block_owners", FORECAST_BLOCK_LINKS.c.block_id)
SCHEMA.remove(FORECAST_BLOCK_LINKS)

FORECAST_BLOCK_SETS = archive_table(
    "oep_forecast_block_sets",
    Column("id", ARCHIVE_ID, primary_key=True, autoincrement=False),
    Column("digest", ArchiveDigest(), nullable=False, unique=True),
)
FORECAST_BLOCK_SET_MEMBERS = archive_table(
    "oep_forecast_block_set_members",
    Column(
        "set_id",
        ARCHIVE_ID,
        ForeignKey(FORECAST_BLOCK_SETS.c.id, ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("block_id", ARCHIVE_ID, ForeignKey(FORECAST_BLOCKS.c.id), primary_key=True),
)
FORECAST_BLOCK_SET_MEMBERS.dialect_options["sqlite"]["with_rowid"] = False
Index("oep_forecast_block_set_member_reverse", FORECAST_BLOCK_SET_MEMBERS.c.block_id)

DOCUMENT_FORECAST_BLOCK_SETS = archive_table(
    "oep_document_forecast_block_sets",
    Column(
        "document_id",
        ARCHIVE_ID,
        ForeignKey(DOCUMENTS.c.id, ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    ),
    Column("set_id", ARCHIVE_ID, ForeignKey(FORECAST_BLOCK_SETS.c.id), nullable=False, index=True),
)

FORECAST_BLOCK_SET_TABLES = (
    FORECAST_BLOCK_SETS,
    FORECAST_BLOCK_SET_MEMBERS,
    DOCUMENT_FORECAST_BLOCK_SETS,
)

ACTIVATIONS = archive_table(
    "oep_plan_activations",
    Column("id", ARCHIVE_ID, primary_key=True, autoincrement=False),
    Column("activated_at", ArchiveInstant(), nullable=False, unique=True),
    Column("plan_id", ARCHIVE_ID, ForeignKey(PLANS.c.plan_id)),
    Column("enabled", Integer, nullable=False, server_default="1"),
    Column("context_hash", ArchiveDigest(), nullable=False, default=""),
)
ACTIVATION_CONTEXTS = archive_table(
    "oep_activation_contexts",
    Column(
        "activation_id",
        ARCHIVE_ID,
        ForeignKey(ACTIVATIONS.c.id),
        primary_key=True,
    ),
    Column("plan_id", ARCHIVE_ID, ForeignKey(PLAN_CONTEXTS.c.plan_id), nullable=False),
)
SETTLEMENT_FRAMES = archive_table(
    "oep_settlement_frames",
    Column("id", ARCHIVE_ID, primary_key=True, autoincrement=False),
    Column("start", ArchiveInstant(), nullable=False, unique=True),
    Column("end", ArchiveInstant(), nullable=False),
    Column("payload", LargeBinary().with_variant(LONGBLOB(), "mysql", "mariadb"), nullable=False),
    Column("encoding", SmallInteger, nullable=False, server_default="0"),
    CheckConstraint("encoding IN (0, 1)"),
)
SETTLEMENT_EVALUATIONS = archive_table(
    "oep_settlement_evaluations",
    Column("revision", ArchiveDigest(), primary_key=True),
    Column("frame_id", ARCHIVE_ID, ForeignKey(SETTLEMENT_FRAMES.c.id), primary_key=True),
    Column("payload", LargeBinary().with_variant(LONGBLOB(), "mysql", "mariadb"), nullable=False),
    Column("encoding", SmallInteger, nullable=False, server_default="0"),
    CheckConstraint("encoding IN (0, 1)"),
    *(
        Column(f"{scenario}_{key}", Double, nullable=False)
        for scenario in ("actual", "reference")
        for key in (
            "purchase",
            "sale",
            "bonus",
            "grid_cash",
            "wear",
            "inventory_change",
            "economic_cost",
            "import_kwh",
            "export_kwh",
        )
    ),
    Column("savings", Double, nullable=False),
    Column("avoided_import_kwh", Double, nullable=False),
    Column("estimated", Integer, nullable=False),
    Column("duration_h", Double, nullable=False),
)
Index("oep_settlement_evaluation_frame", SETTLEMENT_EVALUATIONS.c.frame_id)
SETTLEMENT_STATE = archive_table(
    "oep_settlement_state",
    Column("revision", ArchiveDigest(), primary_key=True),
    Column("payload", LargeBinary().with_variant(LONGBLOB(), "mysql", "mariadb"), nullable=False),
    Column("encoding", SmallInteger, nullable=False, server_default="0"),
    CheckConstraint("encoding IN (0, 1)"),
)
SAVINGS_DAYS = archive_table(
    "oep_savings_days",
    Column("id", ARCHIVE_ID, primary_key=True, autoincrement=False),
    Column("start", ArchiveInstant(), nullable=False, unique=True),
    Column("end", ArchiveInstant(), nullable=False),
    Column("day", String(10), nullable=False),
    Column("timezone", String(IDENTITY_LENGTH), nullable=False),
    Column("currency", String(AREA_LENGTH), nullable=False),
    Column("market_area", String(AREA_LENGTH), nullable=False),
    Column("finalized_at", ArchiveInstant()),
    Column("payload", LargeBinary().with_variant(LONGBLOB(), "mysql", "mariadb"), nullable=False),
    Column("encoding", SmallInteger, nullable=False, server_default="0"),
    CheckConstraint("encoding IN (0, 1)"),
    Column("payload_hash", ArchiveDigest(), nullable=False),
    *(
        Column(f"{scenario}_{key}", Double)
        for scenario in ("actual", "reference", "without_battery")
        for key in (
            "purchase",
            "sale",
            "bonus",
            "grid_cash",
            "wear",
            "inventory_change",
            "economic_cost",
            "import_kwh",
            "export_kwh",
            "coverage_seconds",
        )
    ),
    Column("savings", Double),
    Column("avoided_import_kwh", Double),
    Column("comparison_seconds", Double, nullable=False),
    Column("battery_savings", Double),
    Column("battery_comparison_seconds", Double, nullable=False),
    Column("self_consumption_savings", Double),
    Column("self_consumption_comparison_seconds", Double, nullable=False),
)
Index("oep_savings_day_finalization", SAVINGS_DAYS.c.finalized_at, SAVINGS_DAYS.c.start)
SAVINGS_CASH_DAYS = archive_table(
    "oep_savings_cash_days",
    Column("day_id", ARCHIVE_ID, ForeignKey(SAVINGS_DAYS.c.id), primary_key=True),
    Column("end", ArchiveInstant(), nullable=False),
    Column("day", String(10), nullable=False),
    Column("currency", String(AREA_LENGTH), nullable=False),
    Column("policy", String(VERSION_LENGTH), nullable=False),
    Column("actual_cost", Double),
    Column("without_battery_cost", Double),
    Column("savings", Double),
    Column("coverage_seconds", Double, nullable=False),
    Column("estimated_seconds", Double, nullable=False),
)
SAVINGS_UNCAPPED_DAYS = archive_table(
    "oep_savings_uncapped_days",
    Column(
        "day_id",
        ARCHIVE_ID,
        ForeignKey(SAVINGS_DAYS.c.id, ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("end", ArchiveInstant(), nullable=False),
    Column("day", String(10), nullable=False),
    Column("currency", String(AREA_LENGTH), nullable=False),
    Column("actual_cost", Double),
    Column("without_battery_cost", Double),
    Column("savings", Double),
    Column("coverage_seconds", Double, nullable=False),
    Column("estimated_seconds", Double, nullable=False),
    Column("actual_purchase", Double),
    Column("actual_sale", Double),
    Column("actual_bonus", Double),
    Column("without_battery_purchase", Double),
    Column("without_battery_sale", Double),
    Column("without_battery_bonus", Double),
)
PUBLISHED_PRICES = archive_table(
    "oep_published_prices",
    Column("area", String(AREA_LENGTH), primary_key=True),
    Column("currency", String(AREA_LENGTH), primary_key=True),
    Column("start", ArchiveInstant(), primary_key=True),
    Column("end", ArchiveInstant(), nullable=False),
    Column("received_at", ArchiveInstant(), nullable=False),
    Column("version", ARCHIVE_ID, ForeignKey(PRICE_VERSIONS.c.id), nullable=False),
    Column("price", Double, nullable=False),
)

PUBLISHED_EVENTS = archive_table(
    "oep_published_price_events",
    Column("sequence", Integer, primary_key=True, autoincrement=False),
    Column("area", String(AREA_LENGTH), nullable=False),
    Column("currency", String(AREA_LENGTH), nullable=False),
    Column("start", ArchiveInstant(), nullable=False),
    Column("version", ARCHIVE_ID, ForeignKey(PRICE_VERSIONS.c.id), nullable=False),
)
Index(
    "oep_published_event_area",
    PUBLISHED_EVENTS.c.area,
    PUBLISHED_EVENTS.c.currency,
    PUBLISHED_EVENTS.c.sequence,
)
