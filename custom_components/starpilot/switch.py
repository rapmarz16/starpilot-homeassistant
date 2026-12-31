"""Switch platform for safe Sentry Mode notification toggles."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import StarPilotConfigEntry
from .api import StarPilotError
from .coordinator import StarPilotDataUpdateCoordinator
from .entity import StarPilotEntity


@dataclass(frozen=True, kw_only=True)
class StarPilotSentrySwitchDescription(SwitchEntityDescription):
    """Describe a Sentry Mode alert toggle switch."""

    alert_type: str


SWITCH_DESCRIPTIONS: tuple[StarPilotSentrySwitchDescription, ...] = (
    StarPilotSentrySwitchDescription(
        key="sentry_motion_alerts",
        translation_key="sentry_motion_alerts",
        icon="mdi:motion-sensor",
        alert_type="motion",
    ),
    StarPilotSentrySwitchDescription(
        key="sentry_battery_alerts",
        translation_key="sentry_battery_alerts",
        icon="mdi:car-battery",
        alert_type="battery",
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: StarPilotConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up StarPilot Sentry alert switches."""
    coordinator = entry.runtime_data
    async_add_entities(
        StarPilotSentryAlertSwitch(coordinator, description)
        for description in SWITCH_DESCRIPTIONS
    )


class StarPilotSentryAlertSwitch(StarPilotEntity, SwitchEntity):
    """Toggle Sentry Mode motion or battery notification alerts."""

    entity_description: StarPilotSentrySwitchDescription

    def __init__(
        self,
        coordinator: StarPilotDataUpdateCoordinator,
        description: StarPilotSentrySwitchDescription,
    ) -> None:
        super().__init__(coordinator, f"switch_{description.key}")
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        """Return whether this Sentry alert type is enabled."""
        data = self.coordinator.data
        if data is None:
            return None
        alerts = data.sentry_notifications.get("alerts")
        if isinstance(alerts, dict) and self.entity_description.alert_type in alerts:
            return bool(alerts[self.entity_description.alert_type])
        return None

    @property
    def available(self) -> bool:
        """Require device online for toggling, or keep readable if cached state exists."""
        data = self.coordinator.data
        if data is None:
            return False
        return data.online or bool(data.sentry_notifications.get("alerts"))

    async def _async_set(self, enabled: bool) -> None:
        if not (self.coordinator.data and self.coordinator.data.online):
            raise HomeAssistantError(
                "StarPilot device is offline; Sentry alert changes require an online device"
            )
        try:
            updated = await self.coordinator.async_set_sentry_alert(
                self.entity_description.alert_type, enabled
            )
        except StarPilotError as err:
            raise HomeAssistantError(
                f"Failed to update Sentry {self.entity_description.alert_type} alerts: {err}"
            ) from err
        if isinstance(updated, dict) and updated:
            self.coordinator.data.sentry_notifications = updated
            self.coordinator.async_set_updated_data(self.coordinator.data)
        elif self.coordinator.client is not None:
            await self.coordinator.async_request_full_refresh()

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable Sentry alert."""
        await self._async_set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable Sentry alert."""
        await self._async_set(False)
