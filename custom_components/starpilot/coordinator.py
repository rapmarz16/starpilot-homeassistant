"""Adaptive, battery-safe DataUpdateCoordinator for StarPilot."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import logging
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .api import (
    StarPilotActionError,
    StarPilotAuthError,
    StarPilotConnectionError,
    StarPilotError,
    StarPilotGalaxyClient,
)
from .const import (
    CONF_ACTIVE_SCAN_INTERVAL,
    CONF_DEVICE_NAME,
    CONF_ENABLE_SENTRY_POLLING,
    CONF_HEAVY_SCAN_INTERVAL,
    CONF_LOW_VOLTAGE_THRESHOLD,
    CONF_OFFLINE_SCAN_INTERVAL,
    CONF_PARKED_POLL_MODE,
    CONF_PARKED_SCAN_INTERVAL,
    DEFAULT_ACTIVE_SCAN_INTERVAL,
    DEFAULT_ENABLE_SENTRY_POLLING,
    DEFAULT_HEAVY_SCAN_INTERVAL,
    DEFAULT_LOW_VOLTAGE_THRESHOLD,
    DEFAULT_NAME,
    DEFAULT_OFFLINE_SCAN_INTERVAL,
    DEFAULT_PARKED_POLL_MODE,
    DEFAULT_PARKED_SCAN_INTERVAL,
    DOMAIN,
    PARKED_MODE_HEARTBEAT_ONLY,
    PARKED_MODE_NORMAL,
    PARKED_MODE_PAUSE,
    STATE_DRIVING,
    STATE_OFFLINE,
    STATE_PARKED,
    STATE_STANDBY,
)

_LOGGER = logging.getLogger(__name__)


@dataclass
class StarPilotData:
    """Snapshot of all StarPilot data cached across online/offline transitions."""

    online: bool = False
    active_endpoint: str | None = None
    vehicle_state: str = STATE_OFFLINE
    device_name: str = DEFAULT_NAME
    device_type: str | None = None
    last_seen: datetime | None = None
    low_voltage_backoff: bool = False
    parked_polling_paused: bool = False

    device_state: dict[str, Any] = field(default_factory=dict)
    system_summary: dict[str, Any] = field(default_factory=dict)
    drive_stats: dict[str, Any] = field(default_factory=dict)
    software_status: dict[str, Any] = field(default_factory=dict)
    model_status: dict[str, Any] = field(default_factory=dict)
    map_status: dict[str, Any] = field(default_factory=dict)
    map_operation: dict[str, Any] = field(default_factory=dict)
    navigation_status: dict[str, Any] = field(default_factory=dict)
    sentry_events: dict[str, Any] = field(default_factory=dict)
    sentry_notifications: dict[str, Any] = field(default_factory=dict)
    crash_reports: dict[str, Any] = field(default_factory=dict)
    galaxy_status: dict[str, Any] = field(default_factory=dict)


class StarPilotDataUpdateCoordinator(DataUpdateCoordinator[StarPilotData]):
    """Coordinate tiered, battery-safe polling of StarPilot's Galaxy API."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: StarPilotGalaxyClient,
        entry: ConfigEntry,
    ) -> None:
        self.client = client
        self.entry = entry
        self._last_heavy_sync: float = 0.0
        self._parked_post_drive_synced: bool = False
        self._prev_vehicle_state: str = STATE_OFFLINE
        self._force_full_next: bool = True
        self._has_logged_offline: bool = False

        initial_name = entry.data.get(CONF_DEVICE_NAME) or entry.title or DEFAULT_NAME
        self._cached = StarPilotData(device_name=initial_name)

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=timedelta(seconds=self.active_scan_interval),
        )

    # ------------------------------------------------------------------
    # Configurable options (with safe defaults)
    # ------------------------------------------------------------------

    @property
    def active_scan_interval(self) -> int:
        """Polling interval (s) while driving or in standby."""
        return int(
            self.entry.options.get(
                CONF_ACTIVE_SCAN_INTERVAL, DEFAULT_ACTIVE_SCAN_INTERVAL
            )
        )

    @property
    def heavy_scan_interval(self) -> int:
        """Minimum interval (s) between heavy endpoint refreshes while active."""
        return int(
            self.entry.options.get(
                CONF_HEAVY_SCAN_INTERVAL, DEFAULT_HEAVY_SCAN_INTERVAL
            )
        )

    @property
    def parked_poll_mode(self) -> str:
        """How to poll when the vehicle is parked."""
        return str(
            self.entry.options.get(CONF_PARKED_POLL_MODE, DEFAULT_PARKED_POLL_MODE)
        )

    @property
    def parked_scan_interval(self) -> int:
        """Polling interval (s) while parked."""
        return int(
            self.entry.options.get(
                CONF_PARKED_SCAN_INTERVAL, DEFAULT_PARKED_SCAN_INTERVAL
            )
        )

    @property
    def offline_scan_interval(self) -> int:
        """Polling interval (s) while device is offline/unreachable."""
        return int(
            self.entry.options.get(
                CONF_OFFLINE_SCAN_INTERVAL, DEFAULT_OFFLINE_SCAN_INTERVAL
            )
        )

    @property
    def low_voltage_threshold(self) -> float:
        """12V battery threshold below which parked polling backs off."""
        return float(
            self.entry.options.get(
                CONF_LOW_VOLTAGE_THRESHOLD, DEFAULT_LOW_VOLTAGE_THRESHOLD
            )
        )

    @property
    def enable_sentry_polling(self) -> bool:
        """Whether to poll Sentry Mode events and notifications."""
        return bool(
            self.entry.options.get(
                CONF_ENABLE_SENTRY_POLLING, DEFAULT_ENABLE_SENTRY_POLLING
            )
        )

    def _ha_timezone(self) -> str:
        """Return Home Assistant's configured IANA timezone."""
        return str(getattr(self.hass.config, "time_zone", None) or "UTC")

    async def async_request_full_refresh(self) -> None:
        """Force a full refresh across all endpoints on the next update."""
        self._force_full_next = True
        self._parked_post_drive_synced = False
        await self.async_request_refresh()

    async def _safe_fetch(self, label: str, coro: Any) -> Any | None:
        """Fetch an optional endpoint without failing the entire coordinator tick."""
        try:
            return await coro
        except StarPilotAuthError:
            raise
        except (StarPilotConnectionError, StarPilotActionError, StarPilotError) as err:
            _LOGGER.debug("Optional StarPilot endpoint %s unavailable: %s", label, err)
            return None

    async def _async_update_data(self) -> StarPilotData:
        """Poll StarPilot using adaptive, battery-safe tiered intervals."""
        force_full = self._force_full_next
        self._force_full_next = False

        # Step 1: Tiny lightweight heartbeat probe (/api/device/state)
        try:
            device_state = await self.client.async_get_device_state()
        except StarPilotAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except StarPilotConnectionError as err:
            if not self._has_logged_offline:
                _LOGGER.info(
                    "StarPilot '%s' is offline (%s); preserving cached statistics",
                    self._cached.device_name,
                    err,
                )
                self._has_logged_offline = True
            self._cached.online = False
            self._cached.vehicle_state = STATE_OFFLINE
            self._cached.device_state = {"state": STATE_OFFLINE, "maxAgeMs": 0}
            self._cached.parked_polling_paused = False
            self._prev_vehicle_state = STATE_OFFLINE
            self.update_interval = timedelta(seconds=self.offline_scan_interval)
            return self._cached

        # Device is reachable!
        if self._has_logged_offline:
            _LOGGER.info(
                "StarPilot '%s' is back online via %s",
                self._cached.device_name,
                self.client.active_endpoint.mode,
            )
            self._has_logged_offline = False

        raw_state = device_state.get("state")
        if raw_state in (STATE_DRIVING, STATE_STANDBY, STATE_PARKED):
            vehicle_state = raw_state
        else:
            vehicle_state = STATE_STANDBY

        now_mono = time.monotonic()
        self._cached.online = True
        self._cached.active_endpoint = self.client.active_endpoint.mode
        self._cached.vehicle_state = vehicle_state
        self._cached.device_state = device_state
        self._cached.last_seen = datetime.now(timezone.utc)

        transitioned_to_parked = (
            vehicle_state == STATE_PARKED
            and self._prev_vehicle_state in (STATE_DRIVING, STATE_STANDBY)
        )
        if vehicle_state != STATE_PARKED:
            self._parked_post_drive_synced = False
            self._cached.parked_polling_paused = False
            self._cached.low_voltage_backoff = False

        # Step 2: Decide which endpoint tiers to poll based on vehicle state & battery policy
        if vehicle_state == STATE_PARKED:
            self.update_interval = timedelta(seconds=self.parked_scan_interval)
            mode = self.parked_poll_mode

            # Always do one clean post-drive sync when entering parked (or on forced refresh)
            need_initial_parked_sync = (
                force_full or transitioned_to_parked or not self._parked_post_drive_synced
            )

            if mode == PARKED_MODE_PAUSE and not need_initial_parked_sync:
                # Battery-saver mode: heartbeat already succeeded; skip all other endpoints.
                self._cached.parked_polling_paused = True
                self._prev_vehicle_state = vehicle_state
                return self._cached

            self._cached.parked_polling_paused = False

            # Check system summary (for 12V battery voltage safeguard)
            summary = await self._safe_fetch(
                "system_summary", self.client.async_get_system_summary()
            )
            if summary is not None:
                self._apply_system_summary(summary)

            voltage = self._cached.system_summary.get("batteryVoltage")
            low_voltage = (
                isinstance(voltage, (int, float))
                and voltage > 0
                and voltage < self.low_voltage_threshold
            )
            self._cached.low_voltage_backoff = low_voltage

            if low_voltage and not force_full:
                _LOGGER.warning(
                    "StarPilot '%s' parked battery voltage is %.2fV (< %.2fV); "
                    "throttling non-essential polling to protect 12V battery",
                    self._cached.device_name,
                    voltage,
                    self.low_voltage_threshold,
                )
                self._parked_post_drive_synced = True
                self._prev_vehicle_state = vehicle_state
                return self._cached

            if need_initial_parked_sync or mode == PARKED_MODE_NORMAL:
                await self._poll_navigation()
                await self._poll_heavy(now_mono)
                self._parked_post_drive_synced = True
            elif mode == PARKED_MODE_HEARTBEAT_ONLY:
                # In heartbeat_only mode, optionally keep Sentry alerts fresh while skipping
                # heavier drive stats / software / map polls.
                if self.enable_sentry_polling:
                    await self._poll_sentry()
        else:
            # Active (driving or standby)
            self.update_interval = timedelta(seconds=self.active_scan_interval)

            summary = await self._safe_fetch(
                "system_summary", self.client.async_get_system_summary()
            )
            if summary is not None:
                self._apply_system_summary(summary)

            await self._poll_navigation()

            heavy_due = (
                force_full
                or self._last_heavy_sync == 0.0
                or (now_mono - self._last_heavy_sync) >= self.heavy_scan_interval
            )
            if heavy_due:
                await self._poll_heavy(now_mono)

        self._prev_vehicle_state = vehicle_state
        return self._cached

    def _apply_system_summary(self, summary: dict[str, Any]) -> None:
        """Update cached system summary and hardware model metadata."""
        self._cached.system_summary = summary
        if isinstance(summary.get("deviceType"), str) and summary["deviceType"]:
            self._cached.device_type = summary["deviceType"]

    async def _poll_navigation(self) -> None:
        """Poll live GPS & navigation status."""
        nav = await self._safe_fetch(
            "navigation_status", self.client.async_get_navigation_status()
        )
        if nav is not None:
            self._cached.navigation_status = nav

    async def _poll_sentry(self) -> None:
        """Poll Sentry Mode events and notification toggles."""
        events = await self._safe_fetch(
            "sentry_events", self.client.async_get_sentry_events()
        )
        if events is not None:
            self._cached.sentry_events = events

        notifications = await self._safe_fetch(
            "sentry_notifications", self.client.async_get_sentry_notifications()
        )
        if notifications is not None:
            self._cached.sentry_notifications = notifications

    async def _poll_heavy(self, now_mono: float) -> None:
        """Poll slower-changing analytics, software, models, maps, crash reports, and Sentry."""
        tz = self._ha_timezone()

        name = await self._safe_fetch("device_name", self.client.async_get_device_name())
        if isinstance(name, str) and name:
            self._cached.device_name = name

        stats = await self._safe_fetch(
            "drive_stats", self.client.async_get_drive_stats(timezone=tz)
        )
        if stats is not None:
            self._cached.drive_stats = stats

        software = await self._safe_fetch(
            "software_status", self.client.async_get_software_status()
        )
        if software is not None:
            self._cached.software_status = software

        models = await self._safe_fetch(
            "model_status", self.client.async_get_model_status()
        )
        if models is not None:
            self._cached.model_status = models

        map_status = await self._safe_fetch(
            "map_status", self.client.async_get_map_status()
        )
        if map_status is not None:
            self._cached.map_status = map_status

        map_op = await self._safe_fetch(
            "map_operation", self.client.async_get_map_operation()
        )
        if map_op is not None:
            self._cached.map_operation = map_op

        crashes = await self._safe_fetch(
            "crash_reports", self.client.async_get_crash_reports()
        )
        if crashes is not None:
            self._cached.crash_reports = crashes

        galaxy = await self._safe_fetch(
            "galaxy_status", self.client.async_get_galaxy_status()
        )
        if galaxy is not None:
            self._cached.galaxy_status = galaxy

        if self.enable_sentry_polling:
            await self._poll_sentry()

        self._last_heavy_sync = now_mono
