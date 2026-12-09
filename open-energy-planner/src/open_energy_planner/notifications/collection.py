"""Collect module-owned current problems without knowing their causes or recovery rules."""

import logging
from collections.abc import Callable
from dataclasses import dataclass

from .model import NoticeText, Notification

_LOGGER = logging.getLogger(__name__)
ReadNotices = Callable[[], tuple[Notification, ...] | None]
ExplainCause = Callable[[str, str | None], NoticeText | None]


@dataclass(frozen=True)
class Source:
    """Bind one module's synchronous read and optional propagated-cause explanation."""

    owner: str
    read: ReadNotices
    explain: ExplainCause | None = None
    fallback: bool = False


class NotificationCenter:
    """Own startup registration and a disposable last-known cache for source failures.

    Sources run synchronously in one event-loop turn. They read existing state and
    must not refresh inputs, perform network requests or mutate product data.
    Successful empty reads confirm recovery. Unknown or failed reads retain that
    source's previous notices as stale. No inbox, dismissal or database is owned here.
    Authoritative sources take precedence over dependent fallback explanations
    sharing the same cause key, independently of registration order.
    """

    def __init__(self):
        """Start without module assumptions, cached notices or persistent history."""
        self._sources: dict[str, Source] = {}
        self._last: dict[str, tuple[Notification, ...]] = {}
        self._failed: set[tuple[str, str]] = set()
        self._started = False

    def register(
        self, owner: str, read: ReadNotices, *, explain: ExplainCause | None = None, fallback=False
    ):
        """Connect a unique module during app construction, before any collection."""
        if self._started:
            raise RuntimeError("Notification sources must be registered before reads")
        if not isinstance(owner, str) or not owner.strip() or owner in self._sources:
            raise ValueError("Notification source ownership must be unique")
        if not callable(read) or (explain is not None and not callable(explain)):
            raise TypeError("Notification sources and explanations must be callable")
        self._sources[owner] = Source(owner, read, explain, bool(fallback))

    def _ordered(self):
        """Let domain owners claim a cause before dependent generic fallbacks."""
        return sorted(self._sources.values(), key=lambda source: source.fallback)

    def _attempt_source(self, identity, action, *arguments):
        """Isolate each registered callback and log its first failure without private values."""
        try:
            return action(*arguments), True
        except Exception as error:
            if identity not in self._failed:
                self._failed.add(identity)
                traceback = (
                    RuntimeError,
                    RuntimeError("Notification source unavailable"),
                    error.__traceback__,
                )
                _LOGGER.exception(
                    "Notification source %s failed (%s)",
                    identity[0],
                    type(error).__name__,
                    exc_info=traceback,
                )
            return None, False

    def explain(self, reason: str, detail: str | None = None) -> NoticeText | None:
        """Delegate a propagated cause to its owner without a central code registry."""
        for source in self._ordered():
            if source.explain is None:
                continue
            identity = source.owner, "explain"
            text, succeeded = self._attempt_source(
                identity, _read_source_explanation, source.explain, reason, detail
            )
            if succeeded:
                self._failed.discard(identity)
            if text is not None:
                return text
        return None

    def document(self) -> dict:
        """Read every source, deduplicate cause keys and retain failed-source evidence."""
        self._started = True
        notices = {}
        unavailable = []
        for source in self._ordered():
            identity = source.owner, "read"
            current, _succeeded = self._attempt_source(identity, _read_source_notices, source)
            stale = current is None
            if stale:
                unavailable.append(source.owner)
            else:
                self._last[source.owner] = current
                self._failed.discard(identity)
            for notice in self._last.get(source.owner, ()):
                notices.setdefault(
                    notice.key,
                    notice.document(source.owner, stale=stale, fallback=source.fallback),
                )
        return {"notifications": list(notices.values()), "unavailable_sources": unavailable}


def _read_source_explanation(explain, reason, detail):
    """Treat an invalid explanation as a source failure before consulting the next owner."""
    text = explain(reason, detail)
    if text is not None and not isinstance(text, NoticeText):
        raise TypeError("Invalid notification explanation")
    return text


def _read_source_notices(source):
    """Accept only a complete owner read with unique, validated notices."""
    current = source.read()
    if current is None:
        return None
    notices = tuple(current)
    if any(not isinstance(notice, Notification) for notice in notices):
        raise TypeError("Invalid notification source result")
    if len({notice.key for notice in notices}) != len(notices):
        raise ValueError("Duplicate notification keys in a source")
    return notices
