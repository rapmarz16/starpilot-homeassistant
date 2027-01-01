"""Binary sensor platform for the StarPilot integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import StarPilotConfigEntry
from .const import STATE_DRIVING
from .coordinator import StarPilotData, StarPilotDataUpdateCoordinator
from .entity import StarPilotEntity


def _update_available(data: StarPilotData) -> bool | None:
    if not isinstance(data.software_status, dict) or not data.software_status:
        return None
    updater = data.software_status.get("updater", {})
    if not isinstance(updater, dict):
        return False
    os_update = updater.get("osUpdate", {})
    return bool(
        updater.get("finalizedUpdateReady")
        or updater.get("targetChangeFound")
        or (isinstance(os_update, dict) and os_update.get("required"))
    )


def _parked_snapshot_available(
    coordinator: StarPilotDataUpdateCoordinator,
) -> bool:
    cameras = getattr(coordinator, "cameras", None)
    if not isinstance(cameras, dict):
        return False
    wide_cam = cameras.get("wide")
    return bool(wide_cam is not None and getattr(wide_cam, "has_cached_image", False))


@dataclass(frozen=True, kw_only=True)
class StarPilotBinarySensorDescription(BinarySensorEntityDescription):
    """Describe a StarPilot binary sensor."""

    value_fn: Callable[[StarPilotData], bool | None] | None = None
    coordinator_fn: Callable[[StarPilotDataUpdateCoordinator], bool | None] | None = None
    attrs_fn: Callable[[StarPilotData], dict[str, Any] | None] | None = None
    restore_offline: bool = False


BINARY_SENSOR_DESCRIPTIONS: tuple[StarPilotBinarySensorDescription, ...] = (
    StarPilotBinarySensorDescription(
        key="online",
        translation_key="online",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        value_fn=lambda d: d.online,
    ),
    StarPilotBinarySensorDescription(
        key="driving",
        translation_key="driving",
        device_class=BinarySensorDeviceClass.RUNNING,
        icon="mdi:car-cruise-control",
        value_fn=lambda d: d.online and d.vehicle_state == STATE_DRIVING,
    ),
    StarPilotBinarySensorDescription(
        key="arriving",
        translation_key="arriving",
        icon="mdi:home-import-outline",
        value_fn=lambda d: bool(d.online and d.arriving),
        attrs_fn=lambda d: {
            "eta_minutes": (
                max(1, round(d.eta_home_seconds / 60.0))
                if d.eta_home_seconds is not None and d.eta_home_seconds > 0
                else 0
                if d.eta_home_seconds == 0
                else None
            ),
            "eta_source": d.eta_home_source,
            "distance_to_home_km": (
                round(d.distance_to_home_m / 1000.0, 2)
                if d.distance_to_home_m is not None
                else None
            ),
        },
    ),
    StarPilotBinarySensorDescription(
        key="needs_attention",
        translation_key="needs_attention",
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:alert-circle-outline",
        value_fn=lambda d: bool(d.health_alerts),
        attrs_fn=lambda d: {
            "alerts": list(d.health_alerts),
            "alert_count": len(d.health_alerts),
        },
    ),
    StarPilotBinarySensorDescription(
        key="update_available",
        translation_key="update_available",
        device_class=BinarySensorDeviceClass.UPDATE,
        value_fn=_update_available,
        restore_offline=True,
    ),
    StarPilotBinarySensorDescription(
        key="low_voltage_backoff",
        translation_key="low_voltage_backoff",
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:battery-alert",
        value_fn=lambda d: d.low_voltage_backoff,
    ),
    StarPilotBinarySensorDescription(
        key="parked_polling_paused",
        translation_key="parked_polling_paused",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:sleep",
        value_fn=lambda d: d.parked_polling_paused,
    ),
    StarPilotBinarySensorDescription(
        key="parked_snapshot_available",
        translation_key="parked_snapshot_available",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:image-check-outline",
        coordinator_fn=_parked_snapshot_available,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: StarPilotConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up StarPilot binary sensors from a config entry."""
    coordinator = entry.runtime_data
    async_add_entities(
        StarPilotBinarySensor(coordinator, description)
        for description in BINARY_SENSOR_DESCRIPTIONS
    )


class StarPilotBinarySensor(StarPilotEntity, BinarySensorEntity, RestoreEntity):
    """Representation of a StarPilot binary sensor."""

    entity_description: StarPilotBinarySensorDescription

    def __init__(
        self,
        coordinator: StarPilotDataUpdateCoordinator,
        description: StarPilotBinarySensorDescription,
    ) -> None:
        super().__init__(coordinator, f"binary_{description.key}")
        self.entity_description = description
        self._restored_is_on: bool | None = None

    async def async_added_to_hass(self) -> None:
        """Restore update_available across restarts while car is offline (avoids false re-alerts)."""
        await super().async_added_to_hass()
        if not self.entity_description.restore_offline:
            return
        last_state = await self.async_get_last_state()
        if last_state is not None:
            if last_state.state == "on":
                self._restored_is_on = True
            elif last_state.state == "off":
                self._restored_is_on = False

    @property
    def is_on(self) -> bool | None:
        """Return True if the binary sensor condition is active."""
        if self.entity_description.coordinator_fn is not None:
            return self.entity_description.coordinator_fn(self.coordinator)
        data = self.coordinator.data
        if data is not None and self.entity_description.value_fn is not None:
            val = self.entity_description.value_fn(data)
            if val is not None:
                return val
        if self.entity_description.restore_offline:
            return self._restored_is_on
        return False

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return optional extra state attributes for this binary sensor."""
        if self.entity_description.attrs_fn is None:
            return None
        data = self.coordinator.data
        if data is None:
            return None
        attrs = self.entity_description.attrs_fn(data)
        if attrs is None:
            return None
        return {k: v for k, v in attrs.items() if v is not None}
