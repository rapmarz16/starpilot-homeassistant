"""Constants for the StarPilot Home Assistant integration."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "starpilot"
MANUFACTURER: Final = "StarPilot"
DEFAULT_NAME: Final = "StarPilot"

# Connection modes (ZeroG push is preferred; direct polling modes follow)
CONN_ZEROG: Final = "zerog"
CONN_FIRESTAR: Final = "firestar_link"
CONN_LOCAL: Final = "local_lan"
CONN_TAILSCALE: Final = "tailscale"

FIRESTAR_BASE_ORIGIN: Final = "https://galaxy.firestar.link"
DEFAULT_FIRESTAR_URL: Final = "https://galaxy.firestar.link/"
DEFAULT_LOCAL_PORT: Final = 8082
DEFAULT_LOCAL_HOST: Final = "galaxy.local"

# Config entry data keys
CONF_CONNECTION_MODE: Final = "connection_mode"
CONF_FIRESTAR_URL: Final = "firestar_url"
CONF_HOST: Final = "host"
CONF_PORT: Final = "port"
CONF_PASSWORD: Final = "password"
CONF_FALLBACK_MODE: Final = "fallback_mode"
CONF_FALLBACK_FIRESTAR_URL: Final = "fallback_firestar_url"
CONF_FALLBACK_HOST: Final = "fallback_host"
CONF_FALLBACK_PORT: Final = "fallback_port"
CONF_DEVICE_NAME: Final = "device_name"
CONF_DEVICE_ID: Final = "device_id"
CONF_WEBHOOK_ID: Final = "webhook_id"
CONF_CLOUDHOOK_URL: Final = "cloudhook_url"
ZEROG_PROTOCOL_TAG: Final = "sp_ha_bridge_v1"

# Fallback choices
FALLBACK_NONE: Final = "none"

# Options flow keys (polling & battery protection)
CONF_ACTIVE_SCAN_INTERVAL: Final = "active_scan_interval"
CONF_HEAVY_SCAN_INTERVAL: Final = "heavy_scan_interval"
CONF_PARKED_POLL_MODE: Final = "parked_poll_mode"
CONF_PARKED_SCAN_INTERVAL: Final = "parked_scan_interval"
CONF_OFFLINE_SCAN_INTERVAL: Final = "offline_scan_interval"
CONF_LOW_VOLTAGE_THRESHOLD: Final = "low_voltage_threshold"
CONF_ENABLE_SENTRY_POLLING: Final = "enable_sentry_polling"
CONF_SHOW_SIDEBAR_DASHBOARD: Final = "show_sidebar_dashboard"
CONF_GEOCODER_URL: Final = "geocoder_url"
CONF_GEOCODER_PROXIMITY_BIAS: Final = "geocoder_proximity_bias"
CONF_ARRIVAL_LEAD_MINUTES: Final = "arrival_lead_minutes"

# Parked polling modes
PARKED_MODE_NORMAL: Final = "normal"
PARKED_MODE_HEARTBEAT_ONLY: Final = "heartbeat_only"
PARKED_MODE_PAUSE: Final = "pause"

# Default polling values (seconds / volts)
DEFAULT_ACTIVE_SCAN_INTERVAL: Final = 30
DEFAULT_HEAVY_SCAN_INTERVAL: Final = 300
DEFAULT_PARKED_POLL_MODE: Final = PARKED_MODE_HEARTBEAT_ONLY
DEFAULT_PARKED_SCAN_INTERVAL: Final = 600
DEFAULT_OFFLINE_SCAN_INTERVAL: Final = 120
DEFAULT_LOW_VOLTAGE_THRESHOLD: Final = 12.0
DEFAULT_ENABLE_SENTRY_POLLING: Final = True
DEFAULT_SHOW_SIDEBAR_DASHBOARD: Final = True
DEFAULT_GEOCODER_URL: Final = "https://nominatim.openstreetmap.org/search"
DEFAULT_GEOCODER_PROXIMITY_BIAS: Final = True
DEFAULT_ARRIVAL_LEAD_MINUTES: Final = 5

# Battery protection & reliability guardrails
PAUSE_VOLTAGE_CHECK_INTERVAL: Final = 1800  # 30 min slow 12V safety check in pause mode
LOW_VOLTAGE_MIN_INTERVAL: Final = 1800  # At least 30 min between polls during low-12V backoff
MIN_12V_BUS_VOLTAGE: Final = 7.5  # Readings <= 7.5V are 5V USB power, not a 12V car battery
VOLTAGE_TRANSIENT_DROP_DELTA: Final = 0.8  # Sudden single-sample drop >= 0.8V into low-12V requires confirmation
VOLTAGE_TRANSIENT_COLD_FLOOR: Final = 11.5  # First reading < 11.5V after startup requires 2nd-sample confirmation
STALE_VOLTAGE_MAX_AGE: Final = 3600  # Block camera snapshots if 12V reading is older than 60 min
MAX_POST_DRIVE_RETRIES: Final = 5  # Bounded drive_stats retries while analysis runs
TICK_DEADLINE_SECONDS: Final = 25.0  # Overall time cap for one coordinator tick
PRIMARY_FAILBACK_INTERVAL: Final = 600.0  # Retry primary endpoint every 10 min after failover
CAMERA_CAPTURE_COOLDOWN: Final = 60.0  # Minimum seconds between parked camera captures
MAX_IMAGE_BYTES: Final = 2 * 1024 * 1024  # 2 MiB safety cap on JPEG responses
MAX_JSON_BYTES: Final = 2 * 1024 * 1024  # 2 MiB safety cap on JSON responses
MAX_WEBHOOK_BYTES: Final = 512 * 1024  # 512 KiB safety cap on incoming ZeroG webhook JSON
ZEROG_STALE_MIN_SECONDS: Final = 180.0  # Minimum grace window before marking a silent ZeroG car offline
ZEROG_COMMAND_TTL_SECONDS: Final = 900.0  # Expire queued ZeroG commands after 15 min
MAX_ZEROG_QUEUED_COMMANDS: Final = 16  # Bound queued ZeroG commands per car

# Request timeouts (seconds)
DEFAULT_REQUEST_TIMEOUT: Final = 8
CAMERA_REQUEST_TIMEOUT: Final = 30

# Device states from /api/device/state + offline/unknown synthesis
STATE_DRIVING: Final = "driving"
STATE_STANDBY: Final = "standby"
STATE_PARKED: Final = "parked"
STATE_OFFLINE: Final = "offline"
STATE_UNKNOWN: Final = "unknown"

# Supported cameras in /api/cameras/snapshot
CAMERAS: Final[tuple[str, ...]] = ("wide", "narrow", "cabin")

# Services
SERVICE_SEND_DESTINATION: Final = "send_destination"
SERVICE_CLEAR_DESTINATION: Final = "clear_destination"
SERVICE_CHECK_UPDATES: Final = "check_updates"
SERVICE_REFRESH: Final = "refresh"
SERVICE_CAPTURE_SNAPSHOT: Final = "capture_snapshot"
SERVICE_REBUILD_DASHBOARD: Final = "rebuild_dashboard"

ATTR_DEVICE_ID: Final = "device_id"
ATTR_NAME: Final = "name"
ATTR_LATITUDE: Final = "latitude"
ATTR_LONGITUDE: Final = "longitude"
ATTR_ADDRESS: Final = "address"
ATTR_CAMERA: Final = "camera"
ATTR_ZONE: Final = "zone"
ATTR_QUERY: Final = "query"

# Platforms
PLATFORMS: Final[tuple[str, ...]] = (
    "binary_sensor",
    "button",
    "camera",
    "device_tracker",
    "event",
    "image",
    "sensor",
    "switch",
    "text",
    "update",
)

# Home Assistant bus events
EVENT_DRIVE_FINISHED: Final = f"{DOMAIN}_drive_finished"
