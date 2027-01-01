"""Thin Home Assistant entry point for the synthetic chain milestone."""

from importlib import import_module

from .const import DOMAIN, PLATFORMS


def _validate_config(config):
    """Validate Home Assistant configuration when loaded by Home Assistant."""
    from homeassistant.helpers import config_validation as cv

    return cv.config_entry_only_config_schema(DOMAIN)(config)


CONFIG_SCHEMA = _validate_config


async def async_setup(hass, config):
    """Register authenticated bootstrap before there is an installation config entry."""
    supervisor = await hass.async_add_executor_job(import_module, __name__ + ".supervisor")
    mcp_https = await hass.async_add_executor_job(import_module, __name__ + ".mcp_https")
    supervisor.register(hass)
    mcp_https.register(hass)
    return True


async def async_setup_entry(hass, entry):
    """Load the entry implementation in the executor, then set it up on the HA event loop."""
    runtime = await hass.async_add_executor_job(import_module, __name__ + ".entry")
    return await runtime.setup_entry(hass, entry)


async def async_unload_entry(hass, entry):
    """Stop coordinator timers/persist intent, then unload the entry's entity platforms."""
    await entry.runtime_data.close()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass, entry):
    """Remove retained Home Assistant intent when the configuration entry is deleted."""
    lifecycle = await hass.async_add_executor_job(import_module, __name__ + ".connection_lifecycle")
    await lifecycle.remove_intent(hass, entry)
