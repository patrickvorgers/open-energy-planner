"""Thin Home Assistant entry point for the synthetic chain milestone."""

from .const import DOMAIN, PLATFORMS, projection_id


def _validate_config(config):
    """Validate Home Assistant configuration when loaded by Home Assistant."""
    from homeassistant.helpers import config_validation as cv

    return cv.config_entry_only_config_schema(DOMAIN)(config)


CONFIG_SCHEMA = _validate_config


async def async_setup(hass, config):
    """Register authenticated bootstrap before there is an installation config entry."""
    from .mcp_https import register as register_mcp_https
    from .supervisor import register

    register(hass)
    register_mcp_https(hass)
    return True


async def async_setup_entry(hass, entry):
    """Load integration intent, register virtual entities and start authenticated app synchronization."""
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    from .client import LocalClient
    from .coordinator import PlanCoordinator
    from .supervisor import register

    register(hass)

    if "projection_id" in entry.data:
        from .connection_lifecycle import discard_old_registry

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
    from .appliances import register_services

    register_services(hass)
    from .ev_services import register_services as register_ev_services

    register_ev_services(hass)
    await coordinator.load()
    await coordinator.sync()
    from homeassistant.helpers import entity_registry as er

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
    from .subentries import register_group_recovery, retire_empty_groups

    retire_empty_groups(coordinator)
    register_group_recovery(coordinator)
    from .supervisor.marketplace import start as start_marketplace_updates

    start_marketplace_updates(hass, entry)
    coordinator.start()
    return True


async def async_unload_entry(hass, entry):
    """Stop coordinator timers/persist intent, then unload the entry's entity platforms."""
    await entry.runtime_data.close()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass, entry):
    """Remove retained Home Assistant intent when the configuration entry is deleted."""
    from .connection_lifecycle import remove_intent

    await remove_intent(hass, entry)
