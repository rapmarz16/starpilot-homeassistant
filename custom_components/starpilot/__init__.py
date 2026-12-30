"""The StarPilot Home Assistant integration."""

from __future__ import annotations

from typing import Any

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import StarPilotGalaxyClient
from .config_flow import build_endpoints_from_data
from .const import CONF_PASSWORD, DOMAIN, PLATFORMS
from .coordinator import StarPilotDataUpdateCoordinator
from .frontend import async_sync_frontend
from .services import async_register_services, async_unregister_services

type StarPilotConfigEntry = ConfigEntry[StarPilotDataUpdateCoordinator]


def create_isolated_session(hass: HomeAssistant) -> aiohttp.ClientSession:
    """Create a cookie-free ClientSession sharing HA's connector without triggering close warnings."""
    shared = async_get_clientsession(hass)
    connector = getattr(shared, "connector", None)
    if connector is not None:
        return aiohttp.ClientSession(
            connector=connector,
            connector_owner=False,
            cookie_jar=aiohttp.DummyCookieJar(),
        )
    return aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())


async def _async_close_session(session: Any) -> None:
    """Safely close an isolated aiohttp ClientSession if still open."""
    if session is not None and hasattr(session, "close") and not getattr(session, "closed", False):
        await session.close()


async def async_setup_entry(hass: HomeAssistant, entry: StarPilotConfigEntry) -> bool:
    """Set up StarPilot from a config entry with an isolated cookie-free HTTP session."""
    endpoints = build_endpoints_from_data(entry.data)
    # Per-entry session with DummyCookieJar prevents multi-car Firestar Link cookie collisions.
    session = create_isolated_session(hass)
    client = StarPilotGalaxyClient(
        session=session,
        endpoints=endpoints,
        password=entry.data.get(CONF_PASSWORD, ""),
    )
    coordinator = StarPilotDataUpdateCoordinator(hass, client, entry)
    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception:
        coordinator.async_cancel_pending_tasks()
        await _async_close_session(session)
        raise

    entry.runtime_data = coordinator
    domain_data = hass.data.setdefault(DOMAIN, {})
    domain_data[entry.entry_id] = coordinator

    async def _on_ha_stop(_event: Event) -> None:
        coordinator.async_cancel_pending_tasks()
        await _async_close_session(session)

    bus = getattr(hass, "bus", None)
    if bus is not None and hasattr(bus, "async_listen_once"):
        entry.async_on_unload(bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _on_ha_stop))

    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        async_register_services(hass)
        await async_sync_frontend(hass)
    except Exception:
        domain_data.pop(entry.entry_id, None)
        if not domain_data:
            async_unregister_services(hass)
        coordinator.async_cancel_pending_tasks()
        await _async_close_session(session)
        raise
    return True


async def async_unload_entry(hass: HomeAssistant, entry: StarPilotConfigEntry) -> bool:
    """Unload a StarPilot config entry and close its dedicated HTTP session."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        domain_data = hass.data.get(DOMAIN, {})
        coordinator = domain_data.pop(entry.entry_id, None)
        if coordinator is not None:
            coordinator.async_cancel_pending_tasks()
            session = getattr(coordinator.client, "_session", None)
            await _async_close_session(session)
        if not domain_data:
            async_unregister_services(hass)
        await async_sync_frontend(hass)
    return unload_ok
