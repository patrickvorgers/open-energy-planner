"""Pure checks for appliance start visibility and single-use attempt authority."""

from dataclasses import dataclass
from datetime import datetime

from open_energy_planner.appliances.cycles.model import instant


@dataclass(frozen=True)
class StartAuthority:
    """The current plan and operating context for one start decision."""

    now: datetime | None
    enabled: bool
    plan: dict | None

    def owns(self, task):
        """Require the same plan that published this task's scheduled start."""
        return task["plan_id"] == self.plan["plan_id"]

    @property
    def valid_until(self):
        """Read the exclusive end of the current plan in UTC."""
        return instant(self.plan["valid_until"])

    def due_window(self, task, start):
        """Return the scheduled start and plan end only within the active window."""
        if not self.owns(task):
            return None
        valid_until = self.valid_until
        if start <= self.now < valid_until:
            return start, valid_until
        return None

    def expires(self, attempt):
        """Bound the effective lease by the attempt and its active plan."""
        return min(instant(attempt["expires_at"]), self.valid_until)

    def allows_until(self, deadline):
        """Check the worker response against the original lease and current plan end."""
        return self.now < min(deadline, self.valid_until)


def pending_attempt(task):
    """Return the unclaimed lease, excluding tasks already superseded by evidence."""
    if not task or task["status"] == "execution_observed":
        return None
    attempt = task["attempt"]
    if attempt and attempt["status"] == "requested":
        return attempt
    return None


def published_request(task, authority):
    """Expose the original lease only while its current plan still authorizes it."""
    if not authority.now or not authority.enabled or not authority.plan:
        return None
    attempt = pending_attempt(task)
    if attempt is None or not authority.owns(task):
        return None
    if authority.now >= authority.expires(attempt):
        return None
    return {
        "task_id": task["id"],
        "attempt_id": attempt["id"],
        "expires_at": attempt["expires_at"],
    }
