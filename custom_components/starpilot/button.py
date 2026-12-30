"""Button platform for safe non-driving StarPilot actions."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import StarPilotConfigEntry
from .api import StarPilotError
from .coordinator import StarPilotDataUpdateCoordinator
from .entity import StarPilotEntity


@dataclass(frozen=True, kw_only=True)
class StarPilotButtonDescription(ButtonEntityDescription):
    """Describe a StarPilot action button."""

    press_fn: Callable[[StarPilotDataUpdateCoordinator], Awaitable[None]]
    requires_online: bool = True


async def _press_refresh(coordinator: StarPilotDataUpdateCoordinator) -> None:
    await coordinator.async_request_full_refresh()


async def _press_check_updates(coordinator: StarPilotDataUpdateCoordinator) -> None:
    try:
        await coordinator.client.async_software_action("check")
    except StarPilotError as err:
        raise HomeAssistantError(f"Unable to check for updates: {err}") from err
    await coordinator.async_request_full_refresh()


async def _press_clear_destination(coordinator: StarPilotDataUpdateCoordinator) -> None:
    try:
        await coordinator.client.async_clear_navigation_destination()
    except StarPilotError as err:
        raise HomeAssistantError(
            f"Unable to clear navigation destination: {err}"
        ) from err
    await coordinator.async_request_full_refresh()


BUTTON_DESCRIPTIONS: tuple[StarPilotButtonDescription, ...] = (
    StarPilotButtonDescription(
        key="refresh",
        translation_key="refresh",
        icon="mdi:refresh",
        press_fn=_press_refresh,
        requires_online=False,
    ),
    StarPilotButtonDescription(
        key="check_updates",
        translation_key="check_updates",
        icon="mdi:update",
        press_fn=_press_check_updates,
        requires_online=True,
    ),
    StarPilotButtonDescription(
        key="clear_destination",
        translation_key="clear_destination",
        icon="mdi:map-marker-remove",
        press_fn=_press_clear_destination,
        requires_online=True,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: StarPilotConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up StarPilot buttons from a config entry."""
    coordinator = entry.runtime_data
    async_add_entities(
        StarPilotButton(coordinator, description)
        for description in BUTTON_DESCRIPTIONS
    )


class StarPilotButton(StarPilotEntity, ButtonEntity):
    """Representation of a safe StarPilot button."""

    entity_description: StarPilotButtonDescription

    def __init__(
        self,
        coordinator: StarPilotDataUpdateCoordinator,
        description: StarPilotButtonDescription,
    ) -> None:
        super().__init__(coordinator, f"button_{description.key}")
        self.entity_description = description

    @property
    def available(self) -> bool:
        """Refresh button stays available offline; remote actions require online device."""
        if not self.entity_description.requires_online:
            return True
        return bool(self.coordinator.data and self.coordinator.data.online)

    async def async_press(self) -> None:
        """Execute the button action."""
        await self.entity_description.press_fn(self.coordinator)
