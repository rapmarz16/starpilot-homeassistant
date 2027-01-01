"""Event platform for completed StarPilot drives (recorded in HA Logbook)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.event import EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import StarPilotConfigEntry
from .coordinator import StarPilotDataUpdateCoordinator
from .entity import StarPilotEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: StarPilotConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up StarPilot event entities."""
    async_add_entities([StarPilotDriveEventEntity(entry.runtime_data)])


class StarPilotDriveEventEntity(StarPilotEntity, EventEntity):
    """Native HA Event entity triggered whenever a newly analyzed drive completes."""

    _attr_translation_key = "drive"
    _attr_event_types = ["finished"]
    _attr_icon = "mdi:flag-checkered"

    def __init__(self, coordinator: StarPilotDataUpdateCoordinator) -> None:
        super().__init__(coordinator, "event_drive")

    async def async_added_to_hass(self) -> None:
        """Subscribe to coordinator finished-drive notifications."""
        await super().async_added_to_hass()
        unsub = self.coordinator.async_add_drive_listener(self._handle_drive_finished)
        on_remove = getattr(self, "async_on_remove", None)
        if callable(on_remove):
            on_remove(unsub)

    @callback
    def _handle_drive_finished(self, payload: dict[str, Any]) -> None:
        """Trigger a 'finished' event with sanitized drive metrics."""
        self._trigger_event("finished", payload)
        write_fn = getattr(self, "async_write_ha_state", None)
        if callable(write_fn) and getattr(self, "hass", None) is not None:
            write_fn()
