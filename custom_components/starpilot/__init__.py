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
from .const import (
    CONF_CONNECTION_MODE,
    CONF_DEVICE_NAME,
    CONF_PASSWORD,
    CONF_WEBHOOK_ID,
    CONN_ZEROG,
    DEFAULT_NAME,
    DOMAIN,
    PLATFORMS,
)
from .coordinator import StarPilotDataUpdateCoordinator
from .frontend import async_sync_frontend
from .services import async_register_services, async_unregister_services
from .webhook import (
    async_delete_cloudhook,
    async_register_zerog_webhook,
    async_unregister_zerog_webhook,
)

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
    """Set up StarPilot from a config entry (ZeroG push and/or isolated HTTP client)."""
    endpoints = build_endpoints_from_data(entry.data)
    session: aiohttp.ClientSession | None = None
    client: StarPilotGalaxyClient | None = None
    if endpoints:
        # Per-entry session with DummyCookieJar prevents multi-car Firestar Link cookie collisions.
        session = create_isolated_session(hass)
        client = StarPilotGalaxyClient(
            session=session,
            endpoints=endpoints,
            password=entry.data.get(CONF_PASSWORD, ""),
        )

    coordinator = StarPilotDataUpdateCoordinator(hass, client, entry)
    entry.runtime_data = coordinator
    domain_data = hass.data.setdefault(DOMAIN, {})
    domain_data[entry.entry_id] = coordinator

    # Capture registered webhook_id at setup time so reconfigure away from ZeroG ALWAYS unregisters it.
    webhook_id = (
        entry.data.get(CONF_WEBHOOK_ID)
        if entry.data.get(CONF_CONNECTION_MODE) == CONN_ZEROG
        else None
    )
    if isinstance(webhook_id, str) and webhook_id:
        async_register_zerog_webhook(
            hass,
            entry.entry_id,
            webhook_id,
            entry.data.get(CONF_DEVICE_NAME) or entry.title or DEFAULT_NAME,
        )
        registered_wid = webhook_id
        on_unload = getattr(entry, "async_on_unload", None)
        if callable(on_unload):
            on_unload(lambda: async_unregister_zerog_webhook(hass, registered_wid))

    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception:
        async_unregister_zerog_webhook(hass, webhook_id)
        domain_data.pop(entry.entry_id, None)
        coordinator.async_cancel_pending_tasks()
        await _async_close_session(session)
        raise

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
        async_unregister_zerog_webhook(hass, webhook_id)
        domain_data.pop(entry.entry_id, None)
        if not domain_data:
            async_unregister_services(hass)
        coordinator.async_cancel_pending_tasks()
        await _async_close_session(session)
        raise
    return True


async def async_unload_entry(hass: HomeAssistant, entry: StarPilotConfigEntry) -> bool:
    """Unload a StarPilot config entry, unregister ZeroG webhook, and close its HTTP session."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        async_unregister_zerog_webhook(hass, entry.data.get(CONF_WEBHOOK_ID))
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


async def async_remove_entry(hass: HomeAssistant, entry: StarPilotConfigEntry) -> None:
    """Clean up any Nabu Casa cloudhook when a StarPilot config entry is removed."""
    await async_delete_cloudhook(hass, entry.data.get(CONF_WEBHOOK_ID))
