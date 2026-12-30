"""Adaptive, battery-safe DataUpdateCoordinator for StarPilot."""

from __future__ import annotations

import asyncio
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
    LOW_VOLTAGE_MIN_INTERVAL,
    MAX_POST_DRIVE_RETRIES,
    MIN_12V_BUS_VOLTAGE,
    PARKED_MODE_HEARTBEAT_ONLY,
    PARKED_MODE_NORMAL,
    PARKED_MODE_PAUSE,
    PAUSE_VOLTAGE_CHECK_INTERVAL,
    STALE_VOLTAGE_MAX_AGE,
    STATE_DRIVING,
    STATE_OFFLINE,
    STATE_PARKED,
    STATE_STANDBY,
    STATE_UNKNOWN,
    TICK_DEADLINE_SECONDS,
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
    last_voltage_at: float | None = None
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
        self._last_voltage_check: float = 0.0
        self._parked_post_drive_synced: bool = False
        self._parked_drive_stats_retries: int = 0
        self._prev_vehicle_state: str = STATE_OFFLINE
        self._force_full_next: bool = True
        self._has_logged_offline: bool = False
        self._has_logged_low_voltage: bool = False
        self._software_followup_task: asyncio.Task[Any] | None = None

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
        return int(
            self.entry.options.get(
                CONF_ACTIVE_SCAN_INTERVAL, DEFAULT_ACTIVE_SCAN_INTERVAL
            )
        )

    @property
    def heavy_scan_interval(self) -> int:
        return int(
            self.entry.options.get(
                CONF_HEAVY_SCAN_INTERVAL, DEFAULT_HEAVY_SCAN_INTERVAL
            )
        )

    @property
    def parked_poll_mode(self) -> str:
        return str(
            self.entry.options.get(CONF_PARKED_POLL_MODE, DEFAULT_PARKED_POLL_MODE)
        )

    @property
    def parked_scan_interval(self) -> int:
        return int(
            self.entry.options.get(
                CONF_PARKED_SCAN_INTERVAL, DEFAULT_PARKED_SCAN_INTERVAL
            )
        )

    @property
    def offline_scan_interval(self) -> int:
        return int(
            self.entry.options.get(
                CONF_OFFLINE_SCAN_INTERVAL, DEFAULT_OFFLINE_SCAN_INTERVAL
            )
        )

    @property
    def low_voltage_threshold(self) -> float:
        return float(
            self.entry.options.get(
                CONF_LOW_VOLTAGE_THRESHOLD, DEFAULT_LOW_VOLTAGE_THRESHOLD
            )
        )

    @property
    def enable_sentry_polling(self) -> bool:
        return bool(
            self.entry.options.get(
                CONF_ENABLE_SENTRY_POLLING, DEFAULT_ENABLE_SENTRY_POLLING
            )
        )

    @property
    def voltage_is_fresh(self) -> bool:
        """Return True if a recent 12V battery reading is available."""
        ts = self._cached.last_voltage_at
        return ts is not None and (time.monotonic() - ts) <= STALE_VOLTAGE_MAX_AGE

    def _ha_timezone(self) -> str:
        return str(getattr(self.hass.config, "time_zone", None) or "UTC")

    async def async_request_full_refresh(self) -> None:
        """Force a full refresh across all endpoints on the next update."""
        self._force_full_next = True
        self._parked_post_drive_synced = False
        self._parked_drive_stats_retries = 0
        await self.async_request_refresh()

    async def async_refresh_navigation(self) -> None:
        """Refresh only navigation status after a destination push/clear."""
        try:
            nav = await self.client.async_get_navigation_status()
        except StarPilotError:
            return
        self._cached.navigation_status = nav
        self.async_set_updated_data(self._cached)

    async def async_refresh_software(self) -> None:
        """Refresh only software status after checking/starting an update."""
        try:
            sw = await self.client.async_get_software_status()
        except StarPilotError:
            return
        self._cached.software_status = sw
        self.async_set_updated_data(self._cached)

    @staticmethod
    def _is_updater_busy(software_status: dict[str, Any]) -> bool:
        """Return True when StarPilot's updater is actively checking, downloading, or applying."""
        updater = software_status.get("updater")
        if not isinstance(updater, dict):
            return False
        raw_state = updater.get("state")
        if isinstance(raw_state, str) and raw_state.strip().lower() not in ("", "idle"):
            return True
        fast = updater.get("fast")
        if isinstance(fast, dict):
            stage = fast.get("stage")
            if stage in (
                "preparing",
                "fetching",
                "validating",
                "applying",
                "agnos",
                "submodules",
                "rebooting",
                "finalizing",
            ):
                return True
            check = fast.get("check")
            if isinstance(check, dict) and check.get("state") == "checking":
                return True
        return False

    def schedule_software_followup_refreshes(
        self, delays: tuple[float, ...] = (5.0, 15.0)
    ) -> None:
        """Schedule background software-status refreshes so updater feedback updates live."""
        if (
            self._software_followup_task is not None
            and not self._software_followup_task.done()
        ):
            self._software_followup_task.cancel()

        async def _followup() -> None:
            elapsed = 0.0
            try:
                for target_delay in delays:
                    wait = max(0.0, target_delay - elapsed)
                    if wait > 0:
                        await asyncio.sleep(wait)
                    elapsed = target_delay
                    if not self._cached.online:
                        return
                    await self.async_refresh_software()

                # Keep polling briefly (up to 2 extra checks) if a download/install is still running.
                for _ in range(2):
                    if not self._cached.online or not self._is_updater_busy(
                        self._cached.software_status
                    ):
                        return
                    await asyncio.sleep(15.0)
                    if not self._cached.online:
                        return
                    await self.async_refresh_software()
            except asyncio.CancelledError:
                return

        self._software_followup_task = asyncio.create_task(_followup())

    def async_cancel_pending_tasks(self) -> None:
        """Cancel any scheduled follow-up background tasks on unload."""
        if (
            self._software_followup_task is not None
            and not self._software_followup_task.done()
        ):
            self._software_followup_task.cancel()
        self._software_followup_task = None

    async def _safe_fetch(self, label: str, coro: Any) -> Any | None:
        """Fetch an optional endpoint.

        Re-raises StarPilotAuthError (triggers reauth) and StarPilotConnectionError
        (aborts tick cleanly so dropped links don't stall for minutes).
        """
        try:
            return await coro
        except (StarPilotAuthError, StarPilotConnectionError):
            raise
        except (StarPilotActionError, StarPilotError) as err:
            _LOGGER.debug("Optional StarPilot endpoint %s unavailable: %s", label, err)
            return None

    def _mark_offline(self, reason: str) -> StarPilotData:
        """Transition cached state cleanly to offline while preserving historical stats."""
        if not self._has_logged_offline:
            _LOGGER.info(
                "StarPilot '%s' is offline (%s); preserving cached statistics",
                self._cached.device_name,
                reason,
            )
            self._has_logged_offline = True
        self._cached.online = False
        self._cached.vehicle_state = STATE_OFFLINE
        self._cached.device_state = {"state": STATE_OFFLINE, "maxAgeMs": 0}
        self._cached.parked_polling_paused = False
        self._cached.low_voltage_backoff = False
        self._has_logged_low_voltage = False
        # Clear parked post-drive flag so offline -> parked (LAN arrival) always syncs!
        self._parked_post_drive_synced = False
        self._parked_drive_stats_retries = 0
        self._prev_vehicle_state = STATE_OFFLINE
        self.update_interval = timedelta(seconds=self.offline_scan_interval)
        return self._cached

    async def _async_update_data(self) -> StarPilotData:
        """Poll StarPilot using adaptive, battery-safe tiered intervals."""
        force_full = self._force_full_next
        self._force_full_next = False

        try:
            async with asyncio.timeout(TICK_DEADLINE_SECONDS):
                return await self._poll_tick(force_full=force_full)
        except StarPilotAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except (StarPilotConnectionError, TimeoutError) as err:
            return self._mark_offline(str(err) or type(err).__name__)

    async def _poll_tick(self, *, force_full: bool) -> StarPilotData:
        """Execute one bounded coordinator poll tick."""
        # Step 1: Tiny lightweight heartbeat probe (/api/device/state)
        device_state = await self.client.async_get_device_state()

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
            # Never coerce stale/null evidence into standby (avoids 30s parked polling & false arrival).
            vehicle_state = STATE_UNKNOWN

        now_mono = time.monotonic()
        self._cached.online = True
        self._cached.active_endpoint = self.client.active_endpoint.mode
        self._cached.vehicle_state = vehicle_state
        self._cached.device_state = device_state
        self._cached.last_seen = datetime.now(timezone.utc)

        if vehicle_state == STATE_UNKNOWN:
            # Keep parked cadence if previously parked/offline/unknown; don't reset arrival flags.
            if self._prev_vehicle_state in (STATE_PARKED, STATE_OFFLINE, STATE_UNKNOWN):
                self.update_interval = timedelta(seconds=self.parked_scan_interval)
            self._prev_vehicle_state = STATE_UNKNOWN
            return self._cached

        arrived_parked = (
            vehicle_state == STATE_PARKED
            and self._prev_vehicle_state in (STATE_DRIVING, STATE_STANDBY, STATE_OFFLINE)
        )
        if arrived_parked:
            self._parked_post_drive_synced = False
            self._parked_drive_stats_retries = 0

        if vehicle_state != STATE_PARKED:
            self._parked_post_drive_synced = False
            self._parked_drive_stats_retries = 0
            self._cached.parked_polling_paused = False
            self._cached.low_voltage_backoff = False
            self._has_logged_low_voltage = False

        # Step 2: Vehicle-state & battery-safe polling dispatch
        if vehicle_state == STATE_PARKED:
            await self._poll_parked(now_mono, force_full=force_full)
        else:
            await self._poll_active(now_mono, force_full=force_full)

        self._prev_vehicle_state = vehicle_state
        return self._cached

    async def _poll_parked(self, now_mono: float, *, force_full: bool) -> None:
        """Handle parked polling with 12V battery protection and reliable post-drive sync."""
        self.update_interval = timedelta(seconds=self.parked_scan_interval)
        mode = self.parked_poll_mode

        need_post_drive_sync = (
            force_full
            or (
                not self._parked_post_drive_synced
                and self._parked_drive_stats_retries < MAX_POST_DRIVE_RETRIES
            )
        )
        need_voltage_check = (
            force_full
            or need_post_drive_sync
            or mode != PARKED_MODE_PAUSE
            or (now_mono - self._last_voltage_check) >= PAUSE_VOLTAGE_CHECK_INTERVAL
        )

        if mode == PARKED_MODE_PAUSE and not need_voltage_check:
            self._cached.parked_polling_paused = True
            return

        # Always fetch lightweight system_summary when due so 12V voltage stays accurate even in pause mode!
        summary = await self._safe_fetch(
            "system_summary", self.client.async_get_system_summary()
        )
        if summary is not None:
            self._apply_system_summary(summary, now_mono)

        voltage = self._cached.system_summary.get("batteryVoltage")
        # Readings <= 7.5V indicate 5V USB-C bench/accessory power, not a 12V vehicle battery.
        low_voltage = (
            isinstance(voltage, (int, float))
            and voltage > MIN_12V_BUS_VOLTAGE
            and voltage < self.low_voltage_threshold
        )
        self._cached.low_voltage_backoff = low_voltage

        if low_voltage:
            if not self._has_logged_low_voltage:
                _LOGGER.warning(
                    "StarPilot '%s' parked battery voltage is %.2fV (< %.2fV); "
                    "throttling polling to protect 12V battery",
                    self._cached.device_name,
                    voltage,
                    self.low_voltage_threshold,
                )
                self._has_logged_low_voltage = True
            self.update_interval = timedelta(
                seconds=max(self.parked_scan_interval * 2, LOW_VOLTAGE_MIN_INTERVAL)
            )
            if not force_full:
                # Leave _parked_post_drive_synced pending so it runs once voltage recovers!
                return
        else:
            self._has_logged_low_voltage = False

        if mode == PARKED_MODE_PAUSE and not need_post_drive_sync:
            self._cached.parked_polling_paused = True
            return

        self._cached.parked_polling_paused = False

        if need_post_drive_sync:
            if self._parked_drive_stats_retries == 0 or force_full:
                await self._poll_navigation()
                drive_stats = await self._poll_heavy(now_mono)
            else:
                # Retry ONLY drive_stats while StarPilot finishes background route analysis!
                drive_stats = await self._safe_fetch(
                    "drive_stats",
                    self.client.async_get_drive_stats(timezone=self._ha_timezone()),
                )
                if drive_stats is not None:
                    self._cached.drive_stats = drive_stats

            self._parked_drive_stats_retries += 1
            if self._drive_stats_settled(drive_stats):
                self._parked_post_drive_synced = True
        elif mode == PARKED_MODE_NORMAL:
            await self._poll_navigation()
            await self._poll_heavy(now_mono)
        elif mode == PARKED_MODE_HEARTBEAT_ONLY:
            if self.enable_sentry_polling:
                await self._poll_sentry()

    async def _poll_active(self, now_mono: float, *, force_full: bool) -> None:
        """Handle driving/standby polling (fast vitals/GPS + periodic heavy stats)."""
        self.update_interval = timedelta(seconds=self.active_scan_interval)

        summary = await self._safe_fetch(
            "system_summary", self.client.async_get_system_summary()
        )
        if summary is not None:
            self._apply_system_summary(summary, now_mono)

        await self._poll_navigation()

        heavy_due = (
            force_full
            or self._last_heavy_sync == 0.0
            or (now_mono - self._last_heavy_sync) >= self.heavy_scan_interval
        )
        if heavy_due:
            await self._poll_heavy(now_mono)

    @staticmethod
    def _drive_stats_settled(drive_stats: dict[str, Any] | None) -> bool:
        """Return True when drive_stats succeeded and StarPilot finished background analysis."""
        if not isinstance(drive_stats, dict) or not drive_stats:
            return False
        analysis = drive_stats.get("analysis")
        if not isinstance(analysis, dict):
            return True
        return analysis.get("state") in ("ready", "failed", None)

    def _apply_system_summary(self, summary: dict[str, Any], now_mono: float) -> None:
        """Update cached system summary, voltage freshness timestamp, and hardware model."""
        self._cached.system_summary = summary
        if isinstance(summary.get("batteryVoltage"), (int, float)):
            self._cached.last_voltage_at = now_mono
            self._last_voltage_check = now_mono
        if isinstance(summary.get("deviceType"), str) and summary["deviceType"]:
            self._cached.device_type = summary["deviceType"]

    async def _poll_navigation(self) -> None:
        nav = await self._safe_fetch(
            "navigation_status", self.client.async_get_navigation_status()
        )
        if nav is not None:
            self._cached.navigation_status = nav

    async def _poll_sentry(self) -> None:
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

    async def _poll_heavy(self, now_mono: float) -> dict[str, Any] | None:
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
        return stats
