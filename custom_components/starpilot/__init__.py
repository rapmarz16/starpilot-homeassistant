"""The StarPilot Home Assistant integration."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import StarPilotGalaxyClient
from .config_flow import build_endpoints_from_data
from .const import CONF_PASSWORD, DOMAIN, PLATFORMS
from .coordinator import StarPilotDataUpdateCoordinator
from .services import async_register_services, async_unregister_services

type StarPilotConfigEntry = ConfigEntry[StarPilotDataUpdateCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: StarPilotConfigEntry) -> bool:
    """Set up StarPilot from a config entry."""
    endpoints = build_endpoints_from_data(entry.data)
    client = StarPilotGalaxyClient(
        session=async_get_clientsession(hass),
        endpoints=endpoints,
        password=entry.data.get(CONF_PASSWORD, ""),
    )
    coordinator = StarPilotDataUpdateCoordinator(hass, client, entry)
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator

    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    async_register_services(hass)
    return True


async def _async_options_updated(
    hass: HomeAssistant, entry: StarPilotConfigEntry
) -> None:
    """Reload entry when options change so new polling intervals apply immediately."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: StarPilotConfigEntry) -> bool:
    """Unload a StarPilot config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        domain_data = hass.data.get(DOMAIN, {})
        domain_data.pop(entry.entry_id, None)
        if not domain_data:
            async_unregister_services(hass)
    return unload_ok
