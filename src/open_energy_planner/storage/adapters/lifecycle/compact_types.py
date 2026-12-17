"""Store typed archive identities and instants without expanding their Python contracts."""

from datetime import UTC, datetime, timedelta
from re import fullmatch

from sqlalchemy import BigInteger, LargeBinary, String
from sqlalchemy.dialects.mysql import VARBINARY
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.functions import FunctionElement
from sqlalchemy.types import TypeDecorator

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MICROSECONDS_PER_SECOND = 1_000_000
MICROSECONDS_PER_DAY = 86_400 * MICROSECONDS_PER_SECOND


class ArchiveInstant(TypeDecorator):
    """Use a signed count of UTC microseconds with exact integer arithmetic."""

    impl = BigInteger
    cache_ok = True

    def __init__(self, *, fixed=True):
        """Keep the caller's established ISO fraction-width policy on reads."""
        super().__init__()
        self.fixed = fixed

    def process_bind_param(self, value, dialect):
        """Normalize an aware ISO instant without rounding or using a local timezone."""
        if value is None:
            return None
        instant = datetime.fromisoformat(value)
        if instant.utcoffset() is None:
            raise ValueError("Archive timestamp requires a timezone")
        delta = instant - EPOCH
        return (
            delta.days * MICROSECONDS_PER_DAY
            + delta.seconds * MICROSECONDS_PER_SECOND
            + delta.microseconds
        )

    def process_result_value(self, value, dialect):
        """Keep logical timestamp fields as UTC ISO strings for existing readers."""
        if value is None:
            return None
        return (EPOCH + timedelta(microseconds=value)).isoformat(
            timespec="microseconds" if self.fixed else "auto"
        )


class ArchiveDigest(TypeDecorator):
    """Store a full SHA-256 digest losslessly as 32 bytes."""

    impl = LargeBinary
    cache_ok = True

    def load_dialect_impl(self, dialect):
        """Use a bounded indexable binary string for MySQL-family indexes."""
        if dialect.name in {"mysql", "mariadb"}:
            return dialect.type_descriptor(VARBINARY(32))
        return dialect.type_descriptor(LargeBinary(32))

    def process_bind_param(self, value, dialect):
        """Preserve the explicitly empty sentinel and validate complete lowercase digests."""
        if value is None:
            return None
        if not value:
            return b""
        if not fullmatch(r"[a-f0-9]{64}", value):
            raise ValueError("Archive SHA-256 identity is invalid")
        return bytes.fromhex(value)

    def process_result_value(self, value, dialect):
        """Expose the exact original canonical hexadecimal identity to its caller."""
        return None if value is None else bytes(value).hex()


class PriceIdentity(ArchiveDigest):
    """Intern opaque legacy price identities and compact canonical SHA-256 values."""

    cache_ok = True

    def load_dialect_impl(self, dialect):
        """Bound the one dictionary index for every accepted UTF-8 price identity."""
        if dialect.name in {"mysql", "mariadb"}:
            return dialect.type_descriptor(VARBINARY(513))
        return dialect.type_descriptor(LargeBinary())

    def process_bind_param(self, value, dialect):
        """Distinguish a canonical digest from an exact historical external version."""
        if value is None:
            return None
        if fullmatch(r"[a-f0-9]{64}", value):
            return bytes.fromhex(value)
        encoded = value.encode("utf-8")
        return (b"00" if len(encoded) == 31 else b"1") + encoded

    def process_result_value(self, value, dialect):
        """Restore every original version without interpreting raw UTF-8 as a hash."""
        if value is None:
            return None
        data = bytes(value)
        if len(data) == 32:
            return data.hex()
        return data[2 if data.startswith(b"00") else 1 :].decode("utf-8")


class UtcCalendarDay(FunctionElement):
    """Group compact instants by UTC date without changing comparisons or stored types."""

    type = String(10)
    inherit_cache = True


def _utc_day_parts(element, compiler, **kwargs):
    """Return a compiled instant and a precise integral day offset."""
    value = compiler.process(next(iter(element.clauses)), **kwargs)
    return value, MICROSECONDS_PER_DAY


@compiles(UtcCalendarDay, "sqlite")
def _sqlite_day(element, compiler, **kwargs):
    """Use SQLite's integral division, rounding negative instants down before date conversion."""
    value, units = _utc_day_parts(element, compiler, **kwargs)
    offset = f"(CASE WHEN {value} < 0 THEN ({value} + 1) / {units} - 1 ELSE {value} / {units} END)"
    return f"date('1970-01-01', {offset} || ' days')"


@compiles(UtcCalendarDay, "postgresql")
def _postgresql_day(element, compiler, **kwargs):
    """Derive a UTC date without converting through a floating-point epoch timestamp."""
    value, units = _utc_day_parts(element, compiler, **kwargs)
    return f"to_char(DATE '1970-01-01' + CAST(FLOOR(CAST({value} AS NUMERIC) / {units}) AS INT), 'YYYY-MM-DD')"


@compiles(UtcCalendarDay, "mysql")
@compiles(UtcCalendarDay, "mariadb")
def _mysql_day(element, compiler, **kwargs):
    """Use exact decimal day division and keep the result independent of server timezone."""
    value, units = _utc_day_parts(element, compiler, **kwargs)
    return f"CAST(DATE_ADD(DATE '1970-01-01', INTERVAL FLOOR(CAST({value} AS DECIMAL(30, 12)) / {units}) DAY) AS CHAR)"
