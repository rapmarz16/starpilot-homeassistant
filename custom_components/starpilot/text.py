"""Text entity platform for sending navigation destinations straight from a dashboard."""

from __future__ import annotations

from homeassistant.components.text import TextEntity, TextMode
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import StarPilotConfigEntry
from .api import StarPilotError
from .coordinator import StarPilotDataUpdateCoordinator
from .entity import StarPilotEntity
from .geocoding import async_resolve_destination_query


async def async_setup_entry(
    hass: HomeAssistant,
    entry: StarPilotConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up StarPilot text entities."""
    async_add_entities([StarPilotSendDestinationText(entry.runtime_data)])


class StarPilotSendDestinationText(StarPilotEntity, TextEntity):
    """Inline destination search box (type an address, place name, zone.x, or lat, lon)."""

    _attr_translation_key = "send_destination"
    _attr_icon = "mdi:map-search-outline"
    _attr_mode = TextMode.TEXT
    _attr_native_min = 0
    _attr_native_max = 200

    def __init__(self, coordinator: StarPilotDataUpdateCoordinator) -> None:
        super().__init__(coordinator, "text_send_destination")

    @property
    def available(self) -> bool:
        """Require the StarPilot device to be online to push a destination."""
        data = self.coordinator.data
        return data is not None and data.online

    @property
    def native_value(self) -> str:
        """Display the current active destination name (or blank when idle)."""
        data = self.coordinator.data
        if data is None or not isinstance(data.navigation_status, dict):
            return ""
        dest = data.navigation_status.get("destination")
        if isinstance(dest, dict) and isinstance(dest.get("name"), str):
            return dest["name"][:200]
        return ""

    async def async_set_value(self, value: str) -> None:
        """Geocode and push a destination to StarPilot, or clear when emptied."""
        if not self.available:
            raise HomeAssistantError("StarPilot device is offline")

        cleaned = value.strip()
        if not cleaned:
            try:
                await self.coordinator.client.async_clear_navigation_destination()
            except StarPilotError as err:
                raise HomeAssistantError(
                    f"Unable to clear navigation destination: {err}"
                ) from err
            await self.coordinator.async_refresh_navigation()
            return

        resolved = await async_resolve_destination_query(
            self.hass, cleaned, coordinator=self.coordinator
        )
        try:
            await self.coordinator.client.async_set_navigation_destination(
                name=resolved.name,
                latitude=resolved.latitude,
                longitude=resolved.longitude,
                address=resolved.address,
            )
        except StarPilotError as err:
            raise HomeAssistantError(
                f"Unable to send destination '{resolved.name}': {err}"
            ) from err
        await self.coordinator.async_refresh_navigation()
