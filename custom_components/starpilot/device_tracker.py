"""Device tracker platform for StarPilot GPS location."""

from __future__ import annotations

from typing import Any

from homeassistant.components.device_tracker import SourceType, TrackerEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import StarPilotConfigEntry
from .coordinator import StarPilotDataUpdateCoordinator
from .entity import StarPilotEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: StarPilotConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the StarPilot GPS device tracker."""
    async_add_entities([StarPilotDeviceTracker(entry.runtime_data)])


class StarPilotDeviceTracker(StarPilotEntity, TrackerEntity, RestoreEntity):
    """GPS tracker backed by Galaxy's /api/navigation/status location."""

    _attr_translation_key = "location"
    _attr_icon = "mdi:car"

    def __init__(self, coordinator: StarPilotDataUpdateCoordinator) -> None:
        super().__init__(coordinator, "location")
        self._restored_lat: float | None = None
        self._restored_lon: float | None = None
        self._restored_acc: int = 0

    async def async_added_to_hass(self) -> None:
        """Restore last parked coordinates across restarts when car is off."""
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is None or not last_state.attributes:
            return
        lat = last_state.attributes.get("latitude")
        lon = last_state.attributes.get("longitude")
        if isinstance(lat, (int, float)) and isinstance(lon, (int, float)):
            self._restored_lat = float(lat)
            self._restored_lon = float(lon)
        acc = last_state.attributes.get("gps_accuracy")
        if isinstance(acc, (int, float)):
            self._restored_acc = int(acc)

    def _live_location(self) -> dict[str, Any] | None:
        data = self.coordinator.data
        if data is None:
            return None
        loc = data.navigation_status.get("location")
        if (
            isinstance(loc, dict)
            and isinstance(loc.get("latitude"), (int, float))
            and isinstance(loc.get("longitude"), (int, float))
        ):
            return loc
        return None

    @property
    def source_type(self) -> SourceType:
        """Return GPS as location source type."""
        return SourceType.GPS

    @property
    def latitude(self) -> float | None:
        """Return live or last-known latitude."""
        loc = self._live_location()
        if loc is not None:
            return float(loc["latitude"])
        return self._restored_lat

    @property
    def longitude(self) -> float | None:
        """Return live or last-known longitude."""
        loc = self._live_location()
        if loc is not None:
            return float(loc["longitude"])
        return self._restored_lon

    @property
    def location_accuracy(self) -> int:
        """Return GPS accuracy in meters."""
        loc = self._live_location()
        if loc is not None:
            acc = loc.get("accuracy") or loc.get("accuracyMeters")
            if isinstance(acc, (int, float)):
                return max(0, int(acc))
            return 10
        return self._restored_acc

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose bearing and GPS metadata if available."""
        loc = self._live_location()
        if loc is None:
            return {}
        attrs: dict[str, Any] = {}
        if isinstance(loc.get("bearing"), (int, float)):
            attrs["bearing"] = round(float(loc["bearing"]), 1)
        if isinstance(loc.get("source"), str):
            attrs["gps_source"] = loc["source"]
        return attrs
