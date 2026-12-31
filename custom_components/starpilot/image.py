"""Image platform for the latest StarPilot Sentry Mode event photo."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import logging
import math
from typing import Any

from homeassistant.components.image import ImageEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import StarPilotConfigEntry
from .api import StarPilotError, validate_sentry_image_params
from .coordinator import StarPilotData, StarPilotDataUpdateCoordinator
from .entity import StarPilotEntity

_LOGGER = logging.getLogger(__name__)


def _safe_ts_ms(raw: Any) -> int:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return 0
    fval = float(raw)
    if not math.isfinite(fval) or fval <= 0 or fval >= 4_102_444_800_000.0:
        return 0
    return int(fval)


def _latest_event_with_image(
    data: StarPilotData | None,
) -> tuple[str, str, datetime | None] | None:
    """Return (event_id, camera_name, timestamp) for the newest valid Sentry event with an image."""
    if data is None or not isinstance(data.sentry_events, dict):
        return None
    events = data.sentry_events.get("events")
    if not isinstance(events, list) or not events:
        return None

    candidates: list[tuple[int, str, str]] = []
    for e in events:
        if not isinstance(e, dict):
            continue
        eid = e.get("eventId")
        imgs = e.get("images")
        if not isinstance(eid, str) or not isinstance(imgs, list) or not imgs:
            continue
        try:
            valid_id, valid_cam = validate_sentry_image_params(eid, str(imgs[0]))
        except ValueError:
            continue
        ts_ms = _safe_ts_ms(e.get("systemTimeMs"))
        candidates.append((ts_ms, valid_id, valid_cam))

    if not candidates:
        return None

    ts_ms, event_id, camera = max(candidates, key=lambda item: item[0])
    ts: datetime | None = None
    if ts_ms > 0:
        try:
            ts = datetime.fromtimestamp(ts_ms / 1000.0, UTC)
        except (OSError, OverflowError, ValueError):
            ts = None
    return event_id, camera, ts


async def async_setup_entry(
    hass: HomeAssistant,
    entry: StarPilotConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the StarPilot Sentry photo image entity."""
    coordinator = entry.runtime_data
    entity = StarPilotLatestSentryImage(hass, coordinator)
    coordinator.sentry_image = entity
    async_add_entities([entity])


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
        self._fetch_lock = asyncio.Lock()

    @property
    def available(self) -> bool:
        """Require a direct client (or already-cached bytes) to serve Sentry photos."""
        return self.coordinator.client is not None or self._cached_bytes is not None

    @property
    def image_last_updated(self) -> datetime | None:
        """Return stable timestamp of the latest Sentry image (None if unknown or unfetchable)."""
        if not self.available:
            return None
        latest = _latest_event_with_image(self.coordinator.data)
        if latest is not None and latest[2] is not None:
            return latest[2]
        return self._image_ts

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose event ID and camera name for the cached Sentry photo."""
        latest = _latest_event_with_image(self.coordinator.data)
        if latest is None:
            return {}
        return {"event_id": latest[0], "camera": latest[1]}

    async def async_prefetch_latest(self) -> None:
        """Pre-warm the newest Sentry JPEG while online so it stays viewable after going offline."""
        latest = _latest_event_with_image(self.coordinator.data)
        if latest is None:
            return
        if self._cached_key == (latest[0], latest[1]) and self._cached_bytes is not None:
            return
        await self.async_image()

    async def async_image(self) -> bytes | None:
        """Fetch latest Sentry photo and cache valid JPEG bytes paired strictly to event_id."""
        latest = _latest_event_with_image(self.coordinator.data)
        if latest is None:
            # If online and events list was explicitly cleared, do not serve stale bytes.
            data = self.coordinator.data
            if (
                data is not None
                and data.online
                and isinstance(data.sentry_events, dict)
                and "events" in data.sentry_events
            ):
                self._cached_key = None
                self._cached_bytes = None
                self._image_ts = None
                return None
            return self._cached_bytes

        event_id, camera, ts = latest
        key = (event_id, camera)
        if self._cached_key == key and self._cached_bytes is not None:
            return self._cached_bytes

        if not (self.coordinator.data and self.coordinator.data.online):
            # Never serve a previous event's photo under a newer event_id.
            return None
        if self.coordinator.client is None:
            return None

        async with self._fetch_lock:
            if self._cached_key == key and self._cached_bytes is not None:
                return self._cached_bytes
            try:
                image_bytes = await self.coordinator.client.async_get_sentry_image(
                    event_id, camera
                )
            except (StarPilotError, ValueError) as err:
                _LOGGER.debug(
                    "Unable to fetch Sentry image %s/%s: %s", event_id, camera, err
                )
                return None

            self._cached_key = key
            self._cached_bytes = image_bytes
            self._image_ts = ts
            return self._cached_bytes
