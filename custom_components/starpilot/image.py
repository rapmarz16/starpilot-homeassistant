"""Image platform for the latest StarPilot Sentry Mode event photo."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any

from homeassistant.components.image import ImageEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import StarPilotConfigEntry
from .api import StarPilotError
from .coordinator import StarPilotData, StarPilotDataUpdateCoordinator
from .entity import StarPilotEntity

_LOGGER = logging.getLogger(__name__)


def _latest_event_with_image(data: StarPilotData | None) -> tuple[str, str, datetime] | None:
    """Return (event_id, camera_name, timestamp) for the newest Sentry event with an image."""
    if data is None:
        return None
    events = data.sentry_events.get("events")
    if not isinstance(events, list) or not events:
        return None

    candidates = [
        e
        for e in events
        if isinstance(e, dict)
        and isinstance(e.get("eventId"), str)
        and isinstance(e.get("images"), list)
        and len(e["images"]) > 0
    ]
    if not candidates:
        return None

    latest = max(candidates, key=lambda e: int(e.get("systemTimeMs") or 0))
    camera = str(latest["images"][0])
    ts_ms = int(latest.get("systemTimeMs") or 0)
    ts = (
        datetime.fromtimestamp(ts_ms / 1000.0, timezone.utc)
        if ts_ms > 0
        else datetime.now(timezone.utc)
    )
    return latest["eventId"], camera, ts


async def async_setup_entry(
    hass: HomeAssistant,
    entry: StarPilotConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the StarPilot Sentry photo image entity."""
    async_add_entities([StarPilotLatestSentryImage(hass, entry.runtime_data)])


class StarPilotLatestSentryImage(StarPilotEntity, ImageEntity):
    """Caches and serves the JPEG captured for the most recent Sentry Mode event."""

    _attr_translation_key = "latest_sentry_photo"
    _attr_content_type = "image/jpeg"

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: StarPilotDataUpdateCoordinator,
    ) -> None:
        StarPilotEntity.__init__(self, coordinator, "latest_sentry_photo")
        ImageEntity.__init__(self, hass)
        self._cached_key: tuple[str, str] | None = None
        self._cached_bytes: bytes | None = None
        self._image_ts: datetime | None = None

    @property
    def image_last_updated(self) -> datetime | None:
        """Return timestamp of the latest Sentry image."""
        latest = _latest_event_with_image(self.coordinator.data)
        if latest is not None:
            return latest[2]
        return self._image_ts

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose event ID and camera name for the cached Sentry photo."""
        latest = _latest_event_with_image(self.coordinator.data)
        if latest is None:
            return {}
        return {"event_id": latest[0], "camera": latest[1]}

    async def async_image(self) -> bytes | None:
        """Fetch latest Sentry photo on demand and cache it for offline viewing."""
        latest = _latest_event_with_image(self.coordinator.data)
        if latest is None:
            return self._cached_bytes

        event_id, camera, ts = latest
        key = (event_id, camera)
        if self._cached_key == key and self._cached_bytes is not None:
            return self._cached_bytes

        if not (self.coordinator.data and self.coordinator.data.online):
            return self._cached_bytes

        try:
            image_bytes = await self.coordinator.client.async_get_sentry_image(
                event_id, camera
            )
        except StarPilotError as err:
            _LOGGER.debug("Unable to fetch Sentry image %s/%s: %s", event_id, camera, err)
            return self._cached_bytes

        self._cached_key = key
        self._cached_bytes = image_bytes
        self._image_ts = ts
        return self._cached_bytes
