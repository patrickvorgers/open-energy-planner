"""Publish Home Assistant events from already admitted appliance state."""

from dataclasses import dataclass

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util

from .const import DOMAIN, projection_id
from .protocol import timestamp


@dataclass(frozen=True, kw_only=True)
class ApplianceEvents:
    """Publish notices and correlate device events with admitted appliance attempts."""

    hass: HomeAssistant
    device: dr.DeviceEntry | None
    identity: str

    @classmethod
    def for_device(cls, coordinator, identity):
        """Resolve the current grouped device before applying task transitions."""
        entry = coordinator.entry
        device = dr.async_get(coordinator.hass).async_get_device_by_identifier(
            (DOMAIN, projection_id(entry) + "_" + identity), entry.entry_id
        )
        return cls(hass=coordinator.hass, device=device, identity=identity)

    def publish(self, row, previous, *, expiry_event_pending):
        """Publish cancellation, current request and expiry effects in that order."""
        task, previous_task = row.get("task"), previous.get("task")
        if self.device:
            self._publish_cancellation(task, previous_task)
            self._publish_request(row.get("request"))
        return self._publish_start_expiry(task, previous_task, expiry_event_pending)

    def _publish_cancellation(self, task, previous_task):
        """Require a cancellation edge for the exact prior task."""
        if not task or not previous_task or task["status"] != "cancelled":
            return
        if previous_task["id"] != task["id"] or previous_task["status"] == "cancelled":
            return
        self.hass.bus.async_fire(
            DOMAIN + "_appliance_cancelled",
            {
                "device_id": self.device.id,
                "task_id": task["id"],
                "attempt_id": (task.get("attempt") or {}).get("id"),
                "previous_status": previous_task["status"],
            },
        )

    def _publish_request(self, request):
        """Publish only a request whose own attempt window is still open."""
        if request and dt_util.utcnow() < timestamp(request["expires_at"]):
            self.hass.bus.async_fire(
                DOMAIN + "_appliance_request", {"device_id": self.device.id, **request}
            )

    def _publish_start_expiry(self, task, previous_task, event_pending):
        """Notify once per expired attempt and report whether its device event is pending."""
        current = _expiry_attempt(task)
        previous = _expiry_attempt(previous_task)
        notification_id = DOMAIN + ".appliance." + self.identity
        if current is None:
            if previous is not None and task:
                persistent_notification.async_dismiss(self.hass, notification_id)
            return False
        if current != previous:
            persistent_notification.async_create(
                self.hass,
                "The appliance start was not confirmed. Verify physical execution or confirm cancellation before retrying.",
                title="Open Energy Planner: Start not confirmed",
                notification_id=notification_id,
            )
        elif not event_pending:
            return False
        if not self.device:
            return True

        self.hass.bus.async_fire(
            DOMAIN + "_appliance_expired",
            {
                "device_id": self.device.id,
                "task_id": current[0],
                "attempt_id": current[1],
            },
        )
        return False


def _expiry_attempt(task):
    """Identify the admitted expired attempt within an appliance projection."""
    if task and task["status"] == "start_not_confirmed":
        return task["id"], task["attempt"]["id"]
    return None
