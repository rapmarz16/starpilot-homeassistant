"""Shared base entity class for StarPilot devices."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER
from .coordinator import StarPilotDataUpdateCoordinator


class StarPilotEntity(CoordinatorEntity[StarPilotDataUpdateCoordinator]):
    """Base entity bound to a StarPilot comma device."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: StarPilotDataUpdateCoordinator,
        unique_suffix: str,
    ) -> None:
        super().__init__(coordinator)
        entry_key = coordinator.entry.unique_id or coordinator.entry.entry_id
        self._attr_unique_id = f"{entry_key}_{unique_suffix}"

    @property
    def device_info(self) -> DeviceInfo:
        """Return Home Assistant device metadata for this StarPilot unit."""
        data = self.coordinator.data
        installed = data.software_status.get("installed", {}) if data else {}
        sw_version = (
            installed.get("displayVersion")
            or installed.get("version")
            or None
        )
        hw_model = (data.device_type if data else None) or "comma device"
        device_name = (
            (data.device_name if data else None)
            or self.coordinator.entry.title
            or "StarPilot"
        )
        galaxy_url = (data.galaxy_status.get("url") if data else None) or None
        identifier = self.coordinator.entry.unique_id or self.coordinator.entry.entry_id

        return DeviceInfo(
            identifiers={(DOMAIN, identifier)},
            name=device_name,
            manufacturer=MANUFACTURER,
            model=f"StarPilot ({hw_model})",
            sw_version=sw_version,
            configuration_url=galaxy_url,
        )
