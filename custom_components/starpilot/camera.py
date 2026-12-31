"""Cached parked camera snapshot platform for StarPilot (never wakes camera on view)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
import logging
import time
from typing import Any

from homeassistant.components.camera import Camera, CameraEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import StarPilotConfigEntry
from .api import StarPilotError
from .const import CAMERA_CAPTURE_COOLDOWN, STATE_PARKED
from .coordinator import StarPilotDataUpdateCoordinator
from .entity import StarPilotEntity

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class StarPilotCameraDescription(CameraEntityDescription):
    """Describe a cached StarPilot parked snapshot camera."""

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
    """Set up cached parked StarPilot snapshot cameras."""
    coordinator = entry.runtime_data
    cameras = [
        StarPilotParkedCamera(coordinator, description)
        for description in CAMERA_DESCRIPTIONS
    ]
    coordinator.cameras = {cam.entity_description.camera_id: cam for cam in cameras}
    async_add_entities(cameras)


class StarPilotParkedCamera(StarPilotEntity, Camera):
    """Serves the last captured parked snapshot; captures ONLY on explicit user trigger.

    Returning cached bytes in async_camera_image ensures an open Lovelace dashboard
    or MJPEG preview can NEVER repeatedly wake the parked comma camera or drain 12V.
    """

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
        self._last_capture_mono: float = 0.0
        self._last_error: str | None = None
        self._capture_lock = asyncio.Lock()

    @property
    def is_streaming(self) -> bool:
        """Snapshots are strictly explicit and never streamed continuously."""
        return False

    @property
    def has_cached_image(self) -> bool:
        """Return True when a captured parked snapshot is currently cached in memory."""
        return self._last_image is not None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose last capture time and any parked/battery status notice."""
        attrs: dict[str, Any] = {
            "camera": self.entity_description.camera_id,
            "on_demand_only": True,
            "has_cached_image": self.has_cached_image,
        }
        if self._last_captured is not None:
            attrs["last_captured"] = self._last_captured.isoformat()
        if self._last_error:
            attrs["last_error"] = self._last_error
        return attrs

    def _safe_write_state(self) -> None:
        write_fn = getattr(self, "async_write_ha_state", None)
        if callable(write_fn) and getattr(self, "hass", None) is not None:
            write_fn()

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return cached snapshot only; never triggers a live camera wakeup on view."""
        return self._last_image

    async def async_capture_snapshot(self, *, force: bool = False) -> bytes:
        """Explicitly capture a fresh parked snapshot (called by button or service)."""
        data = self.coordinator.data
        if data is None or not data.online:
            self._last_error = "Device is offline"
            self._safe_write_state()
            raise HomeAssistantError("StarPilot device is offline")

        if data.vehicle_state != STATE_PARKED:
            self._last_error = (
                f"Snapshots require vehicle parked (currently {data.vehicle_state})"
            )
            self._safe_write_state()
            raise HomeAssistantError(self._last_error)

        if self.coordinator.client is None:
            self._last_error = (
                "Parked camera snapshots require an optional direct fallback connection "
                "(Local LAN, Tailscale, or Firestar Link) configured in StarPilot -> Reconfigure"
            )
            self._safe_write_state()
            raise HomeAssistantError(self._last_error)

        if data.low_voltage_backoff:
            self._last_error = "Skipped snapshot due to low 12V battery protection"
            self._safe_write_state()
            raise HomeAssistantError(self._last_error)

        if not getattr(self.coordinator, "voltage_is_fresh", True):
            self._last_error = "Skipped snapshot because 12V voltage reading is stale"
            self._safe_write_state()
            raise HomeAssistantError(self._last_error)

        async with self._capture_lock:
            now = time.monotonic()
            if (
                not force
                and self._last_capture_mono > 0
                and (now - self._last_capture_mono) < CAMERA_CAPTURE_COOLDOWN
            ):
                if self._last_image is not None:
                    return self._last_image
                raise HomeAssistantError(
                    "Camera snapshot cooldown is active; wait a minute before retrying"
                )

            # Record attempt timestamp before waking camera so failed attempts also obey cooldown.
            self._last_capture_mono = now
            try:
                image_bytes = await self.coordinator.client.async_capture_camera_snapshot(
                    self.entity_description.camera_id
                )
            except StarPilotError as err:
                self._last_error = str(err)
                self._safe_write_state()
                _LOGGER.debug(
                    "StarPilot snapshot for %s failed: %s",
                    self.entity_description.camera_id,
                    err,
                )
                raise HomeAssistantError(f"Camera snapshot failed: {err}") from err

            self._last_image = image_bytes
            self._last_captured = datetime.now(UTC)
            self._last_capture_mono = time.monotonic()
            self._last_error = None
            self._safe_write_state()
            if self.coordinator.data is not None and hasattr(
                self.coordinator, "async_set_updated_data"
            ):
                self.coordinator.async_set_updated_data(self.coordinator.data)
            return self._last_image
