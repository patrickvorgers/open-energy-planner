"""Share active problem presentation without owning domain decisions or durable state."""

from dataclasses import asdict, dataclass
from datetime import datetime
from enum import StrEnum

# Match JavaScript's Number.MAX_SAFE_INTEGER at the JSON boundary.
MAX_NOTIFICATION_LIFETIME_MINUTES = 2**53 - 1


def _non_blank_text(value):
    """Return whether the value is a string containing non-whitespace text."""
    return isinstance(value, str) and bool(value.strip())


def _validate_recovery_action(label, path):
    """Require an optional recovery label and its installation-local path together.

    Raises:
        ValueError: The pair is incomplete, the label is blank, or the path
            lacks a single leading slash or contains a backslash.
    """
    if (label is None) != (path is None):
        raise ValueError("A recovery action needs both label and destination")
    if path is None:
        return
    if not _non_blank_text(label) or not _is_installation_path(path):
        raise ValueError("A recovery action must stay in the current installation")


def _is_installation_path(path):
    """Recognize only the recovery path syntax accepted by this wire contract."""
    if not isinstance(path, str) or not path.startswith("/"):
        return False
    return not path.startswith("//") and "\\" not in path


class Severity(StrEnum):
    """Describe importance independently of which operations a problem blocks."""

    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class Lifecycle(StrEnum):
    """Retain problems during recovery. A successful source omission confirms resolution."""

    ACTIVE = "active"
    RECOVERING = "recovering"
    RECOVERED = "recovered"


@dataclass(frozen=True)
class NoticeText:
    """Keep a module's factual explanation and optional recovery destination together."""

    title: str
    message: str
    action_label: str | None = None
    action_path: str | None = None
    level: Severity = Severity.WARNING
    expired_at: datetime | None = None

    def __post_init__(self):
        """Reject invalid provider output before it can replace last-known evidence."""
        if not all(map(_non_blank_text, (self.title, self.message))):
            raise ValueError("A notification needs a title and explanation")
        object.__setattr__(self, "level", Severity(self.level))
        _validate_recovery_action(self.action_label, self.action_path)
        if self.expired_at is not None and (
            not isinstance(self.expired_at, datetime) or self.expired_at.utcoffset() is None
        ):
            raise ValueError("A notification expiry must include its timezone")


@dataclass(frozen=True)
class Notification:
    """Describe one current cause, retaining its key while its operation recovers.

    ``key`` identifies the cause and affected resource, never its wording or read time.
    ``blocks`` names affected operations without changing their admission policy.
    ``since`` is an optional timezone-aware start of the current process-local episode.
    ``detail`` is authenticated diagnostic data and must not contain credentials.
    ``auto_clear_minutes`` describes the source-owned lifetime of a temporary notice.
    Resolution is absence from a successful complete source read, never a dismissal.
    """

    key: str
    code: str
    text: NoticeText
    state: Lifecycle = Lifecycle.ACTIVE
    blocks: tuple[str, ...] = ()
    since: datetime | None = None
    detail: str | None = None
    auto_clear_minutes: int | None = None
    recovered_at: datetime | None = None
    acknowledged: bool = False

    def __post_init__(self):
        """Validate the module-to-collector boundary without interpreting domain codes."""
        if not all(map(_non_blank_text, (self.key, self.code))):
            raise ValueError("A notification needs a stable key and cause code")
        if not isinstance(self.text, NoticeText):
            raise TypeError("A notification needs validated presentation text")
        object.__setattr__(self, "state", Lifecycle(self.state))
        if not isinstance(self.blocks, tuple) or not all(map(_non_blank_text, self.blocks)):
            raise ValueError("Blocked operations must be explicit identifiers")
        self._validate_optional_evidence()

    def _validate_optional_evidence(self):
        """Allow an aware start time, diagnostic text and a safe whole-minute lifetime.

        Raises:
            ValueError: The start is not timezone-aware or the lifetime is not
                a positive integer within the JSON safe range.
            TypeError: Diagnostic details are present but are not text.
        """
        _validate_start_time(self.since)
        _validate_start_time(self.recovered_at)
        if self.recovered_at is not None and (self.since is None or self.recovered_at < self.since):
            raise ValueError("Recovery requires an earlier start time")
        if self.detail is not None and not isinstance(self.detail, str):
            raise TypeError("Notification details must be text")
        _validate_lifetime(self.auto_clear_minutes)

    def document(self, owner: str, *, stale: bool = False, fallback: bool = False) -> dict:
        """Serialize display fields and ownership without exposing executable actions."""
        text = asdict(self.text)
        expired_at = text.pop("expired_at")
        # Older open tabs accept active/recovering. The recovery timestamp carries the new state.
        wire_state = Lifecycle.ACTIVE if self.state is Lifecycle.RECOVERED else self.state
        return {
            **text,
            **({"expired_at": expired_at.isoformat()} if expired_at is not None else {}),
            "key": self.key,
            "owner": owner,
            "code": self.code,
            "state": wire_state.value,
            "blocks": list(self.blocks),
            "since": self.since.isoformat() if self.since else None,
            "detail": self.detail,
            "stale": stale,
            "fallback": fallback,
            **({"recovered_at": self.recovered_at.isoformat()} if self.recovered_at else {}),
            **({"acknowledged": True} if self.acknowledged else {}),
            **({"auto_clear_minutes": self.auto_clear_minutes} if self.auto_clear_minutes else {}),
        }


def _validate_start_time(since):
    """Require an aware datetime for an optional episode start."""
    if since is None:
        return
    if not isinstance(since, datetime) or since.utcoffset() is None:
        raise ValueError("A notification start must include its timezone")


def _validate_lifetime(minutes):
    """Keep durations as positive whole minutes representable on both sides of JSON."""
    if minutes is None:
        return
    if type(minutes) is not int or not 0 < minutes <= MAX_NOTIFICATION_LIFETIME_MINUTES:
        raise ValueError(
            "A temporary notification needs a positive whole-minute lifetime within the JSON safe-integer range"
        )
