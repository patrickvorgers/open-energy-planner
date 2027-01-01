"""Set up an authenticated Home Assistant config entry after its modules are loaded."""

from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .appliances import register_services
from .client import LocalClient
from .connection_lifecycle import discard_old_registry
from .const import PLATFORMS, projection_id
from .coordinator import PlanCoordinator
from .ev_services import register_services as register_ev_services
from .subentries import register_group_recovery, retire_empty_groups
from .supervisor import register
from .supervisor.marketplace import start as start_marketplace_updates


async def setup_entry(hass, entry):
    """Load integration intent, register virtual entities and start authenticated app synchronization."""

    register(hass)

    if "projection_id" in entry.data:
        discard_old_registry(hass, entry, keep=f"{projection_id(entry)}_")

    client = LocalClient(
        async_get_clientsession(hass),
        entry.data["url"],
        entry.data["token"],
        entry.data.get("fingerprint"),
        expected_instance_id=entry.unique_id,
    )
    coordinator = PlanCoordinator(hass, entry, client)
    entry.runtime_data = coordinator

    register_services(hass)

    register_ev_services(hass)
    await coordinator.load()
    await coordinator.sync()

    registry = er.async_get(hass)
    for registered in er.async_entries_for_config_entry(registry, entry.entry_id):
        if (
            registered.domain == "datetime"
            and registered.platform == "open_energy_planner"
            and registered.unique_id.startswith(entry.entry_id + "_consumer_")
            and registered.unique_id.endswith("_finish_before")
        ):
            # Retire the combined control. Its app-owned deadline remains available to the compact inputs.
            registry.async_remove(registered.entity_id)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    retire_empty_groups(coordinator)
    register_group_recovery(coordinator)
    start_marketplace_updates(hass, entry)
    coordinator.start()
    return True
