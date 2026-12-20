"""Transfer the latest detached financial candidate without blocking HiGHS callbacks."""

from threading import Condition, Lock, Thread


class CandidateMailbox:
    """Let one sender thread drain a bounded latest-candidate slot."""

    def __init__(self, sender):
        """Own one connection and serialize checkpoint and ordinary worker messages."""
        self.sender = sender
        self.condition = Condition()
        self.send_lock = Lock()
        self.pending = None
        self.closed = False
        self.thread = Thread(target=self._drain, daemon=True)

    def __enter__(self):
        """Start the checkpoint sender before the first financial callback."""
        self.thread.start()
        return self

    def __exit__(self, *_):
        """Wake the sender and release the child end of the pipe."""
        with self.condition:
            self.closed = True
            self.condition.notify()
        self.thread.join()
        self.sender.close()

    def offer(self, candidate):
        """Replace an unsent candidate with its improvement without waiting for pipe IO."""
        with self.condition:
            self.pending = candidate
            self.condition.notify()

    def send(self, message):
        """Serialize the wire stream without allowing a closed parent to affect the solve."""
        with self.send_lock:
            try:
                self.sender.send(message)
            except OSError:
                pass

    def _drain(self):
        """Send each available latest checkpoint, preserving complete message boundaries."""
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.pending is not None or self.closed)
                if self.pending is None:
                    return
                candidate, self.pending = self.pending, None
            self.send(candidate)
