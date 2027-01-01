"""Adaptive, battery-safe DataUpdateCoordinator for StarPilot."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import logging
import math
import secrets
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
    StarPilotRateLimitError,
)
from .const import (
    CONF_ACTIVE_SCAN_INTERVAL,
    CONF_ARRIVAL_LEAD_MINUTES,
    CONF_CONNECTION_MODE,
    CONF_DEVICE_NAME,
    CONF_ENABLE_SENTRY_POLLING,
    CONF_HEAVY_SCAN_INTERVAL,
    CONF_LOW_VOLTAGE_THRESHOLD,
    CONF_OFFLINE_SCAN_INTERVAL,
    CONF_PARKED_POLL_MODE,
    CONF_PARKED_SCAN_INTERVAL,
    CONN_ZEROG,
    DEFAULT_ACTIVE_SCAN_INTERVAL,
    DEFAULT_ARRIVAL_LEAD_MINUTES,
    DEFAULT_ENABLE_SENTRY_POLLING,
    DEFAULT_HEAVY_SCAN_INTERVAL,
    DEFAULT_LOW_VOLTAGE_THRESHOLD,
    DEFAULT_NAME,
    DEFAULT_OFFLINE_SCAN_INTERVAL,
    DEFAULT_PARKED_POLL_MODE,
    DEFAULT_PARKED_SCAN_INTERVAL,
    DEFAULT_REQUEST_TIMEOUT,
    DOMAIN,
    EVENT_DRIVE_FINISHED,
    LOW_VOLTAGE_MIN_INTERVAL,
    MAX_POST_DRIVE_RETRIES,
    MAX_ZEROG_QUEUED_COMMANDS,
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
    VOLTAGE_TRANSIENT_COLD_FLOOR,
    VOLTAGE_TRANSIENT_DROP_DELTA,
    ZEROG_COMMAND_TTL_SECONDS,
    ZEROG_STALE_MIN_SECONDS,
)
from .insights import HealthMonitor, JourneyTracker, build_drive_event_payload

_LOGGER = logging.getLogger(__name__)
_MAX_OPTIONAL_CONN_ERRORS_PER_TICK = 2
_MAX_CONCURRENT_HEAVY_REQUESTS = 3
_ERROR_LOG_COOLDOWN_SECONDS = 300.0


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
    arriving: bool = False
    eta_home_seconds: float | None = None
    eta_home_source: str | None = None
    distance_to_home_m: float | None = None
    health_alerts: tuple[str, ...] = ()
    native_storage_used_percent: float | None = None
    storage_source: str | None = None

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
        client: StarPilotGalaxyClient | None,
        entry: ConfigEntry,
    ) -> None:
        self.client = client
        self.entry = entry
        self._last_heavy_sync: float | None = None
        self._last_voltage_check: float | None = None
        self._last_zerog_push_mono: float | None = None
        self._zerog_push_generation: int = 0
        self._zerog_push_interval: int = DEFAULT_ACTIVE_SCAN_INTERVAL
        self._zerog_parked_interval: int = 900
        self._zerog_allow_software_updates: bool = False
        self._zerog_commands: list[tuple[float, str, dict[str, Any]]] = []
        self._zerog_inflight: dict[str, tuple[float, dict[str, Any]]] = {}
        self._parked_post_drive_synced: bool = False
        self._parked_drive_stats_retries: int = 0
        self._parked_ready_confirm_pending: bool = False
        self._last_synced_route_id: str | None = None
        self._prev_vehicle_state: str = STATE_OFFLINE
        self._force_full_next: bool = True
        self._has_succeeded_once: bool = False
        self._consecutive_auth_errors: int = 0
        self._tick_optional_conn_errors: int = 0
        self._tick_rate_limited: bool = False
        self._last_error_log_mono: float | None = None
        self._pending_low_voltage: float | None = None
        self._has_logged_offline: bool = False
        self._has_logged_low_voltage: bool = False
        self._software_followup_task: asyncio.Task[Any] | None = None
        self._journey = JourneyTracker()
        self._health = HealthMonitor()
        self._drive_listeners: list[Callable[[dict[str, Any]], None]] = []
        self._announced_route_id: str | None = None
        self.cameras: dict[str, Any] = {}
        self.sentry_image: Any | None = None

        initial_name = entry.data.get(CONF_DEVICE_NAME) or entry.title or DEFAULT_NAME
        self._cached = StarPilotData(
            device_name=initial_name,
            active_endpoint=CONN_ZEROG if self.is_zerog_mode else None,
        )

        try:
            super().__init__(
                hass,
                _LOGGER,
                config_entry=entry,
                name=f"{DOMAIN}_{entry.entry_id}",
                update_interval=timedelta(seconds=self.active_scan_interval),
            )
        except TypeError:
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
    def arrival_lead_minutes(self) -> int:
        return int(
            self.entry.options.get(
                CONF_ARRIVAL_LEAD_MINUTES, DEFAULT_ARRIVAL_LEAD_MINUTES
            )
        )

    def async_add_drive_listener(
        self, listener: Callable[[dict[str, Any]], None]
    ) -> Callable[[], None]:
        """Subscribe to finished-drive events and return an unsubscribe callback."""
        self._drive_listeners.append(listener)

        def _remove() -> None:
            if listener in self._drive_listeners:
                self._drive_listeners.remove(listener)

        return _remove

    def _resolve_home_zone(self) -> tuple[tuple[float, float] | None, float]:
        """Read Home Assistant's zone.home coordinates and radius safely."""
        states = getattr(self.hass, "states", None)
        zone = states.get("zone.home") if states is not None and hasattr(states, "get") else None
        attrs = getattr(zone, "attributes", None) if zone is not None else None
        lat = self._finite_number(attrs.get("latitude")) if isinstance(attrs, dict) else None
        lon = self._finite_number(attrs.get("longitude")) if isinstance(attrs, dict) else None
        radius = self._finite_number(attrs.get("radius")) if isinstance(attrs, dict) else None

        if lat is None or lon is None:
            cfg = getattr(self.hass, "config", None)
            lat = self._finite_number(getattr(cfg, "latitude", None))
            lon = self._finite_number(getattr(cfg, "longitude", None))

        if lat is None or lon is None or not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            return None, 100.0
        return (lat, lon), float(radius) if radius is not None and radius > 0 else 100.0

    def _refresh_insights(self, now_mono: float) -> None:
        """Update journey ETA/arriving state and hysteresis-filtered health alerts."""
        home_center, home_radius = self._resolve_home_zone()
        snap = self._journey.update(
            now_mono,
            vehicle_state=self._cached.vehicle_state,
            navigation_status=self._cached.navigation_status,
            home_center=home_center,
            home_radius=home_radius,
            lead_seconds=float(self.arrival_lead_minutes) * 60.0,
        )
        self._cached.arriving = snap.arriving
        self._cached.eta_home_seconds = snap.eta_seconds
        self._cached.eta_home_source = snap.eta_source
        self._cached.distance_to_home_m = snap.distance_to_home_m

        self._cached.health_alerts = self._health.update(
            now_mono,
            vehicle_state=self._cached.vehicle_state,
            system_summary=self._cached.system_summary,
            low_voltage_threshold=self.low_voltage_threshold,
        )

    def _maybe_emit_drive_finished(self) -> None:
        """Emit a finished-drive event once per newly analyzed completed route."""
        if (
            self._cached.vehicle_state == STATE_DRIVING
            or not self._drive_stats_settled(self._cached.drive_stats)
        ):
            return
        extracted = build_drive_event_payload(self._cached.drive_stats)
        if extracted is None:
            return
        route_id, payload = extracted
        if self._announced_route_id is None:
            # First settled route after startup seeds deduplication without firing historical drives.
            self._announced_route_id = route_id
            return
        if route_id == self._announced_route_id:
            return

        self._announced_route_id = route_id
        bus = getattr(self.hass, "bus", None)
        if bus is not None and hasattr(bus, "async_fire"):
            bus.async_fire(
                EVENT_DRIVE_FINISHED,
                {
                    "entry_id": self.entry.entry_id,
                    "device_name": self._cached.device_name,
                    **payload,
                },
            )
        for listener in list(self._drive_listeners):
            listener(dict(payload))

    @property
    def is_zerog_mode(self) -> bool:
        """Return True when this entry uses ZeroG push as its primary connection."""
        return self.entry.data.get(CONF_CONNECTION_MODE) == CONN_ZEROG

    @property
    def zerog_stale_timeout(self) -> float:
        """State-aware seconds without a ZeroG push before marking offline or polling fallback."""
        if self._cached.vehicle_state == STATE_DRIVING:
            return max(float(self._zerog_push_interval) * 4.0, ZEROG_STALE_MIN_SECONDS)
        return max(float(self._zerog_parked_interval) * 1.5, ZEROG_STALE_MIN_SECONDS)

    @property
    def zerog_command_ttl(self) -> float:
        """Seconds a queued ZeroG command stays valid (aligned to parked check-in cadence)."""
        return max(float(self._zerog_parked_interval) * 1.5, ZEROG_COMMAND_TTL_SECONDS)

    @property
    def _zerog_push_is_fresh(self) -> bool:
        return (
            self._last_zerog_push_mono is not None
            and (time.monotonic() - self._last_zerog_push_mono) < self.zerog_stale_timeout
        )

    @property
    def voltage_is_fresh(self) -> bool:
        """Return True if a recent 12V battery reading is available."""
        ts = self._cached.last_voltage_at
        return ts is not None and (time.monotonic() - ts) <= STALE_VOLTAGE_MAX_AGE

    def _ha_timezone(self) -> str:
        return str(getattr(self.hass.config, "time_zone", None) or "UTC")

    @staticmethod
    def _finite_number(value: Any) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        try:
            fval = float(value)
        except OverflowError:
            return None
        return fval if math.isfinite(fval) else None

    @staticmethod
    def _command_dedupe_key(command: dict[str, Any]) -> str:
        action = str(command.get("action") or "")
        if action == "set_sentry_alert":
            return f"set_sentry_alert:{command.get('alert', '')}"
        if action in ("send_destination", "clear_destination"):
            return "navigation"
        return action

    def _purge_zerog_commands(self, dedupe_key: str) -> None:
        """Remove queued/inflight ZeroG commands superseded by a newer direct command."""
        self._zerog_commands = [
            (exp, key, existing)
            for exp, key, existing in self._zerog_commands
            if key != dedupe_key
        ]
        for old_id, (_, old_cmd) in list(self._zerog_inflight.items()):
            if self._command_dedupe_key(old_cmd) == dedupe_key:
                self._zerog_inflight.pop(old_id, None)

    def queue_zerog_command(self, command: dict[str, Any]) -> str:
        """Queue a safe non-driving command with unique ID & proper deduplication."""
        now = time.monotonic()
        expires_at = now + self.zerog_command_ttl
        dedupe_key = self._command_dedupe_key(command)
        cmd = dict(command)
        cmd_id = cmd.get("id")
        if not isinstance(cmd_id, str) or not cmd_id:
            cmd_id = secrets.token_hex(6)
            cmd["id"] = cmd_id

        self._zerog_commands = [
            (exp, key, existing)
            for exp, key, existing in self._zerog_commands
            if exp > now and key != dedupe_key
        ]
        for old_id, (_, old_cmd) in list(self._zerog_inflight.items()):
            if self._command_dedupe_key(old_cmd) == dedupe_key:
                self._zerog_inflight.pop(old_id, None)

        if len(self._zerog_commands) >= MAX_ZEROG_QUEUED_COMMANDS:
            self._zerog_commands.pop(0)
        self._zerog_commands.append((expires_at, dedupe_key, cmd))
        return cmd_id

    def drain_zerog_commands(self, *, limit: int = 8) -> list[dict[str, Any]]:
        """Return up to `limit` unexpired queued/unacked commands without dropping overflow."""
        now = time.monotonic()
        self._zerog_inflight = {
            cid: (exp, cmd)
            for cid, (exp, cmd) in self._zerog_inflight.items()
            if exp > now
        }
        ready: list[dict[str, Any]] = []
        idempotent_actions = {
            "send_destination",
            "clear_destination",
            "set_sentry_alert",
            "check_updates",
            "sync_now",
        }
        for _exp, cmd in self._zerog_inflight.values():
            if len(ready) >= limit:
                break
            if cmd.get("action") in idempotent_actions:
                ready.append(dict(cmd))

        remaining: list[tuple[float, str, dict[str, Any]]] = []
        for exp, key, cmd in self._zerog_commands:
            if exp <= now:
                continue
            if len(ready) < limit:
                ready.append(dict(cmd))
                cid = cmd.get("id")
                if isinstance(cid, str) and cmd.get("action") in idempotent_actions:
                    self._zerog_inflight[cid] = (exp, dict(cmd))
            else:
                remaining.append((exp, key, cmd))
        self._zerog_commands = remaining
        return ready

    def async_handle_zerog_push(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        """Validate & atomically ingest a real-time push payload from the ZeroG bridge."""
        if not isinstance(payload, dict):
            raise ValueError("invalid_payload")

        # Validate & parse fields into locals before mutating self._cached atomically.
        galaxy = payload.get("galaxy") if isinstance(payload.get("galaxy"), dict) else {}

        # Optional bridge cadence & consent metadata so HA adapts staleness, TTL, and OTA guards
        cfg = payload.get("config")
        new_push_iv: int | None = None
        new_parked_iv: int | None = None
        new_allow_sw: bool | None = None
        if isinstance(cfg, dict):
            pi = self._finite_number(cfg.get("push_interval"))
            if pi is not None and 10 <= pi <= 600:
                new_push_iv = int(pi)
            pki = self._finite_number(cfg.get("parked_interval"))
            if pki is not None and 60 <= pki <= 3600:
                new_parked_iv = int(pki)
            if isinstance(cfg.get("allow_software_updates"), bool):
                new_allow_sw = cfg["allow_software_updates"]

        # Parse vehicle state (unknown stays unknown so mid-drive restarts never fake parked)
        galaxy_state = galaxy.get("device_state") if isinstance(galaxy.get("device_state"), dict) else None
        raw_state = galaxy_state.get("state") if galaxy_state is not None else None
        if raw_state not in (STATE_DRIVING, STATE_STANDBY, STATE_PARKED, STATE_UNKNOWN):
            raw_state = payload.get("vehicle_state")
        if raw_state not in (STATE_DRIVING, STATE_STANDBY, STATE_PARKED, STATE_UNKNOWN):
            if isinstance(payload.get("driving"), bool):
                raw_state = STATE_DRIVING if payload["driving"] else STATE_PARKED
            else:
                raw_state = STATE_UNKNOWN

        # Parse optional location safely (strict finite bounds before mutation)
        parsed_loc: dict[str, Any] | None = None
        loc = payload.get("location")
        if isinstance(loc, dict):
            lat = self._finite_number(loc.get("latitude"))
            lon = self._finite_number(loc.get("longitude"))
            if lat is not None and lon is not None and -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
                parsed_loc = {"latitude": lat, "longitude": lon, "source": "zerog"}
                acc = self._finite_number(loc.get("horizontalAccuracy"))
                if acc is not None and 0.0 <= acc <= 100_000.0:
                    parsed_loc["accuracy"] = int(acc)
                bearing = self._finite_number(loc.get("bearingDeg"))
                if bearing is not None:
                    parsed_loc["bearing"] = bearing

        # Parse native power telemetry safely
        native_mem_pct: float | None = None
        native_storage_pct: float | None = None
        power = payload.get("power")
        if isinstance(power, dict):
            mem_val = self._finite_number(power.get("memoryUsagePercent"))
            if mem_val is not None and 0.0 <= mem_val <= 100.0:
                native_mem_pct = round(mem_val, 1)
            free_val = self._finite_number(power.get("freeSpacePercent"))
            if free_val is not None and 0.0 <= free_val <= 100.0:
                native_storage_pct = round(max(0.0, min(100.0, 100.0 - free_val)), 1)

        # --- All validation succeeded; now apply state transition atomically ---
        now_mono = time.monotonic()
        self._last_zerog_push_mono = now_mono
        self._zerog_push_generation += 1
        self._has_succeeded_once = True
        self._consecutive_auth_errors = 0

        if new_push_iv is not None:
            self._zerog_push_interval = new_push_iv
        if new_parked_iv is not None:
            self._zerog_parked_interval = new_parked_iv
        if new_allow_sw is not None:
            self._zerog_allow_software_updates = new_allow_sw

        # Acknowledge any completed/failed commands reported by the ZeroG bridge
        cmd_results = payload.get("command_results")
        if isinstance(cmd_results, list):
            for entry in cmd_results:
                if not isinstance(entry, dict):
                    continue
                cid = entry.get("id")
                if isinstance(cid, str):
                    self._zerog_inflight.pop(cid, None)
                if entry.get("ok") is False:
                    _LOGGER.warning(
                        "StarPilot ZeroG command %s failed on device: %s",
                        cid,
                        entry.get("error", "unknown"),
                    )

        if self._has_logged_offline:
            _LOGGER.info(
                "StarPilot '%s' is back online via ZeroG push",
                self._cached.device_name,
            )
            self._has_logged_offline = False

        self._cached.online = True
        self._cached.active_endpoint = CONN_ZEROG
        self._cached.vehicle_state = raw_state
        normalized_device_state = (
            dict(galaxy_state) if galaxy_state is not None else {"maxAgeMs": 0}
        )
        normalized_device_state["state"] = raw_state
        self._cached.device_state = normalized_device_state
        self._cached.last_seen = datetime.now(UTC)
        self._cached.parked_polling_paused = False
        self._prev_vehicle_state = raw_state

        if isinstance(galaxy.get("device_name"), str) and galaxy["device_name"].strip():
            self._cached.device_name = galaxy["device_name"].strip()[:96]
        if isinstance(galaxy.get("system_summary"), dict) and galaxy["system_summary"]:
            self._apply_system_summary(dict(galaxy["system_summary"]), now_mono)
            self._cached.native_storage_used_percent = None
            self._cached.storage_source = "galaxy"
        else:
            if native_mem_pct is not None:
                summary = dict(self._cached.system_summary)
                mem = dict(summary.get("memory")) if isinstance(summary.get("memory"), dict) else {}
                mem["percent"] = native_mem_pct
                summary["memory"] = mem
                self._cached.system_summary = summary
            if native_storage_pct is not None:
                self._cached.native_storage_used_percent = native_storage_pct
                self._cached.storage_source = "native"

        if isinstance(galaxy.get("drive_stats"), dict) and galaxy["drive_stats"]:
            self._cached.drive_stats = dict(galaxy["drive_stats"])
            route_id = self._extract_last_route_id(self._cached.drive_stats)
            if route_id is not None:
                self._last_synced_route_id = route_id
        if isinstance(galaxy.get("software_status"), dict) and galaxy["software_status"]:
            self._cached.software_status = dict(galaxy["software_status"])
        if isinstance(galaxy.get("model_status"), dict) and galaxy["model_status"]:
            self._cached.model_status = dict(galaxy["model_status"])
        if isinstance(galaxy.get("map_status"), dict) and galaxy["map_status"]:
            self._cached.map_status = dict(galaxy["map_status"])
        if isinstance(galaxy.get("map_operation"), dict) and galaxy["map_operation"]:
            self._cached.map_operation = dict(galaxy["map_operation"])
        if isinstance(galaxy.get("galaxy_status"), dict) and galaxy["galaxy_status"]:
            self._cached.galaxy_status = dict(galaxy["galaxy_status"])
        if isinstance(galaxy.get("sentry_events"), dict) and galaxy["sentry_events"]:
            self._cached.sentry_events = dict(galaxy["sentry_events"])
        if isinstance(galaxy.get("sentry_notifications"), dict) and galaxy["sentry_notifications"]:
            self._cached.sentry_notifications = dict(galaxy["sentry_notifications"])
        if isinstance(galaxy.get("crash_reports"), dict) and galaxy["crash_reports"]:
            self._cached.crash_reports = dict(galaxy["crash_reports"])

        if isinstance(galaxy.get("navigation_status"), dict) and galaxy["navigation_status"]:
            self._cached.navigation_status = dict(galaxy["navigation_status"])
        if parsed_loc is not None:
            nav = dict(self._cached.navigation_status)
            nav["location"] = parsed_loc
            self._cached.navigation_status = nav

        voltage = self._finite_number(self._cached.system_summary.get("batteryVoltage"))
        self._cached.low_voltage_backoff = (
            raw_state == STATE_PARKED
            and voltage is not None
            and voltage > MIN_12V_BUS_VOLTAGE
            and voltage < self.low_voltage_threshold
        )

        self._refresh_insights(now_mono)
        self._maybe_emit_drive_finished()

        self.async_set_updated_data(self._cached)
        # Only drain commands when the bridge explicitly accepts them (never on action_followup or disabled actions).
        if payload.get("accept_commands", True) is not True:
            return []
        return self.drain_zerog_commands(limit=8)

    async def async_set_navigation_destination(
        self,
        *,
        name: str,
        latitude: float,
        longitude: float,
        address: str | None = None,
    ) -> None:
        """Send a navigation destination immediately (direct) or fall back to ZeroG queue."""
        if self.client is not None:
            try:
                await self.client.async_set_navigation_destination(
                    name=name,
                    latitude=latitude,
                    longitude=longitude,
                    address=address,
                )
            except (StarPilotConnectionError, StarPilotAuthError):
                if not self.is_zerog_mode:
                    raise
            else:
                self._purge_zerog_commands("navigation")
                await self.async_refresh_navigation()
                return
        cmd: dict[str, Any] = {
            "action": "send_destination",
            "name": name,
            "latitude": latitude,
            "longitude": longitude,
        }
        if address:
            cmd["address"] = address
        self.queue_zerog_command(cmd)

    async def async_clear_navigation_destination(self) -> None:
        """Clear navigation destination immediately (direct) or fall back to ZeroG queue."""
        if self.client is not None:
            try:
                await self.client.async_clear_navigation_destination()
            except (StarPilotConnectionError, StarPilotAuthError):
                if not self.is_zerog_mode:
                    raise
            else:
                self._purge_zerog_commands("navigation")
                await self.async_refresh_navigation()
                return
        self.queue_zerog_command({"action": "clear_destination"})

    async def async_software_action(
        self, action: str, *, branch: str | None = None
    ) -> None:
        """Run a safe StarPilot updater action (honoring ZeroG OTA opt-in consent in ZeroG mode)."""
        is_ota_mutation = action in ("update", "download", "install")
        if self.is_zerog_mode and is_ota_mutation and not self._zerog_allow_software_updates:
            raise StarPilotActionError(
                "Parked software updates are disabled in ZeroG -> Home Assistant Bridge -> Settings"
            )
        zerog_action = {
            "check": "check_updates",
            "update": "update",
            "download": "update",
            "install": "install",
        }.get(action, "check_updates")

        if self.client is not None:
            try:
                if branch is not None:
                    await self.client.async_software_action(action, branch=branch)
                else:
                    await self.client.async_software_action(action)
            except (StarPilotConnectionError, StarPilotAuthError):
                if not self.is_zerog_mode:
                    raise
            else:
                self._purge_zerog_commands(zerog_action)
                await self.async_refresh_software()
                self.schedule_software_followup_refreshes()
                return
        cmd: dict[str, Any] = {"action": zerog_action}
        if branch:
            cmd["branch"] = branch
        self.queue_zerog_command(cmd)

    async def async_set_sentry_alert(
        self, alert_type: str, enabled: bool
    ) -> dict[str, Any]:
        """Toggle a Sentry Mode alert immediately (direct) or fall back to ZeroG queue."""
        dedupe_key = f"set_sentry_alert:{alert_type}"
        if self.client is not None:
            try:
                updated = await self.client.async_set_sentry_alert(alert_type, enabled)
            except (StarPilotConnectionError, StarPilotAuthError):
                if not self.is_zerog_mode:
                    raise
            else:
                self._purge_zerog_commands(dedupe_key)
                return updated
        self.queue_zerog_command(
            {"action": "set_sentry_alert", "alert": alert_type, "enabled": enabled}
        )
        return {}

    async def async_request_full_refresh(self) -> None:
        """Force a full refresh (queues ZeroG sync_now and optionally polls direct client)."""
        if self.is_zerog_mode:
            self.queue_zerog_command({"action": "sync_now"})
            if self.client is None or self._zerog_push_is_fresh:
                return
        if self.client is None:
            return
        self._force_full_next = True
        self._parked_post_drive_synced = False
        self._parked_drive_stats_retries = 0
        await self.async_request_refresh()

    async def async_refresh_navigation(self) -> None:
        """Refresh only navigation status after a destination push/clear."""
        if self.client is None:
            return
        push_gen = self._zerog_push_generation
        try:
            nav = await self.client.async_get_navigation_status()
        except StarPilotError:
            return
        if self.is_zerog_mode and self._zerog_push_generation != push_gen:
            return
        self._cached.navigation_status = nav
        self.async_set_updated_data(self._cached)

    async def async_refresh_software(self) -> None:
        """Refresh only software status after checking/starting an update."""
        if self.client is None:
            return
        push_gen = self._zerog_push_generation
        try:
            sw = await self.client.async_get_software_status()
        except StarPilotError:
            return
        if self.is_zerog_mode and self._zerog_push_generation != push_gen:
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

        create_bg = getattr(self.entry, "async_create_background_task", None)
        if callable(create_bg):
            self._software_followup_task = create_bg(
                self.hass,
                _followup(),
                f"{DOMAIN}_{self.entry.entry_id}_software_followup",
            )
        else:
            self._software_followup_task = asyncio.create_task(_followup())

    def async_cancel_pending_tasks(self) -> None:
        """Cancel any scheduled follow-up background tasks on unload."""
        if (
            self._software_followup_task is not None
            and not self._software_followup_task.done()
        ):
            self._software_followup_task.cancel()
        self._software_followup_task = None

    def _log_rate_limited_warning(self, msg: str, *args: Any) -> None:
        now = time.monotonic()
        if (
            self._last_error_log_mono is None
            or (now - self._last_error_log_mono) >= _ERROR_LOG_COOLDOWN_SECONDS
        ):
            _LOGGER.warning(msg, *args)
            self._last_error_log_mono = now
        else:
            _LOGGER.debug(msg, *args)

    async def _safe_fetch(self, label: str, coro: Any) -> Any | None:
        """Fetch an optional endpoint without marking an online car offline.

        Re-raises StarPilotAuthError (tracked for reauth), honors HTTP 429 backoff,
        and short-circuits remaining optional calls after consecutive transport errors.
        """
        if self._tick_rate_limited or (
            self._tick_optional_conn_errors >= _MAX_OPTIONAL_CONN_ERRORS_PER_TICK
        ):
            if hasattr(coro, "close"):
                coro.close()
            return None

        try:
            result = await coro
        except StarPilotAuthError:
            raise
        except StarPilotRateLimitError as err:
            self._tick_rate_limited = True
            backoff = max(30.0, err.retry_after or 60.0)
            self.update_interval = timedelta(seconds=backoff)
            self._log_rate_limited_warning(
                "StarPilot '%s' rate-limited on %s; backing off for %ds",
                self._cached.device_name,
                label,
                int(backoff),
            )
            return None
        except (StarPilotConnectionError, TimeoutError) as err:
            self._tick_optional_conn_errors += 1
            _LOGGER.debug(
                "Optional StarPilot endpoint %s failed (%d/%d): %s",
                label,
                self._tick_optional_conn_errors,
                _MAX_OPTIONAL_CONN_ERRORS_PER_TICK,
                err,
            )
            return None
        except (StarPilotActionError, StarPilotError) as err:
            _LOGGER.debug("Optional StarPilot endpoint %s unavailable: %s", label, err)
            return None
        else:
            self._tick_optional_conn_errors = 0
            return result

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
        snap = self._journey.reset_offline()
        self._cached.arriving = snap.arriving
        self._cached.eta_home_seconds = snap.eta_seconds
        self._cached.eta_home_source = snap.eta_source
        self._cached.distance_to_home_m = snap.distance_to_home_m
        self._cached.health_alerts = self._health.reset_offline()
        self._has_logged_low_voltage = False
        self._pending_low_voltage = None
        # Clear parked post-drive flag so offline -> parked (LAN arrival) always syncs!
        self._parked_post_drive_synced = False
        self._parked_drive_stats_retries = 0
        self._parked_ready_confirm_pending = False
        self._prev_vehicle_state = STATE_OFFLINE
        self.update_interval = timedelta(seconds=self.offline_scan_interval)
        return self._cached

    def _handle_auth_error(self, err: StarPilotAuthError) -> StarPilotData:
        """Require consecutive auth failures after initial setup before halting polling."""
        self._consecutive_auth_errors += 1
        if not self._has_succeeded_once or self._consecutive_auth_errors >= 2:
            raise ConfigEntryAuthFailed(str(err)) from err
        cookies = getattr(self.client, "_cookies", None)
        if isinstance(cookies, dict):
            cookies.clear()
        self._log_rate_limited_warning(
            "StarPilot '%s' auth check failed once (%s); retrying on next poll before requesting reauth",
            self._cached.device_name,
            err,
        )
        return self._cached

    async def _async_update_data(self) -> StarPilotData:
        """Poll StarPilot using adaptive, battery-safe tiered intervals (or monitor ZeroG pushes)."""
        force_full = self._force_full_next
        self._force_full_next = False
        self._tick_optional_conn_errors = 0
        self._tick_rate_limited = False

        # ZeroG push mode: skip direct polling whenever pushes are fresh (zero Firestar Link load).
        push_gen = self._zerog_push_generation
        if self.is_zerog_mode:
            if self._zerog_push_is_fresh:
                self.update_interval = timedelta(seconds=max(self.active_scan_interval, 60))
                return self._cached
            if self.client is None:
                self.update_interval = timedelta(seconds=60)
                if self._last_zerog_push_mono is not None:
                    return self._mark_offline("ZeroG check-in timed out")
                return self._cached

        if self.client is None:
            return self._cached

        # Step 1: Tiny lightweight heartbeat probe (/api/device/state).
        # ONLY heartbeat failures mark the vehicle offline!
        heartbeat_timeout = max(DEFAULT_REQUEST_TIMEOUT * 2.0, 16.0)
        try:
            async with asyncio.timeout(heartbeat_timeout):
                device_state = await self.client.async_get_device_state()
        except StarPilotAuthError as err:
            if self.is_zerog_mode:
                # Never let a fallback client's stale password tear down ZeroG push reception,
                # but still mark offline once ZeroG pushes have gone stale!
                self._log_rate_limited_warning(
                    "StarPilot '%s' optional fallback auth failed (%s); ZeroG webhook stays active",
                    self._cached.device_name,
                    err,
                )
                if self._last_zerog_push_mono is not None and not self._zerog_push_is_fresh:
                    return self._mark_offline("ZeroG check-in timed out (fallback auth failed)")
                self.update_interval = timedelta(seconds=max(self.offline_scan_interval, 120))
                return self._cached
            return self._handle_auth_error(err)
        except StarPilotRateLimitError as err:
            backoff = max(30.0, err.retry_after or 60.0)
            self.update_interval = timedelta(seconds=backoff)
            self._log_rate_limited_warning(
                "StarPilot '%s' rate-limited on heartbeat; backing off for %ds",
                self._cached.device_name,
                int(backoff),
            )
            return self._cached
        except (StarPilotConnectionError, TimeoutError) as err:
            if self.is_zerog_mode and (
                self._zerog_push_generation != push_gen or self._zerog_push_is_fresh
            ):
                return self._cached
            return self._mark_offline(str(err) or type(err).__name__)
        except StarPilotError as err:
            if self.is_zerog_mode and (
                self._zerog_push_generation != push_gen or self._zerog_push_is_fresh
            ):
                return self._cached
            self._log_rate_limited_warning(
                "StarPilot '%s' heartbeat error (%s); preserving cached state",
                self._cached.device_name,
                err,
            )
            return self._mark_offline(str(err) or type(err).__name__)

        if self.is_zerog_mode and self._zerog_push_generation != push_gen:
            return self._cached

        # Heartbeat succeeded -> vehicle is online!
        try:
            async with asyncio.timeout(TICK_DEADLINE_SECONDS):
                result = await self._poll_tick(
                    device_state, force_full=force_full, push_gen=push_gen
                )
        except StarPilotAuthError as err:
            if self.is_zerog_mode:
                self._log_rate_limited_warning(
                    "StarPilot '%s' optional fallback auth failed (%s); ZeroG webhook stays active",
                    self._cached.device_name,
                    err,
                )
                if self._last_zerog_push_mono is not None and not self._zerog_push_is_fresh:
                    return self._mark_offline("ZeroG check-in timed out (fallback auth failed)")
                return self._cached
            return self._handle_auth_error(err)
        except TimeoutError:
            _LOGGER.debug(
                "StarPilot '%s' optional poll exceeded %.0fs deadline; keeping partial update",
                self._cached.device_name,
                TICK_DEADLINE_SECONDS,
            )
            result = self._cached
        except StarPilotError as err:
            self._log_rate_limited_warning(
                "StarPilot '%s' optional poll error (%s); keeping cached state",
                self._cached.device_name,
                err,
            )
            result = self._cached

        self._consecutive_auth_errors = 0
        self._has_succeeded_once = True
        return result

    async def _poll_tick(
        self,
        device_state: dict[str, Any],
        *,
        force_full: bool,
        push_gen: int = 0,
    ) -> StarPilotData:
        """Execute one bounded coordinator poll tick after heartbeat succeeded."""
        if self.is_zerog_mode and self._zerog_push_generation != push_gen:
            return self._cached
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
        self._cached.last_seen = datetime.now(UTC)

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
            # After driving -> parked, StarPilot's background rescan can lag ~60s while still reporting "ready".
            self._parked_ready_confirm_pending = self._prev_vehicle_state == STATE_DRIVING

        if vehicle_state != STATE_PARKED:
            self._parked_post_drive_synced = False
            self._parked_drive_stats_retries = 0
            self._parked_ready_confirm_pending = False
            self._cached.parked_polling_paused = False
            self._cached.low_voltage_backoff = False
            self._has_logged_low_voltage = False

        # Step 2: Vehicle-state & battery-safe polling dispatch
        if vehicle_state == STATE_PARKED:
            await self._poll_parked(now_mono, force_full=force_full)
        else:
            await self._poll_active(now_mono, force_full=force_full)

        self._refresh_insights(now_mono)
        self._maybe_emit_drive_finished()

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
            or self._last_voltage_check is None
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
            new_route_id = self._extract_last_route_id(drive_stats)
            if self._drive_stats_settled(drive_stats):
                if (
                    self._parked_ready_confirm_pending
                    and new_route_id is not None
                    and new_route_id == self._last_synced_route_id
                ):
                    # StarPilot reports "ready" between rescans; do one confirming check next tick.
                    self._parked_ready_confirm_pending = False
                else:
                    self._parked_ready_confirm_pending = False
                    self._parked_post_drive_synced = True
            if new_route_id is not None:
                self._last_synced_route_id = new_route_id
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
            or self._last_heavy_sync is None
            or (now_mono - self._last_heavy_sync) >= self.heavy_scan_interval
        )
        if heavy_due:
            stats = await self._poll_heavy(now_mono)
            route_id = self._extract_last_route_id(stats)
            if route_id is not None:
                self._last_synced_route_id = route_id

    @staticmethod
    def _extract_last_route_id(drive_stats: dict[str, Any] | None) -> str | None:
        if not isinstance(drive_stats, dict):
            return None
        last_drive = drive_stats.get("lastDrive")
        if isinstance(last_drive, dict) and isinstance(last_drive.get("routeId"), str):
            return last_drive["routeId"]
        return None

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
        """Update cached system summary, filtering unconfirmed single-sample voltage sags."""
        merged = dict(summary)
        prev_v = self._finite_number(self._cached.system_summary.get("batteryVoltage"))
        new_v = self._finite_number(merged.get("batteryVoltage"))

        is_12v_low = (
            new_v is not None
            and new_v > MIN_12V_BUS_VOLTAGE
            and new_v < self.low_voltage_threshold
        )
        is_transient_sag = is_12v_low and (
            (
                prev_v is not None
                and prev_v >= self.low_voltage_threshold
                and (prev_v - new_v) >= VOLTAGE_TRANSIENT_DROP_DELTA
            )
            or (prev_v is None and new_v < VOLTAGE_TRANSIENT_COLD_FLOOR)
        )

        if is_transient_sag and self._pending_low_voltage is None:
            self._pending_low_voltage = new_v
            _LOGGER.debug(
                "StarPilot '%s' ignoring unconfirmed single-sample voltage dip (%s -> %.2fV); "
                "will accept if next reading confirms",
                self._cached.device_name,
                f"{prev_v:.2f}V" if prev_v is not None else "none",
                new_v,
            )
            if prev_v is not None:
                merged["batteryVoltage"] = prev_v
            else:
                merged.pop("batteryVoltage", None)
            self._last_voltage_check = now_mono
        elif new_v is not None:
            self._pending_low_voltage = None
            self._cached.last_voltage_at = now_mono
            self._last_voltage_check = now_mono

        self._cached.system_summary = merged
        if isinstance(merged.get("storage"), dict) and merged["storage"]:
            self._cached.storage_source = "galaxy"
        if isinstance(merged.get("deviceType"), str) and merged["deviceType"]:
            self._cached.device_type = merged["deviceType"]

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

        # Opportunistically warm the latest Sentry JPEG while online so it stays viewable offline.
        if (
            self.sentry_image is not None
            and hasattr(self.sentry_image, "async_prefetch_latest")
            and not self._tick_rate_limited
            and self._tick_optional_conn_errors == 0
        ):
            try:
                await self.sentry_image.async_prefetch_latest()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Skipping Sentry image prefetch")

    async def _poll_heavy(self, now_mono: float) -> dict[str, Any] | None:
        """Poll slower-changing analytics, software, models, maps, crash reports, and Sentry."""
        tz = self._ha_timezone()
        sem = asyncio.Semaphore(_MAX_CONCURRENT_HEAVY_REQUESTS)

        async def _run(label: str, factory: Any) -> tuple[str, Any | None]:
            async with sem:
                if self._tick_rate_limited or (
                    self._tick_optional_conn_errors >= _MAX_OPTIONAL_CONN_ERRORS_PER_TICK
                ):
                    return label, None
                return label, await self._safe_fetch(label, factory())

        tasks = [
            _run("device_name", self.client.async_get_device_name),
            _run("drive_stats", lambda: self.client.async_get_drive_stats(timezone=tz)),
            _run("software_status", self.client.async_get_software_status),
            _run("model_status", self.client.async_get_model_status),
            _run("map_status", self.client.async_get_map_status),
            _run("map_operation", self.client.async_get_map_operation),
            _run("crash_reports", self.client.async_get_crash_reports),
            _run("galaxy_status", self.client.async_get_galaxy_status),
        ]
        results = dict(await asyncio.gather(*tasks))

        name = results.get("device_name")
        if isinstance(name, str) and name:
            self._cached.device_name = name

        stats = results.get("drive_stats")
        if stats is not None:
            self._cached.drive_stats = stats

        if results.get("software_status") is not None:
            self._cached.software_status = results["software_status"]
        if results.get("model_status") is not None:
            self._cached.model_status = results["model_status"]
        if results.get("map_status") is not None:
            self._cached.map_status = results["map_status"]
        if results.get("map_operation") is not None:
            self._cached.map_operation = results["map_operation"]
        if results.get("crash_reports") is not None:
            self._cached.crash_reports = results["crash_reports"]
        if results.get("galaxy_status") is not None:
            self._cached.galaxy_status = results["galaxy_status"]

        if self.enable_sentry_polling:
            await self._poll_sentry()

        # Advance heavy sync timestamp whenever at least one heavy endpoint succeeded
        # so a single slow optional endpoint never traps the coordinator in an infinite retry loop.
        if any(v is not None for v in results.values()):
            self._last_heavy_sync = now_mono
        return stats
