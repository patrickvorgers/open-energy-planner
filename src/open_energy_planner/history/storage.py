"""Own source-bound history checkpoints and transient Recorder evidence."""

import hashlib
import json
from contextlib import contextmanager
from threading import RLock

from open_energy_planner.storage.adapters.payloads import pack_binary_payload, unpack_binary_payload


def history_version(document):
    """Preserve the existing immutable Solar history digest and JSON representation."""
    return hashlib.sha256(json.dumps(document, default=str, sort_keys=True).encode()).hexdigest()


class HistoryArchive:
    """Borrow demand documents for immutable chunks and atomic source-checkpoint updates."""

    def __init__(self, documents):
        """Reuse the app-owned namespace and serialize its history-import writes."""
        self.documents = documents
        self._writes = RLock()

    @contextmanager
    def transaction(self):
        """Keep an accepted chunk and its current pointer in one serialized transaction."""
        with self._writes, self.documents.transaction():
            yield

    def archive(self, kind, reference, document):
        """Retain original evidence and reject a conflicting immutable identity."""
        with self.transaction():
            target = f"{kind}-{reference}.json"
            if self.documents.exists(target):
                if self.documents.read(target) != document:
                    raise ValueError("History evidence archive mismatch")
            else:
                self.documents.write(target, document)


class WorkingHistoryDocuments:
    """Hold only current and accepted history cohorts in memory for the live Recorder path."""

    def __init__(self):
        """Start without cached HA measurements after each app restart."""
        self.values = {}

    @contextmanager
    def transaction(self):
        """Roll back document publication on failure, keeping the prior immutable values."""
        previous = self.values.copy()
        try:
            yield
        except BaseException:
            self.values = previous
            raise

    def exists(self, name):
        """Check whether the current working set contains the named document."""
        return name in self.values

    def read(self, name):
        """Return a working document whose owner must treat its content as immutable."""
        try:
            value = self.values[name]
        except KeyError:
            raise FileNotFoundError("Working history document is missing") from None
        if name.startswith("history-import-chunk-"):
            encoding, payload = value
            return json.loads(unpack_binary_payload(encoding, payload))
        return value

    def write(self, name, value):
        """Publish a new working value. The caller owns the source transaction."""
        if name.startswith("history-import-chunk-"):
            value = pack_binary_payload(
                json.dumps(value, separators=(",", ":"), allow_nan=False).encode("utf-8")
            )
        self.values[name] = value

    def delete(self, name):
        """Clear a retained cohort pointer when Recorder provides no usable evidence."""
        self.values.pop(name, None)

    def _pointer_roots(self, allowed_pointers):
        """Collect retained pointer documents and the raw references they own."""
        pointers = {}
        roots = set()
        for name, value in self.values.items():
            if allowed_pointers is not None and name not in allowed_pointers:
                continue
            if name.startswith(("history-import-current-", "history-import-quarantine-")):
                pointers[name] = value
                if isinstance(value, str):
                    roots.add(value)
            elif name.startswith(("household-history-cohort-", "consumer-history-cohort-")):
                pointers[name] = value
                roots.update(value.values())
        return pointers, roots

    def _referenced_pointers(self, roots):
        """Keep manifests, chunks and faults reachable from accepted references."""
        pointers = {}
        for reference in roots:
            manifest = f"history-import-{reference}.json"
            if manifest in self.values:
                state = self.values[manifest]
                pointers[manifest] = state
                for chunk in state["chunks"]:
                    name = f"history-import-chunk-{chunk['reference']}.json"
                    pointers[name] = self.values[name]
            fault = f"history-import-fault-{reference}.json"
            if fault in self.values:
                pointers[fault] = self.values[fault]
        return pointers

    def retain_current(self, allowed_pointers=None):
        """Discard superseded raw chunks unless an accepted cohort still references them."""
        pointers, roots = self._pointer_roots(allowed_pointers)
        pointers.update(self._referenced_pointers(roots))
        self.values = pointers
