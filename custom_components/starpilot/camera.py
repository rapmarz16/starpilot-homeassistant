"""On-demand parked camera snapshot platform for StarPilot (zero background polling)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from typing import Any

from homeassistant.components.camera import Camera, CameraEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import StarPilotConfigEntry
from .api import StarPilotError
from .const import STATE_PARKED
from .coordinator import StarPilotDataUpdateCoordinator
from .entity import StarPilotEntity

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class StarPilotCameraDescription(CameraEntityDescription):
    """Describe an on-demand StarPilot parked camera."""

    camera_id: str


CAMERA_DESCRIPTIONS: tuple[StarPilotCameraDescription, ...] = (
    StarPilotCameraDescription(
        key="wide_snapshot",
        translation_key="wide_snapshot",
        camera_id="wide",
        entity_registry_enabled_default=True,
    ),
    StarPilotCameraDescription(
        key="narrow_snapshot",
        translation_key="narrow_snapshot",
        camera_id="narrow",
        entity_registry_enabled_default=False,
    ),
    StarPilotCameraDescription(
        key="cabin_snapshot",
        translation_key="cabin_snapshot",
        camera_id="cabin",
        entity_registry_enabled_default=False,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: StarPilotConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up on-demand parked StarPilot snapshot cameras."""
    coordinator = entry.runtime_data
    async_add_entities(
        StarPilotParkedCamera(coordinator, description)
        for description in CAMERA_DESCRIPTIONS
    )


class StarPilotParkedCamera(StarPilotEntity, Camera):
    """Strictly on-demand parked camera snapshot entity (never polls in background)."""

    entity_description: StarPilotCameraDescription

    def __init__(
        self,
        coordinator: StarPilotDataUpdateCoordinator,
        description: StarPilotCameraDescription,
    ) -> None:
        StarPilotEntity.__init__(self, coordinator, f"camera_{description.key}")
        Camera.__init__(self)
        self.entity_description = description
        self._last_image: bytes | None = None
        self._last_captured: datetime | None = None
        self._last_error: str | None = None

    @property
    def is_streaming(self) -> bool:
        """Snapshots are captured strictly on demand."""
        return False

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose last capture time and any parked/offline notice."""
        attrs: dict[str, Any] = {
            "camera": self.entity_description.camera_id,
            "on_demand_only": True,
        }
        if self._last_captured is not None:
            attrs["last_captured"] = self._last_captured.isoformat()
        if self._last_error:
            attrs["last_error"] = self._last_error
        return attrs

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Capture a fresh snapshot only when online, parked, and battery voltage is healthy."""
        data = self.coordinator.data
        if data is None or not data.online:
            self._last_error = "Device is offline"
            return self._last_image

        if data.vehicle_state != STATE_PARKED:
            self._last_error = f"Snapshots require vehicle parked (currently {data.vehicle_state})"
            return self._last_image

        if data.low_voltage_backoff:
            self._last_error = "Skipped snapshot due to low 12V battery protection"
            return self._last_image

        try:
            image_bytes = await self.coordinator.client.async_capture_camera_snapshot(
                self.entity_description.camera_id
            )
        except StarPilotError as err:
            self._last_error = str(err)
            _LOGGER.debug(
                "StarPilot snapshot for %s failed: %s",
                self.entity_description.camera_id,
                err,
            )
            return self._last_image

        self._last_image = image_bytes
        self._last_captured = datetime.now(timezone.utc)
        self._last_error = None
        return self._last_image
