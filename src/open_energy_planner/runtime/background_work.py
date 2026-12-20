"""Coordinate optional background work with the foreground planning round."""

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from threading import Event


@dataclass(frozen=True)
class WorkProgress:
    """Report accepted work in the domain's own units, or an unknown total during discovery."""

    completed: int = 0
    total: int | None = None

    @property
    def complete(self):
        """Only a known and fully processed backlog is complete."""
        return self.total is not None and self.completed == self.total


class BackgroundWork:
    """Admit one optional bounded unit at a time without delaying a planning submission."""

    def __init__(self):
        """Initialize an idle coordinator and a thread-safe checkpoint signal."""
        self.planning = Event()
        self._active = False
        self.progress = {}
        self._progress_readers = {}

    def report(self, owner, completed=0, total=None):
        """Accept current domain-owned counts on the event loop."""
        self.progress[owner] = WorkProgress(completed, total)

    def register_progress(self, owner, read):
        """Allow a domain to project counters from its changing checkpoint boundaries."""
        self._progress_readers[owner] = read

    def progress_for(self, owner):
        """Prefer the domain's current checkpoint projection to a recorded update."""
        reader = self._progress_readers.get(owner)
        return WorkProgress(*reader()) if reader else self.progress.get(owner, WorkProgress())

    @contextmanager
    def slot(self, *, required=False):
        """Allow essential inputs immediately and defer optional work while planning or occupied."""
        if required:
            yield True
            return
        if self.planning.is_set() or self._active:
            yield False
            return
        self._active = True
        try:
            yield True
        finally:
            self._active = False


def background_slot(live, *, required=False):
    """Keep synthetic or independently tested domains free of Home Assistant work admission."""
    return live.background_work.slot(required=required) if live else nullcontext(True)


class CheckpointStop:
    """Latch cooperative planning interruption independently of permanent worker shutdown."""

    def __init__(self, shutdown, planning):
        """Read thread-safe events across the numerical worker boundary."""
        self.shutdown = shutdown
        self.planning = planning
        self.interrupted = False

    def is_set(self):
        """Stop before the next durable subtask when foreground planning needs priority."""
        if self.planning is not None and self.planning.is_set():
            self.interrupted = True
        return self.shutdown.is_set() or self.interrupted
