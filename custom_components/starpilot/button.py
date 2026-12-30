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
from .const import STATE_PARKED
from .coordinator import StarPilotDataUpdateCoordinator
from .entity import StarPilotEntity


@dataclass(frozen=True, kw_only=True)
class StarPilotButtonDescription(ButtonEntityDescription):
    """Describe a StarPilot action button."""

    press_fn: Callable[[StarPilotDataUpdateCoordinator], Awaitable[None]]
    requires_online: bool = True
    requires_parked: bool = False


async def _press_refresh(coordinator: StarPilotDataUpdateCoordinator) -> None:
    await coordinator.async_request_full_refresh()


async def _press_check_updates(coordinator: StarPilotDataUpdateCoordinator) -> None:
    try:
        await coordinator.client.async_software_action("check")
    except StarPilotError as err:
        raise HomeAssistantError(f"Unable to check for updates: {err}") from err
    await coordinator.async_refresh_software()
    coordinator.schedule_software_followup_refreshes()


async def _press_check_and_update(coordinator: StarPilotDataUpdateCoordinator) -> None:
    data = coordinator.data
    if data is None or not data.online:
        raise HomeAssistantError("StarPilot device is offline")
    if data.vehicle_state != STATE_PARKED:
        raise HomeAssistantError(
            f"StarPilot updates require the vehicle to be parked (currently {data.vehicle_state})"
        )
    if data.low_voltage_backoff:
        raise HomeAssistantError(
            "StarPilot updates are blocked during low 12V battery protection"
        )
    sw = data.software_status if isinstance(data.software_status, dict) else {}
    updater = sw.get("updater") if isinstance(sw.get("updater"), dict) else {}
    installed = sw.get("installed") if isinstance(sw.get("installed"), dict) else {}
    branch = updater.get("targetBranch") or installed.get("branch")
    if not branch:
        raise HomeAssistantError(
            "Target branch unknown; press Refresh now while device is online first"
        )
    action = "install" if updater.get("finalizedUpdateReady") else "update"
    try:
        await coordinator.client.async_software_action(action, branch=str(branch))
    except StarPilotError as err:
        raise HomeAssistantError(f"Unable to update StarPilot: {err}") from err
    await coordinator.async_refresh_software()
    coordinator.schedule_software_followup_refreshes()


async def _press_clear_destination(coordinator: StarPilotDataUpdateCoordinator) -> None:
    try:
        await coordinator.client.async_clear_navigation_destination()
    except StarPilotError as err:
        raise HomeAssistantError(
            f"Unable to clear navigation destination: {err}"
        ) from err
    await coordinator.async_refresh_navigation()


async def _press_capture_wide_snapshot(
    coordinator: StarPilotDataUpdateCoordinator,
) -> None:
    cameras = getattr(coordinator, "cameras", {})
    wide_cam = cameras.get("wide")
    if wide_cam is None:
        raise HomeAssistantError("Wide snapshot camera is not initialized")
    await wide_cam.async_capture_snapshot(force=False)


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
        key="check_and_update",
        translation_key="check_and_update",
        icon="mdi:cloud-download",
        press_fn=_press_check_and_update,
        requires_online=True,
        requires_parked=True,
    ),
    StarPilotButtonDescription(
        key="clear_destination",
        translation_key="clear_destination",
        icon="mdi:map-marker-remove",
        press_fn=_press_clear_destination,
        requires_online=True,
    ),
    StarPilotButtonDescription(
        key="capture_wide_snapshot",
        translation_key="capture_wide_snapshot",
        icon="mdi:camera-outline",
        press_fn=_press_capture_wide_snapshot,
        requires_online=True,
        requires_parked=True,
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
        """Refresh stays available offline; remote actions require online (and parked if needed)."""
        if not self.entity_description.requires_online:
            return True
        data = self.coordinator.data
        if data is None or not data.online:
            return False
        if self.entity_description.requires_parked:
            return data.vehicle_state == STATE_PARKED and not data.low_voltage_backoff
        return True

    async def async_press(self) -> None:
        """Execute the button action."""
        await self.entity_description.press_fn(self.coordinator)
